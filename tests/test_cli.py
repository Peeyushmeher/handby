"""Task 6: the CLI (bin/<slug>.py). Temp homes and fake values only; nothing touches real ports or PATH."""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from relay.config import load_config
from relay.naming import APP_SLUG

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("cli", ROOT / "bin" / f"{APP_SLUG}.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

FAKE_DG = "dg-FAKE-secret-value-123"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("BV_CONFIG", raising=False)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    return monkeypatch


def init(home: Path, *extra: str, agent="claude", network="lan", host="127.0.0.1") -> int:
    if "--ports" not in extra:  # never default to 7880/8787/8788: a live relay may own them
        extra = (*extra, "--ports", f"{free_port()},{free_port()},{free_port()}")
    args = ["init", "--non-interactive", "--home", str(home), "--agent", agent,
            "--network", network, "--host", host, *extra]
    return cli.main(args)


def env_names(p: Path) -> set[str]:
    return {l.split("=", 1)[0] for l in p.read_text(encoding="utf-8").splitlines() if "=" in l}


def test_init_non_interactive_writes_config_and_env_names(tmp_path, env, capsys):
    home = tmp_path / "h"
    assert init(home, "--ports", "17880,18787,18788", "--name", "Ana") == 0
    cfg = load_config(home / "config.json")
    assert cfg.home == home and cfg.user_name == "Ana"
    assert (cfg.livekit_port, cfg.speak_port, cfg.token_port) == (17880, 18787, 18788)
    assert cfg.network.mode == "lan" and cfg.network.host == "127.0.0.1"
    assert cfg.network.public_livekit_url == "ws://127.0.0.1:17880"
    assert cfg.agent.adapter == "headless" and cfg.agent.preset == "claude"
    # P6: no LiveKit key pair in the user's home (the helper makes it in its own data dir)
    assert not (home / ".env.livekit").exists()
    assert not any("LIVEKIT_API_SECRET" in f.read_text(encoding="utf-8", errors="replace")
                   for f in home.rglob("*") if f.is_file() and f.stat().st_size < 1_000_000)
    shim = home / "bin" / ("speak.cmd" if os.name == "nt" else "speak")
    assert shim.exists()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_init_says_the_agent_gets_full_access(tmp_path, env, capsys, agent):
    assert init(tmp_path / "h", agent=agent) == 0
    out = capsys.readouterr().out
    assert "full access to this computer" in out and agent in out


def test_init_custom_agent_cmd(tmp_path, env):
    home = tmp_path / "h"
    assert init(home, "--agent-cmd", json.dumps(["python", "fake.py"]), agent="custom") == 0
    cfg = load_config(home / "config.json")
    assert cfg.agent.preset == "custom" and cfg.agent.cmd == ["python", "fake.py"]


def test_init_idempotent_keeps_secrets(tmp_path, env):
    home = tmp_path / "h"
    ports = ("--ports", f"{free_port()},{free_port()},{free_port()}")
    init(home, *ports)
    (home / ".env").write_text(f"DEEPGRAM_API_KEY={FAKE_DG}\n", encoding="utf-8")
    (home / "agent-session.json").write_text('{"preset": "claude", "session": "s1"}', encoding="utf-8")
    assert init(home, "--name", "Bo", *ports) == 0
    assert FAKE_DG in (home / ".env").read_text(encoding="utf-8")
    assert "s1" in (home / "agent-session.json").read_text(encoding="utf-8")
    assert load_config(home / "config.json").user_name == "Bo"


def test_init_home_with_spaces_unicode(tmp_path, env):
    home = tmp_path / "José Pérez" / f".{APP_SLUG}"
    p = free_port()
    assert init(home, "--ports", f"{free_port()},{p},{free_port()}") == 0
    assert load_config(home / "config.json").home == home
    # the speak shim runs from that path and reaches our CLI: relay down -> exit 2
    shim = home / "bin" / ("speak.cmd" if os.name == "nt" else "speak")
    argv = ["cmd", "/c", str(shim)] if os.name == "nt" else [str(shim)]
    r = subprocess.run([*argv, "--reply", "hi"], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "BV_HOME": ""})
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert "not running" in r.stderr


def test_init_lan_creates_cert(tmp_path, env):
    home = tmp_path / "h"
    init(home, network="lan", host="127.0.0.1")
    assert (home / "tls" / "cert.pem").exists() and (home / "tls" / "key.pem").exists()


def test_init_tailscale_no_cert(tmp_path, env):
    home = tmp_path / "h"
    init(home, network="tailscale", host="192.0.2.9")
    assert not (home / "tls").exists()
    assert load_config(home / "config.json").network.public_livekit_url == ""


def test_init_renders_rules_for_preset(tmp_path, env):
    home = tmp_path / "h"
    init(home, agent="codex")
    rules = home / "agent" / "AGENTS.md"
    assert rules.exists() and f"<!-- {APP_SLUG}:start -->" in rules.read_text(encoding="utf-8")
    assert not (home / "agent" / "CLAUDE.md").exists()


def test_init_rejects_unknown_agent(tmp_path, env):
    assert init(tmp_path / "h", agent="nope") == 1


def test_speak_shim_posts_to_configured_port(tmp_path, env):
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            body = b'{"queued": 1}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tmp_path / "h"
    init(home, "--ports", f"17880,{srv.server_port},17882")
    env.setenv("BV_HOME", str(home))
    try:
        assert cli.main(["speak", "--reply", "hello", "there"]) == 0
    finally:
        srv.shutdown()
    assert got == [("/speak", {"text": "hello there", "reply": True})]


class PairCode(BaseHTTPRequestHandler):
    def do_POST(self):
        assert self.path == "/pair-code"
        self.rfile.read(int(self.headers.get("Content-Length") or 0))  # read the request: else Windows may abort it
        body = json.dumps({"url": "https://192.168.1.5:8788", "code": "C0DE", "fp": "ab" * 32}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_pair_print_json_shape(tmp_path, env, capsys):
    srv = HTTPServer(("127.0.0.1", 0), PairCode)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tmp_path / "h"
    init(home, "--ports", f"17880,{srv.server_port},17882")
    env.setenv("BV_HOME", str(home))
    capsys.readouterr()
    try:
        assert cli.main(["pair", "--print-json"]) == 0
    finally:
        srv.shutdown()
    d = json.loads(capsys.readouterr().out)
    assert d["url"] == "https://192.168.1.5:8788" and d["code"] == "C0DE" and d["fp"] == "ab" * 32
    assert d["link"].startswith(f"{APP_SLUG}://pair?v=1&m=lan&u=https%3A%2F%2F192.168.1.5%3A8788&c=C0DE&n=")
    assert d["link"].endswith("&fp=" + "ab" * 32)


def test_pair_relay_down_exit_2(tmp_path, env):
    home = tmp_path / "h"
    init(home, "--ports", f"17880,{free_port()},17882")
    env.setenv("BV_HOME", str(home))
    assert cli.main(["pair"]) == 2


def doctor(home, env, capsys, **probes):
    env.setenv("BV_HOME", str(home))
    probes.setdefault("agent_version", lambda exe: "fake 1.0")  # never run the real agent CLI
    probes.setdefault("agent_run", lambda argv, interactive=False, quiet=False: 0)  # nor its `auth status`
    probes.setdefault("network_category", lambda host: None)
    for k, v in probes.items():
        env.setattr(cli, k, v)
    capsys.readouterr()
    rc = cli.main(["doctor"])
    return rc, capsys.readouterr().out


def test_doctor_reports_busy_port(tmp_path, env, capsys):
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    port = busy.getsockname()[1]
    home = tmp_path / "h"
    init(home, "--ports", f"{free_port()},{free_port()},{port}")
    try:
        rc, out = doctor(home, env, capsys)
    finally:
        busy.close()
    assert rc == 1
    assert any(l.startswith("FIX") and str(port) in l for l in out.splitlines()), out


def test_doctor_never_prints_secret_values(tmp_path, env, capsys):
    home = tmp_path / "h"
    init(home)
    (home / ".env").write_text(f"DEEPGRAM_API_KEY={FAKE_DG}\n", encoding="utf-8")
    _, out = doctor(home, env, capsys)
    assert "Deepgram key present" in out
    assert FAKE_DG not in out
    assert "safety helper: in-process" in out  # P6: reported, not failed


def test_doctor_no_deepgram_key_is_ok_with_local_whisper(tmp_path, env, capsys):
    """The Deepgram key is optional now: without it, speech-to-text runs on this computer."""
    home = tmp_path / "h"
    init(home)
    rc, out = doctor(home, env, capsys)
    assert any(l.startswith("OK") and "no Deepgram key" in l and "/setup" in l for l in out.splitlines()), out
    assert not any(l.startswith("FIX") and "Deepgram" in l for l in out.splitlines()), out


def test_doctor_lan_public_profile_flagged(tmp_path, env, capsys):
    home = tmp_path / "h"
    init(home, network="lan", host="127.0.0.1")
    _, out = doctor(home, env, capsys, network_category=lambda host: "Public")
    assert any(l.startswith("FIX") and "Public" in l for l in out.splitlines()), out
    _, out = doctor(home, env, capsys, network_category=lambda host: "Private")
    assert not any("Public" in l for l in out.splitlines() if l.startswith("FIX")), out


def test_devices_and_revoke(tmp_path, env, capsys):
    """Relay down: the CLI asks the installed helper itself (in-process mode has none outside the relay)."""
    from helper_stub import HelperStub
    home = tmp_path / "h"
    init(home)
    env.setenv("BV_HOME", str(home))
    assert cli.main(["devices"]) == 2  # in-process, relay down: nobody to ask
    h = HelperStub()
    dev, _ = h.pair_phone("Ana's iPhone", key=False)
    env.setattr(cli, "cli_helper", lambda cfg, connect_wait=5: h)
    capsys.readouterr()
    assert cli.main(["devices"]) == 0
    assert dev in capsys.readouterr().out
    assert cli.main(["revoke", "nope"]) == 1
    capsys.readouterr()
    assert cli.main(["revoke", dev]) == 1 and "admin revoke" in capsys.readouterr().err  # review M1: no key
    assert dev in h.devices
    keyed, _ = h.pair_phone("iPhone", key=True)  # a phone with Face ID: its yes (relay up), or admin
    capsys.readouterr()
    assert cli.main(["revoke", keyed]) == 0 and "admin revoke" in capsys.readouterr().out and keyed in h.devices


def test_up_never_starts_livekit(tmp_path, env, monkeypatch):
    """P6: livekit-server is the safety helper's child (its keys never in the user's env); `up` runs the relay only."""
    home = tmp_path / "h"
    init(home)
    cfg = load_config(home / "config.json")
    started = []
    monkeypatch.setattr(cli.subprocess, "Popen", lambda argv, **k: started.append(argv) or _Proc())
    ticks = iter(range(3))
    monkeypatch.setattr(cli.time, "sleep", lambda _: next(ticks, None) is None and cli._stop())
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(cli, "_kill", lambda p, hard=False: None)
    assert cli.up_foreground(cfg, tick=0) == 0
    assert len(started) == 1 and "relay.main" in started[0] and not any("livekit" in str(a) for a in started[0])


def test_admin_is_only_a_launcher_for_the_admin_only_tool(tmp_path, env, monkeypatch):
    """review R1: nothing of this user's install (venv python, bin/handby.py) runs elevated: `handby admin` opens
    relay/helper/admin.py from the admin-only code dir with the helper's own interpreter."""
    from relay import helper_api
    home = tmp_path / "h"
    init(home)
    env.setenv("BV_HOME", str(home))
    code = tmp_path / "code"
    monkeypatch.setattr(helper_api, "paths", lambda *a: {"code": code})
    assert cli.main(["admin", "resume"]) == 2  # not installed (no host.json): nothing launched
    monkeypatch.undo()
    w = cli.admin_launch_argv(["revoke", "abc123"], win=True)
    assert w[0] == "powershell" and "-Verb RunAs" in w[-1]
    assert "Program Files" in w[-1] and "helper\\python\\python.exe" in w[-1] and "-m relay.helper.admin revoke abc123" in w[-1]
    assert cli.sys.executable not in w[-1] and "handby.py" not in w[-1]
    m = cli.admin_launch_argv(["pair"], win=False)
    assert m[0] == "osascript" and "sudo /Library/Frameworks/Python.framework" in m[2] and "relay.helper.admin pair" in m[2]
    assert "/Library/Application Support/Handby/helper" in m[2]
    for bad in (["revoke", "x; rm -rf /"], ["tiers", "a=$(id)"], ["revoke", "'"]):
        with pytest.raises(ValueError):
            cli.admin_launch_argv(bad, win=True)


def test_path_with_appends_once():
    sep = os.pathsep
    assert cli.path_with("/h/bin", sep.join(["/a", "/b"])) == sep.join(["/a", "/b", "/h/bin"])
    assert cli.path_with("/h/bin", sep.join(["/a", "/h/bin/"])) is None


def test_revoke_goes_through_running_relay(tmp_path, env):
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            body = b'{"revoked": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tmp_path / "h"
    init(home, "--ports", f"17880,{srv.server_port},17882")
    env.setenv("BV_HOME", str(home))
    try:
        assert cli.main(["revoke", "abc123"]) == 0
    finally:
        srv.shutdown()
    assert got == [("/revoke", {"device_id": "abc123"})]


def _fake_relay():
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = b'{"error": "want {\\"device_id\\": str}"}'
            self.send_response(400)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_doctor_ports_held_by_own_running_relay_are_ok(tmp_path, env, capsys):
    srv = _fake_relay()
    lk = socket.socket()
    lk.bind(("127.0.0.1", 0))
    lk.listen()
    home = tmp_path / "h"
    init(home, "--ports", f"{lk.getsockname()[1]},{srv.server_port},{free_port()}")
    try:
        _, out = doctor(home, env, capsys)
    finally:
        srv.shutdown()
        lk.close()
    ports = [l for l in out.splitlines() if " port " in f" {l}"]
    assert len(ports) == 3 and all(l.startswith("OK") for l in ports), out
    assert sum("in use by the running" in l for l in ports) == 2, out


def test_doctor_flags_missing_livekit_while_relay_runs(tmp_path, env, capsys):
    srv = _fake_relay()
    home = tmp_path / "h"
    init(home, "--ports", f"{free_port()},{srv.server_port},{free_port()}")
    try:
        _, out = doctor(home, env, capsys)
    finally:
        srv.shutdown()
    assert any(l.startswith("FIX") and "livekit_port" in l and "restart" in l for l in out.splitlines()), out


def test_doctor_probes_token_port_on_network_host(tmp_path, env, capsys):
    home = tmp_path / "h"
    init(home, network="tailscale", host="192.0.2.7")
    seen = []
    doctor(home, env, capsys, listening=lambda port, host="127.0.0.1": seen.append((port, host)) or False,
           tailscale_exe=lambda: "no-such-tailscale-exe")
    cfg = load_config(home / "config.json")
    assert (cfg.token_port, "192.0.2.7") in seen and (cfg.speak_port, "127.0.0.1") in seen


class _Proc:
    def __init__(self, *a, **k):
        self.returncode, self.signals = None, []

    def poll(self):
        return self.returncode

    def kill(self):
        self.signals.append("kill")
        self.returncode = -9

    def terminate(self):
        self.signals.append("term")
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode


def test_kill_hard_sigkills(monkeypatch):
    p = _Proc()
    monkeypatch.setattr(cli, "WIN", False)
    cli._kill(p, hard=True)
    q = _Proc()
    cli._kill(q)
    assert (p.signals, q.signals) == (["kill"], ["term"])


def test_doctor_flags_long_lived_pairing_cert(tmp_path, env, capsys, monkeypatch):
    from relay import tls
    home = tmp_path / "h"
    init(home, network="lan", host="127.0.0.1")
    monkeypatch.setattr(tls, "VALID_DAYS", 3650)
    (home / "tls" / "cert.pem").unlink()
    tls.ensure_cert(home / "tls", "127.0.0.1")
    _, out = doctor(home, env, capsys)
    assert any(l.startswith("FIX") and "825" in l and "pair" in l for l in out.splitlines()), out


def test_agent_install_commands(tmp_path, env, capsys, monkeypatch):
    """O-0092: what an installing agent needs: --agent-dir, doctor/status --json, pair --wait-paired, key needs a TTY."""
    home, work = tmp_path / "h", tmp_path / "my work"
    assert init(home, "--agent-dir", str(work)) == 0
    cfg = load_config(home / "config.json")
    assert cfg.agent.cwd == work.resolve() and (work / "CLAUDE.md").exists()

    rc, _ = doctor(home, env, capsys)
    assert cli.main(["doctor", "--json"]) == rc == 1  # no Deepgram key, no models
    d = json.loads(capsys.readouterr().out)
    assert d["ok"] is False and any(c["ok"] and "no Deepgram key" in c["msg"] for c in d["checks"])

    assert cli.main(["status", "--json"]) == 2  # relay down
    st = json.loads(capsys.readouterr().out)
    assert st["running"] is False and st["paired"] is False and st["agent_dir"] == str(work.resolve())

    seen = {}  # what the running relay's /setup/status says (P6: the helper has the phones)
    monkeypatch.setattr(cli, "relay_status", lambda c: seen)
    assert cli.wait_paired(cfg, 0, 9, tick=0, page_grace=0) == "no_page" and cli.wait_paired(cfg, 0, 0, tick=0) == "timeout"
    seen["code_at"] = time.time()  # the page (or `pair --terminal`) made a code: wait for the phone
    assert cli.wait_paired(cfg, time.time() - 5, 0, tick=0, page_grace=0) == "timeout"
    seen["devices"] = [{"id": "d1", "name": "iPhone", "added": 100}]
    assert cli.wait_paired(cfg, 50, 0, tick=0) == "paired"

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    assert cli.main(["key"]) == 1 and "setup page" in capsys.readouterr().err


def test_uninstall_undoes_this_users_install(tmp_path, env, capsys, monkeypatch):
    """O-0092 B6: login item, PATH, Desktop icon, voice-rules block (user text kept); --purge deletes the home."""
    from relay import autostart
    home, work, fake_home = tmp_path / "h", tmp_path / "work", tmp_path / "user"
    (work).mkdir()
    (work / "CLAUDE.md").write_text("# my own notes\n", encoding="utf-8")
    assert init(home, "--agent-dir", str(work)) == 0
    assert "handby:start" in (work / "CLAUDE.md").read_text(encoding="utf-8").replace(APP_SLUG, "handby")
    (fake_home / "Desktop").mkdir(parents=True)
    (fake_home / "Desktop" / "Handby.url").write_text("x", encoding="utf-8")
    calls = []
    monkeypatch.setattr(autostart, "remove", lambda cfg=None: calls.append("autostart") or True)
    monkeypatch.setattr(cli, "remove_from_user_path", lambda d: calls.append(("path", d)) or True)
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda c: fake_home))
    env.setenv("BV_HOME", str(home))
    (home / "up.pid").write_text("not a pid", encoding="ascii")
    assert cli.main(["uninstall"]) == 0
    assert calls == ["autostart", ("path", home / "bin")]
    assert (work / "CLAUDE.md").read_text(encoding="utf-8") == "# my own notes\n"
    assert not (fake_home / "Desktop" / "Handby.url").exists() and home.exists() and not (home / "up.pid").exists()
    assert cli.main(["uninstall", "--purge"]) == 0 and not home.exists()
    # O-0117: it says what it left behind and how to remove each one
    out = capsys.readouterr().out
    left = out[out.index("Not removed"):]
    for thing in ("Tailscale", "Deepgram", "iPhone", "Python"):
        assert thing in left, thing


def test_uninstall_also_plans_vendor_removal(tmp_path):
    """O-0117: the one-click uninstaller can also remove Tailscale and/or Claude Code. Their own uninstallers or the
    files their installer made; never the user's ~/.claude (settings, memory, sessions)."""
    home = tmp_path / "u"
    npm_claude = tmp_path / "npm" / "claude.cmd"
    native = home / ".local" / "bin" / "claude.exe"
    win = cli.vendor_uninstall("tailscale", win=True, home=home, which=lambda n: None, brew=False)
    assert win == [("run", ["winget", "uninstall", "--id", "Tailscale.Tailscale", "-e"])]
    assert cli.vendor_uninstall("claude", win=True, home=home, which=lambda n: str(npm_claude), brew=False) == [
        ("run", ["npm", "uninstall", "-g", "@anthropic-ai/claude-code"])]
    nat = cli.vendor_uninstall("claude", win=True, home=home, which=lambda n: str(native), brew=False)
    assert nat == [("delete", native), ("delete", home / ".local" / "share" / "claude")]
    assert all(home / ".claude" != p for _, p in nat)
    assert cli.vendor_uninstall("claude", win=True, home=home, which=lambda n: None, brew=False) == []
    assert cli.vendor_uninstall("tailscale", win=False, home=home, which=lambda n: None, brew=True) == [
        ("run", ["brew", "uninstall", "--cask", "tailscale"])]
    assert cli.vendor_uninstall("tailscale", win=False, home=home, which=lambda n: None, brew=False) == [
        ("run", ["osascript", "-e", 'quit app "Tailscale"']), ("delete", Path("/Applications/Tailscale.app"))]


def test_remove_rules_deletes_a_file_we_made(tmp_path):
    from relay.render import END, START, remove_rules
    f = tmp_path / "AGENTS.md"
    f.write_text(f"{START}\nrules\n{END}\n", encoding="utf-8")
    assert remove_rules(f) and not f.exists() and not remove_rules(f)


def test_doctor_flags_legacy_open_token(tmp_path, env, capsys):
    home = tmp_path / "h"
    init(home)
    d = json.loads((home / "config.json").read_text(encoding="utf-8"))
    (home / "config.json").write_text(json.dumps({**d, "legacy_open_token": True}), encoding="utf-8")
    _, out = doctor(home, env, capsys)
    assert any(l.startswith("FIX") and "legacy_open_token" in l for l in out.splitlines()), out


# --- O-0117 faster setup: no questions, Tailscale folded into the installer ---

def test_defaults_instead_of_questions():
    assert cli.default_user_name("you", "ana.lee") == "Ana"
    assert cli.default_user_name("you", "") == "you"
    assert cli.default_user_name("Sam", "ana") == "Sam"  # an earlier answer wins
    presets = {"claude": {"first": ["claude"]}, "codex": {"first": ["codex"]}, "custom": {"first": []}}
    assert cli.detect_agent(presets, lambda exe: exe == "codex") == "codex"
    assert cli.detect_agent(presets, lambda exe: True) == "claude"  # first preset that is installed
    assert cli.detect_agent(presets, lambda exe: False) == "claude"  # none: the default, init then says how to install


def test_tailscale_plan_installs_silently_then_one_login():
    w = cli.tailscale_plan(win=True, installed=False, online=False, brew=False)
    assert w[0] == ["winget", "install", "-e", "--id", "Tailscale.Tailscale", "--silent",
                    "--accept-package-agreements", "--accept-source-agreements"]
    assert w[1] == ["tailscale", "up"]
    assert cli.tailscale_plan(win=True, installed=True, online=True, brew=False) == []
    assert cli.tailscale_plan(win=True, installed=True, online=False, brew=False) == [["tailscale", "up"]]
    m = cli.tailscale_plan(win=False, installed=False, online=False, brew=True)
    assert m == [["brew", "install", "--cask", "tailscale"], ["open", "-a", "Tailscale"]]
    # a Mac without Homebrew: the App Store page (one click there), then the app's own login
    assert cli.tailscale_plan(win=False, installed=False, online=False, brew=False) == [
        ["open", cli.TAILSCALE_MAC_DOWNLOAD]]


def test_tailscale_login_url_is_found_in_its_output():
    out = "\nTo authenticate, visit:\n\n\thttps://login.tailscale.com/a/1a2b3c4d\n\n"
    assert cli.login_url(out) == "https://login.tailscale.com/a/1a2b3c4d"
    assert cli.login_url("Success.") is None


def test_deepgram_key_by_browser_login(tmp_path):
    """O-0117: Deepgram's official CLI (deepctl, github.com/deepgram/cli): `dg login` = browser sign-in with a code,
    then `dg -o json keys --create` makes the key; we save it to .env and log the CLI out. The person never
    copies or pastes a key; it never goes through a chat or onto a command line."""
    calls, saved = [], {}
    created = '{"created_key": {"key": "dg-secret-123", "api_key_id": "k1"}}'

    def run(argv, capture=False, timeout=None):
        calls.append(argv)
        return (0, created if "keys" in argv else "")

    assert cli.deepgram_browser_key("dg", run, lambda k: saved.setdefault("k", k), label="Handby on pc") is True
    assert saved == {"k": "dg-secret-123"}
    assert calls[0] == ["dg", "login"]
    assert calls[1] == ["dg", "-o", "json", "keys", "--create", "--comment", "Handby on pc"]
    assert calls[2] == ["dg", "logout"]
    assert not any("dg-secret-123" in " ".join(c) for c in calls)
    # login refused or no key in the answer: nothing saved, the setup page paste box is the fallback
    saved.clear()
    assert cli.deepgram_browser_key("dg", lambda a, capture=False, timeout=None: (1, ""), saved.setdefault, label="x") is False
    assert cli.deepgram_browser_key("dg", lambda a, capture=False, timeout=None: (0, "{}"), lambda k: saved.setdefault("k", k),
                                    label="x") is False and saved == {}


def test_deepctl_is_pinned_in_its_own_venv(tmp_path):
    cmds = cli.deepctl_install(tmp_path / "tools", python="py")
    assert cmds[0] == ["py", "-m", "venv", str(tmp_path / "tools" / "deepgram")]
    assert cmds[1][-1] == f"deepctl=={cli.DEEPCTL_VERSION}" and cli.DEEPCTL_VERSION == "0.5.0"


def _fake_mac(monkeypatch):
    import platform
    from relay import firewall
    monkeypatch.setattr(cli, "MAC", True)
    monkeypatch.setattr(cli, "WIN", False)
    monkeypatch.setattr(firewall, "MAC", True, raising=False)
    monkeypatch.setattr(platform, "mac_ver", lambda: ("15.1", ("", "", ""), "arm64"))
    monkeypatch.setattr(platform, "machine", lambda: "arm64")


def test_mac_install_steps_survive_a_deepgram_login_timeout(tmp_path, env, capsys, monkeypatch):
    """O-0135 (her Mac): `dg login` said "Authentication timed out", then a traceback, and the setup page never
    came up. Every handby.py call install.sh makes must return a code (never raise) with a fake darwin."""
    _fake_mac(monkeypatch)
    home = tmp_path / "h"
    assert init(home, network="lan") == 0
    env.setenv("BV_HOME", str(home))
    dg = tmp_path / "dg"
    monkeypatch.setattr(cli, "deepctl_exe", lambda tools: dg)
    dg.write_text("x", encoding="utf-8")  # exists, so no install; the run below fakes the timeout
    monkeypatch.setattr(cli, "_run", lambda argv, capture=False, timeout=None:
                        (1, "") if argv[1] == "login" else (0, ""))
    for argv in (["key", "--browser", "--if-missing"], ["doctor"], ["pair", "--wait", "0.5"]):
        rc = cli.main(argv)
        assert isinstance(rc, int), argv
    out = capsys.readouterr()
    assert "Traceback" not in out.out + out.err
    assert "setup page" in out.out + out.err


def test_deepgram_login_has_a_time_limit(tmp_path):
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    t = time.monotonic()
    assert cli._run(slow, timeout=1)[0] != 0
    assert time.monotonic() - t < 10
    assert cli.DEEPGRAM_LOGIN_S <= 300


def test_a_crash_in_any_command_is_one_line_and_logged(tmp_path, env, capsys, monkeypatch):
    log = tmp_path / "install.log"
    env.setenv("HANDBY_LOG", str(log))
    monkeypatch.setattr(cli, "cmd_doctor", lambda a: 1 / 0)
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr()
    assert "Traceback" not in out.out + out.err and "doctor failed" in out.err
    assert "ZeroDivisionError" in log.read_text(encoding="utf-8")


def test_ask_and_control_pass_their_arguments_through(monkeypatch):
    """O-0139: `handby ask ...` -> relay.approvals CLI; `handby control ...` -> relay.desktop CLI."""
    from relay import approvals, desktop
    got = []
    monkeypatch.setattr(approvals, "cli", lambda a: got.append(("ask", a)) or 0)
    monkeypatch.setattr(desktop, "cli", lambda a: got.append(("control", a)) or 0)
    assert cli.main(["ask", "payment", "--summary", "Kleenex $22.50 card 5705", "--param", "total=22.50"]) == 0
    assert cli.main(["ask", "verify-audit"]) == 0
    assert cli.main(["control", "click", "10", "20", "--double"]) == 0
    assert got == [("ask", ["ask", "payment", "--summary", "Kleenex $22.50 card 5705", "--param", "total=22.50"]),
                   ("ask", ["verify-audit"]), ("control", ["click", "10", "20", "--double"])]


def test_doctor_flags_claude_code_not_signed_in(tmp_path, env, capsys):
    """O-0135: installed is not enough; doctor (the installer's last step) says to sign in."""
    home = tmp_path / "h"
    init(home, "--agent", "claude")
    env.setattr(cli.shutil, "which", lambda exe: "/fake/claude" if exe == "claude" else None)
    _, out = doctor(home, env, capsys, agent_run=lambda argv, interactive=False, quiet=False: 1 if argv[1:] == ["auth", "status"] else 0)
    assert any(l.startswith("FIX") and "claude auth login" in l for l in out.splitlines()), out
    _, out = doctor(home, env, capsys)
    assert any(l.startswith("OK") and "Claude (Claude Code) signed in" in l for l in out.splitlines()), out


def test_helper_installer_runs_with_one_admin_prompt(tmp_path, env, monkeypatch):
    """P6: rollback / uninstall of the safety helper go through install_{win,mac}.py with one UAC / password prompt."""
    home = tmp_path / "h"
    init(home)
    cfg = load_config(home / "config.json")
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **k: ran.append(argv) or type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(cli, "WIN", True)
    monkeypatch.setattr(cli, "MAC", False)
    assert cli.run_helper_installer(cfg, ["--remove", "--purge"]) == 0
    ps = ran[-1][-1]
    assert ran[-1][0] == "powershell" and "-Verb RunAs" in ps and "-m relay.helper.install_win" in ps
    assert "--owner-sid $sid" in ps and "--remove --purge" in ps and str(home) in ps  # the installed copy (S6)
    monkeypatch.setattr(cli, "WIN", False)
    monkeypatch.setattr(cli, "MAC", True)
    assert cli.run_helper_installer(cfg, ["--rollback"]) == 0
    assert ran[-1][0] == "osascript" and "with administrator privileges" in ran[-1][-1]
    assert "-m relay.helper.install_mac" in ran[-1][-1] and "--rollback" in ran[-1][-1]


@pytest.mark.skipif(sys.platform != "win32", reason="real PowerShell + Windows CRT argument parsing")
def test_helper_installer_home_with_spaces_reaches_python_whole(tmp_path, env, monkeypatch):
    """fable-2 #7: uninstall / rollback on a home path with spaces. Runs the real built PowerShell line (minus the
    UAC verb) against a stand-in install_win that records sys.argv."""
    real_run = subprocess.run  # cli.subprocess IS subprocess: the patch below is global
    home = tmp_path / "my home dir"
    init(home)
    cfg = load_config(home / "config.json")
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **k: ran.append(argv) or type("P", (), {"returncode": 0})())
    monkeypatch.setattr(cli, "WIN", True)
    monkeypatch.setattr(cli, "MAC", False)
    assert cli.run_helper_installer(cfg, ["--rollback"]) == 0
    from relay.helper_api import paths
    code = paths("win32")["code"]
    fake = tmp_path / "fake code"
    (fake / "relay" / "helper").mkdir(parents=True)
    for d in ("relay", "relay/helper"):
        (fake / d / "__init__.py").write_text("")
    out = tmp_path / "argv.json"
    (fake / "relay" / "helper" / "install_win.py").write_text(
        f"import json, sys\nopen({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))\n")
    ps = ran[-1][-1].replace("-Verb RunAs ", "").replace(f"'{code / 'python' / 'python.exe'}'", f"'{sys.executable}'") \
        .replace(f"'{code}'", f"'{fake}'")
    assert real_run(["powershell", "-NoProfile", "-Command", ps], timeout=60).returncode == 0
    got = json.loads(out.read_text())
    assert got[got.index("--home") + 1] == str(home) and got[got.index("--log") + 1] == str(home / "helper-install.log")
    assert got[-1] == "--rollback", got


def test_uninstall_purge_clears_the_inprocess_helper_card_from_the_keyring(tmp_path, env, monkeypatch):
    """hb-win-test B7: in-process mode the card is in the OS keyring under the helper's own service (B2); purge
    must delete it there too, not only relay/card.py's old entries. (conftest fakes keyring.)"""
    import keyring
    from relay import autostart
    from relay.helper.core import Core
    from relay.helper_api import inprocess_data
    home, fake_home = tmp_path / "h", tmp_path / "user"
    fake_home.mkdir()
    assert init(home) == 0
    monkeypatch.setattr(autostart, "remove", lambda cfg=None: True)
    monkeypatch.setattr(cli, "remove_from_user_path", lambda d: True)
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda c: fake_home))
    env.setenv("BV_HOME", str(home))
    c = Core(inprocess_data(home), {"mode": "inprocess"})
    c.dispatch("card_add", {"number": "4242424242424242", "exp": "12/30", "name": "M"}, "owner")
    key = (Core.VAULT_SERVICE, c._vault_key("4242"))
    assert keyring.get_password(*key)
    assert cli.main(["uninstall", "--purge"]) == 0 and not home.exists()
    assert keyring.get_password(*key) is None, "the helper's card is still in the OS keyring"


def test_doctor_flags_codex_not_signed_in(tmp_path, env, capsys):
    """ChatGPT's Codex: doctor checks `codex login status` (exit 0 = signed in) and names `codex login`."""
    home = tmp_path / "h"
    init(home, "--agent", "codex")
    env.setattr(cli.shutil, "which", lambda exe: "/fake/codex" if exe == "codex" else None)
    seen = []
    _, out = doctor(home, env, capsys, agent_run=lambda argv, interactive=False, quiet=False:
                    seen.append((argv, quiet)) or (1 if argv[1:] == ["login", "status"] else 0))
    assert (["/fake/codex", "login", "status"], True) in seen
    assert any(l.startswith("FIX") and "codex login" in l and "ChatGPT (Codex)" in l for l in out.splitlines()), out
    _, out = doctor(home, env, capsys)
    assert any(l.startswith("OK") and "ChatGPT (Codex) signed in" in l for l in out.splitlines()), out
    assert "trust" not in out.lower() or "Claude Code" not in out  # the folder-trust check is Claude Code's only
