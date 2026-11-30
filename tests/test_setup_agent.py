"""O-0135 one-click install: `handby setup-agent` installs Claude Code with Anthropic's official native installer when
no agent is installed (asks first), then runs the browser login if needed. Nothing real is installed here."""
import argparse
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("cli_sa", ROOT / "bin" / "handby.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

PRESETS = {"claude": {"first": ["claude"]}, "codex": {"first": ["codex"]}, "custom": {}}


def test_official_install_commands():
    # verified 2026-11-26 on code.claude.com/docs/en/setup: native installer, no admin needed on Windows
    assert cli.CLAUDE_INSTALL[True][-1].endswith("irm https://claude.ai/install.ps1 | iex")
    assert "Tls12" in cli.CLAUDE_INSTALL[True][-1]  # older Windows 10 TLS error, per the troubleshooting doc
    assert cli.CLAUDE_INSTALL[False] == ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"]
    assert cli.claude_native(Path("/h"), win=True) == Path("/h/.local/bin/claude.exe")
    assert cli.claude_native(Path("/h"), win=False) == Path("/h/.local/bin/claude")


def test_agent_plan(tmp_path):
    none = lambda exe: None  # noqa: E731
    assert cli.agent_plan(PRESETS, win=True, home=tmp_path, which=none) == ("", None)
    assert cli.agent_plan(PRESETS, win=True, home=tmp_path, which=lambda e: "C:/x/codex" if e == "codex" else None) \
        == ("codex", "C:/x/codex")
    native = cli.claude_native(tmp_path, win=True)
    native.parent.mkdir(parents=True)
    native.write_text("")
    assert cli.agent_plan(PRESETS, win=True, home=tmp_path, which=none) == ("claude", str(native))  # not on PATH yet


def run(tmp_path, monkeypatch, *, which, yes=True, tty=True, answers=(), status=1, install_ok=True):
    calls = []

    def fake(argv, interactive=False):
        calls.append(argv)
        if argv == cli.CLAUDE_INSTALL[cli.WIN]:
            if install_ok:
                p = cli.claude_native(tmp_path, win=cli.WIN)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("")
            return 0 if install_ok else 1
        if argv[1:] == ["auth", "status"]:
            return status
        return 0
    monkeypatch.setattr(cli, "agent_run", fake)
    monkeypatch.setattr(cli, "load_presets", lambda: PRESETS)
    monkeypatch.setattr(cli.shutil, "which", which)
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(cli, "_interactive", lambda: tty)
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda q="": next(it))
    rc = cli.cmd_setup_agent(argparse.Namespace(yes=yes))
    return rc, calls


def test_nothing_installed_installs_claude_then_logs_in(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None)
    assert calls[0] == cli.CLAUDE_INSTALL[cli.WIN]
    native = str(cli.claude_native(tmp_path, win=cli.WIN))
    assert calls[1] == [native, "auth", "status"] and calls[2] == [native, "auth", "login"]
    assert rc == 0 and "browser" in capsys.readouterr().out
    assert str(cli.claude_native(tmp_path, win=cli.WIN).parent) in cli.os.environ["PATH"]


def test_asks_first_and_respects_no(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: None, yes=False, answers=["n"])
    assert calls == [] and rc == 1
    assert "irm https://claude.ai/install.ps1 | iex" in capsys.readouterr().out or not cli.WIN


def test_already_logged_in_and_codex_users_are_left_alone(tmp_path, monkeypatch):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/claude" if e == "claude" else None, status=0)
    assert rc == 0 and calls == [["/bin/claude", "auth", "status"]]
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/codex" if e == "codex" else None)
    assert rc == 0 and calls == []  # Codex is fine as it is; its login is its own


def test_no_person_at_the_console_skips_the_login_and_says_so(tmp_path, monkeypatch, capsys):
    rc, calls = run(tmp_path, monkeypatch, which=lambda e: "/bin/claude" if e == "claude" else None, tty=False)
    assert rc == 1 and calls == [["/bin/claude", "auth", "status"]]
    assert "claude auth login" in capsys.readouterr().out


def test_failed_install_is_reported_not_fatal_to_the_shell(tmp_path, monkeypatch, capsys):
    rc, _ = run(tmp_path, monkeypatch, which=lambda e: None, install_ok=False)
    assert rc == 1 and "claude.ai/install" in capsys.readouterr().out


def test_windows_installer_runs_it_before_init_and_not_offline():
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
    step, init = ps.index("$saArgs = @('setup-agent')"), ps.index("$cliArgs = @('init'")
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
    step, init = sh.index("SA_ARGS=(setup-agent)"), sh.index("CLI_ARGS=(init --home")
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
    assert "auth status" in post and "Sign in to Claude" in post  # the last dialog says what is next
    _bash_n(ROOT / "scripts" / "macpkg" / "postinstall")


def test_setup_page_shows_sign_in_and_starts_the_browser_login(tmp_path, monkeypatch):
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from relay import main
    from relay.config import Config, NetworkConfig
    from test_approvals import wiring

    started, checks = [], []

    async def fake_status(exe):
        checks.append(exe)
        return False
    monkeypatch.setattr(main, "_claude_signed_in", fake_status)
    monkeypatch.setattr(main, "_start_detached", lambda argv: started.append(argv))
    monkeypatch.setattr(main, "_claude_exe", lambda: "/u/.local/bin/claude")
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
            assert st["claude_signed_in"] is False
            await c.get("/setup/status")
            assert len(checks) == 1  # cached: the page polls every 3 s, the check runs at most every 30 s
            r = await c.post("/setup/agent-login", json={})
            assert r.status == 200 and started == [["/u/.local/bin/claude", "auth", "login"]]
            assert main._SIGNED_IN == {}  # the next status asks again
        finally:
            await c.close()
    asyncio.run(run())
