"""O-0135 one-click install: `handby setup-agent` installs Claude Code with Anthropic's official native installer when
no agent is installed (asks first), then runs the browser login if needed. Nothing real is installed here."""
import argparse
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("cli_sa", ROOT / "bin" / "handby.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

PRESETS = {k: v for k, v in cli.load_presets().items() if k in ("claude", "codex", "custom")}  # the real sign-in data


def test_official_install_commands():
    # verified 2026-11-26 on code.claude.com/docs/en/setup: native installer, no admin needed on Windows
    assert cli.CLAUDE_INSTALL[True][-1].endswith("irm https://claude.ai/install.ps1 | iex")
    assert "Tls12" in cli.CLAUDE_INSTALL[True][-1]  # older Windows 10 TLS error, per the troubleshooting doc
    assert cli.CLAUDE_INSTALL[False] == ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"]
    assert cli.claude_native(Path("/h"), win=True) == Path("/h/.local/bin/claude.exe")
    assert cli.claude_native(Path("/h"), win=False) == Path("/h/.local/bin/claude")
    assert cli.CODEX_INSTALL == ["npm", "install", "-g", "@openai/codex"]  # OpenAI's documented install
    assert cli.NODE_INSTALL[True][:5] == ["winget", "install", "-e", "--id", "OpenJS.NodeJS.LTS"]
    assert PRESETS["claude"]["signin"]["status"] == ["auth", "status"]
    assert PRESETS["codex"]["signin"] == {"status": ["login", "status"], "login": ["login"],
                                          "account": "your ChatGPT account"}  # exit 0 = signed in (checked here)


def test_agent_plan(tmp_path):
    none = lambda exe: None  # noqa: E731
    assert cli.agent_plan(PRESETS, win=True, home=tmp_path, which=none) == ("", None)
    assert cli.agent_plan(PRESETS, win=True, home=tmp_path, which=lambda e: "C:/x/codex" if e == "codex" else None) \
        == ("codex", "C:/x/codex")
    native = cli.claude_native(tmp_path, win=True)
    native.parent.mkdir(parents=True)
    native.write_text("")
    assert cli.agent_plan(PRESETS, win=True, home=tmp_path, which=none) == ("claude", str(native))  # not on PATH yet
    both = cli.agent_plans(PRESETS, win=True, home=tmp_path, which=lambda e: f"/b/{e}")
    assert both == [("claude", "/b/claude"), ("codex", "/b/codex")]


def run(tmp_path, monkeypatch, *, which, yes=True, tty=True, answers=(), status=1, install_ok=True, agent=None,
        npm=True, home=None):
    calls = []
    have = {e for e in ("claude", "codex", "npm") if which(e)}
    if npm:
        have.add("npm")

    def fake(argv, interactive=False, quiet=False):
        calls.append(argv)
        if argv == cli.CLAUDE_INSTALL[cli.WIN]:
            if install_ok:
                p = cli.claude_native(tmp_path, win=cli.WIN)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("")
            return 0 if install_ok else 1
        if argv == cli.NODE_INSTALL[cli.WIN]:
            have.add("npm")
            return 0
        if argv[1:] == cli.CODEX_INSTALL[1:]:
            if install_ok:
                have.add("codex")
            return 0 if install_ok else 1
        if argv[1:] in (["auth", "status"], ["login", "status"]):
            assert quiet  # its output can show the account's email
            return status
        return 0
    monkeypatch.setattr(cli, "agent_run", fake)
    monkeypatch.setattr(cli, "load_presets", lambda: PRESETS)
    monkeypatch.setattr(cli.shutil, "which", lambda e: f"/bin/{e}" if e in have or e == "brew" else None)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: cli.subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(cli, "NODE_WIN_DIR", tmp_path / "no-node")
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(cli, "_interactive", lambda: tty)
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda q="": next(it))
    rc = cli.cmd_setup_agent(argparse.Namespace(yes=yes, agent=agent, home=home))
    return rc, calls


def test_nothing_installed_asks_which_and_enter_installs_claude_then_logs_in(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None, yes=False, answers=[""], home=str(tmp_path / "h"))
    out = capsys.readouterr().out
    assert "Which AI do you use?" in out and "1) Claude (Claude Code)" in out and "2) ChatGPT (Codex)" in out
    assert calls[0] == cli.CLAUDE_INSTALL[cli.WIN]
    native = str(cli.claude_native(tmp_path, win=cli.WIN))
    assert calls[1] == [native, "auth", "status"] and calls[2] == [native, "auth", "login"]
    assert rc == 0 and "browser" in out
    assert str(cli.claude_native(tmp_path, win=cli.WIN).parent) in cli.os.environ["PATH"]
    assert (tmp_path / "h" / cli.AGENT_CHOICE).read_text() == "claude"  # init picks it up


def test_nothing_installed_choosing_chatgpt_installs_node_and_codex_then_codex_login(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None, yes=False, answers=["2", ""], npm=False,
                    home=str(tmp_path / "h"))
    assert calls[0] == cli.NODE_INSTALL[cli.WIN]  # asked first ("" = yes), then winget / brew
    assert calls[1] == ["/bin/npm", "install", "-g", "@openai/codex"]
    assert calls[2] == ["/bin/codex", "login", "status"] and calls[3] == ["/bin/codex", "login"]
    assert rc == 0 and "ChatGPT account" in capsys.readouterr().out
    assert (tmp_path / "h" / cli.AGENT_CHOICE).read_text() == "codex"


def test_agent_codex_flag_with_node_present_installs_codex_without_asking(tmp_path, monkeypatch):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None, agent="codex", tty=False, status=0)
    assert calls == [["/bin/npm", "install", "-g", "@openai/codex"], ["/bin/codex", "login", "status"]]
    assert rc == 0


def test_node_install_is_asked_and_no_stops(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None, yes=False, answers=["2", "n"], npm=False)
    assert rc == 1 and calls == [] and "nodejs.org" in capsys.readouterr().out


def test_several_installed_lists_all_and_lets_you_pick(tmp_path, monkeypatch, capsys):
    both = lambda e: f"/bin/{e}" if e in ("claude", "codex") else None  # noqa: E731
    rc, calls = run(tmp_path, monkeypatch, which=both, yes=False, answers=["2"], status=0, home=str(tmp_path / "h"))
    out = capsys.readouterr().out
    assert "1) Claude (Claude Code)" in out and "2) ChatGPT (Codex)" in out
    assert rc == 0 and calls == [["/bin/codex", "login", "status"]]
    assert (tmp_path / "h" / cli.AGENT_CHOICE).read_text() == "codex"
    rc, calls = run(tmp_path, monkeypatch, which=both, tty=False, status=0)  # no one to ask: the first, said
    assert rc == 0 and calls == [["/bin/claude", "auth", "status"]] and "also installed" in capsys.readouterr().out


def test_exactly_one_installed_is_used_and_named(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/codex" if e == "codex" else None, status=0)
    assert rc == 0 and calls == [["/bin/codex", "login", "status"]]
    assert "Using ChatGPT (Codex)" in capsys.readouterr().out
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/claude" if e == "claude" else None, status=0)
    assert rc == 0 and calls == [["/bin/claude", "auth", "status"]]


def test_no_person_and_no_yes_installs_nothing(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None, yes=False, tty=False)
    out = capsys.readouterr().out
    assert calls == [] and rc == 1 and "@openai/codex" in out
    assert "irm https://claude.ai/install.ps1 | iex" in out or not cli.WIN


def test_no_person_at_the_console_skips_the_login_and_says_so(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/claude" if e == "claude" else None, tty=False)
    assert rc == 1 and calls == [["/bin/claude", "auth", "status"]]
    assert "claude auth login" in capsys.readouterr().out
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/codex" if e == "codex" else None, tty=False)
    assert rc == 1 and "codex login" in capsys.readouterr().out


def test_failed_install_is_reported_not_fatal_to_the_shell(tmp_path, monkeypatch, capsys):
    rc, _ = run(tmp_path, monkeypatch, which=lambda e: None, install_ok=False, tty=False)
    assert rc == 1 and "claude.ai/install" in capsys.readouterr().out
    rc, _ = run(tmp_path, monkeypatch, which=lambda e: None, install_ok=False, agent="codex", tty=False)
    assert rc == 1 and "npm install -g @openai/codex" in capsys.readouterr().out


def test_init_uses_the_installer_choice_once(tmp_path, monkeypatch):
    home = tmp_path / "h"
    home.mkdir()
    (home / cli.AGENT_CHOICE).write_text("codex")
    monkeypatch.setattr(cli.shutil, "which", lambda e: f"/bin/{e}")
    a = cli.parser().parse_args(["init", "--non-interactive", "--home", str(home), "--network", "lan",
                                 "--host", "127.0.0.1", "--agent-dir", str(tmp_path / "agent")])
    rc = cli.cmd_init(a)
    assert rc == 0
    cfg = cli.load_config(home / "config.json")
    assert cfg.agent.preset == "codex" and not (home / cli.AGENT_CHOICE).exists()
    assert (tmp_path / "agent" / "AGENTS.md").exists()  # codex reads AGENTS.md


def test_installers_pass_the_choice_to_setup_agent():
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
    assert "[ValidateSet('', 'claude', 'codex')][string]$Agent" in ps
    block = ps[ps.index("# 3b."):ps.index("$cliArgs = @('init'")]
    assert "$saArgs = @('setup-agent', '--home', $HomeDir)" in block
    assert "if ($Agent) { $saArgs += @('--agent', $Agent) }" in block
    assert "(Join-Path $env:APPDATA 'npm')" in block  # Codex on PATH for init / doctor / the relay
    sh = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert '--agent) AGENT="$2"; shift ;;' in sh
    block = sh[sh.index("# 4b."):sh.index("CLI_ARGS=(init --home")]
    assert 'SA_ARGS=(setup-agent --home "$HOME_DIR")' in block and '[ -n "$AGENT" ] && SA_ARGS+=(--agent "$AGENT")' in block
    post = (ROOT / "scripts" / "macpkg" / "postinstall").read_text(encoding="utf-8")
    assert '"ChatGPT (Codex)"' in post and '--agent "$2"' in post and "codex login status" in post


def test_windows_installer_runs_it_before_init_and_not_offline():
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
    step, init = ps.index("$saArgs = @('setup-agent'"), ps.index("$cliArgs = @('init'")
    assert step < init
    block = ps[ps.index("# 3b."):init]
    assert "if (-not $Offline)" in block and "if ($Yes) { $saArgs += '--yes' }" in block
    assert r".local\bin" in block  # on PATH for init / doctor / the relay started by this same run


# ---------- Mac (O-0135): UNTESTED ON MAC; these check the scripts and the relay route here ----------

def _bash_n(path):
    import shutil
    import subprocess
    bash = shutil.which("bash")
    if bash:
        r = subprocess.run([bash, "-n", str(path)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_install_sh_runs_setup_agent_before_init_and_not_offline():
    sh = (ROOT / "install.sh").read_text(encoding="utf-8")
    step, init = sh.index("SA_ARGS=(setup-agent"), sh.index("CLI_ARGS=(init --home")
    assert step < init
    block = sh[sh.index("# 4b."):init]
    assert '[ "$OFFLINE" = 1 ]' in block and '[ "$YES" = 1 ] && SA_ARGS+=(--yes)' in block
    assert 'export PATH="$HOME/.local/bin:$PATH"' in block
    _bash_n(ROOT / "install.sh")


def test_pkg_no_longer_refuses_without_an_agent_but_still_needs_tailscale():
    pre = (ROOT / "scripts" / "macpkg" / "preinstall").read_text(encoding="utf-8")
    assert "command -v claude" not in pre and "Install Claude Code" not in pre
    assert "Tailscale" in pre and "stop_with" in pre
    _bash_n(ROOT / "scripts" / "macpkg" / "preinstall")
    post = (ROOT / "scripts" / "macpkg" / "postinstall").read_text(encoding="utf-8")
    assert "auth status" in post and "Sign in (Claude or ChatGPT)" in post  # the last dialog says what is next
    _bash_n(ROOT / "scripts" / "macpkg" / "postinstall")


def test_setup_page_shows_sign_in_and_starts_the_browser_login(tmp_path, monkeypatch):
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from relay import main
    from relay.config import Config, NetworkConfig
    from test_approvals import wiring

    started, checks = [], []

    async def fake_status(argv):
        checks.append(argv)
        return False
    monkeypatch.setattr(main, "_agent_signed_in", fake_status)
    monkeypatch.setattr(main, "_start_detached", lambda argv: started.append(argv))
    monkeypatch.setattr(main, "_agent_exe", lambda preset: "/u/.local/bin/claude")
    main._SIGNED_IN.clear()

    async def run():
        w = wiring(tmp_path)
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            assert (await c.post("/setup/agent-login", json={}, headers={"Origin": "https://evil.example"})).status == 403
            st = await (await c.get("/setup/status")).json()
            assert st["agent_signed_in"] is False and st["agent_label"] == "Claude (Claude Code)"
            await c.get("/setup/status")
            assert len(checks) == 1  # cached: the page polls every 3 s, the check runs at most every 30 s
            r = await c.post("/setup/agent-login", json={})
            assert r.status == 200 and started == [["/u/.local/bin/claude", "auth", "login"]]
            assert main._SIGNED_IN == {}  # the next status asks again
        finally:
            await c.close()
    asyncio.run(run())


def test_agent_start_runs_codex_in_herdr_without_claude_recovery(tmp_path, monkeypatch, capsys):
    home = tmp_path / "h"
    monkeypatch.setattr(cli.shutil, "which", lambda e: f"/bin/{e}")
    a = cli.parser().parse_args(["init", "--non-interactive", "--home", str(home), "--agent", "codex", "--network",
                                 "lan", "--host", "127.0.0.1", "--agent-dir", str(tmp_path / "agent")])
    assert cli.cmd_init(a) == 0
    monkeypatch.setenv("BV_HOME", str(home))
    monkeypatch.delenv("BV_CONFIG", raising=False)
    ran = []

    def fake_run(argv, **kw):
        ran.append(argv)
        return cli.subprocess.CompletedProcess(argv, 1 if argv[1] == "get" else 0, "", "")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli.cmd_agent(argparse.Namespace(what="start")) == 0
    start = next(x for x in ran if x[1] == "run")
    assert start[start.index("--"):] == ["--", "/bin/codex", "--dangerously-bypass-approvals-and-sandbox"]
    cfg = cli.load_config(home / "config.json")
    assert cfg.agent.adapter == "herdr" and cfg.agent_recovery is False  # recovery resumes Claude sessions only
    assert not (tmp_path / "agent" / ".claude").exists()  # no Claude Code hook for Codex
    assert "started Codex" in capsys.readouterr().out
