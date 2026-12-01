"""O-0076: Claude Code folder trust (bug b) and the local setup page."""
import asyncio
import json
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

from relay import main, setup
from relay.config import Config, NetworkConfig
from helper_stub import HelperStub
from relay.pairing import pair_link


def test_project_key_is_claude_codes_format(tmp_path):
    k = setup.project_key(tmp_path)
    assert "\\" not in k and Path(k).resolve() == tmp_path.resolve()
    if k[1:2] == ":":
        assert k[0].isupper()  # C:/Users/x, as Claude Code writes it on Windows


def test_trust_folder_keeps_other_keys_and_is_idempotent(tmp_path):
    cj, agent = tmp_path / ".claude.json", tmp_path / "agent"
    other = {"numStartups": 3, "projects": {"/x": {"allowedTools": [], "hasTrustDialogAccepted": False}}}
    cj.write_text(json.dumps(other), encoding="utf-8")
    assert not setup.is_trusted(agent, cj)
    assert setup.trust_folder(agent, cj) is True
    d = json.loads(cj.read_text(encoding="utf-8"))
    assert d["numStartups"] == 3 and d["projects"]["/x"] == other["projects"]["/x"]
    assert d["projects"][setup.project_key(agent)] == {"hasTrustDialogAccepted": True}
    assert setup.is_trusted(agent, cj)
    assert setup.trust_folder(agent, cj) is False  # no second write


def test_trust_folder_creates_missing_file_and_refuses_garbage(tmp_path):
    cj = tmp_path / "new" / ".claude.json"
    cj.parent.mkdir()
    assert setup.trust_folder(tmp_path, cj) and setup.is_trusted(tmp_path, cj)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        setup.trust_folder(tmp_path, bad)
    assert bad.read_text(encoding="utf-8") == "{not json"  # never overwritten


def test_claude_json_follows_claude_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert setup.claude_json() == tmp_path / ".claude.json"


@pytest.mark.parametrize("host,origin,ok", [
    ("127.0.0.1:8787", None, True),
    ("localhost:8787", "http://localhost:8787", True),
    ("127.0.0.1:8787", "http://127.0.0.1:8787", True),
    ("evil.example:8787", None, False),           # DNS rebinding: a site's name pointed at 127.0.0.1
    ("127.0.0.1:8787", "https://evil.example", False),  # another site's page posting here
    ("127.0.0.1:9999", None, False),
])
def test_local_request_ok(host, origin, ok):
    assert setup.local_request_ok(host, origin, 8787) is ok


def test_pair_link_matches_the_cli_format():
    link = pair_link("tailscale", "https://192.0.2.10:8788", "CODE", "ab" * 32, "mac")
    u = urlsplit(link)
    assert u.scheme == "handby" and u.netloc == "pair"
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    assert q == {"v": "1", "m": "tailscale", "u": "https://192.0.2.10:8788", "c": "CODE", "n": "mac", "fp": "ab" * 32}
    assert "fp=" not in pair_link("lan", "http://192.0.2.11:1", "C", "", "pc")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_setup_routes(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path, speak_port=_port(),
                 network=NetworkConfig(mode="lan", host="192.0.2.10"))
    h = HelperStub()
    monkeypatch.setattr(setup, "status", lambda c, devs, last, conn, mode: {"phone": [bool(devs), ""], "conn": conn})
    monkeypatch.setattr(main, "_agent_exe", lambda preset: None)  # never run the real `claude auth status`
    monkeypatch.setattr(main.permissions, "status", lambda mode: {})  # O-0220 rows: tests/test_permissions.py

    async def run():
        relay = type("R", (), {"phone_connected": False})()
        wiring = type("W", (), {"relay": relay})()
        c = TestClient(TestServer(main.speak_app(cfg, h, relay, wiring), port=cfg.speak_port))
        await c.start_server()
        try:
            r = await c.get("/setup")
            assert r.status == 200 and "Pair a phone" in await r.text()
            assert r.headers["Cache-Control"] == "no-store"
            assert (await (await c.get("/setup/status")).json()) == {"phone": [False, ""], "conn": False, "paused": False, "stopped": False,
                                                                    "phone_key": False, "code_at": 0}
            r = await c.post("/setup/pair")
            svg = (await r.json())["svg"]
            assert r.status == 200 and svg.lstrip().startswith("<") and "<svg" in svg
            assert h.pending_code  # a fresh one-time code is waiting (in the helper)
            # another site, or a rebound DNS name, gets nothing
            assert (await c.post("/setup/pair", headers={"Origin": "https://evil.example"})).status == 403
            assert (await c.get("/setup/status", headers={"Host": f"evil.example:{cfg.speak_port}"})).status == 403
        finally:
            await c.close()
    asyncio.run(run())


def test_status_reports_trust_and_phone(tmp_path, monkeypatch):
    agent = tmp_path / "agent"
    cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
    cfg = type(cfg)(**{**cfg.__dict__, "agent": type(cfg.agent)(cwd=agent)})
    cli = setup._cli()
    monkeypatch.setattr(cli, "agent_version", lambda exe: "2.1.0 (Claude Code)")
    monkeypatch.setattr(cli.shutil, "which", lambda n: "/bin/claude")
    setup._AGENT_CACHE.clear()
    st = setup.status(cfg, [], 0, False)
    assert st["agent"][0] and st["trust"][0] is False and st["phone"][0] is False and st["last_heard"] == ""
    setup.trust_folder(agent)  # CLAUDE_CONFIG_DIR -> tmp (conftest)
    devs = [{"device_id": "d1", "name": "iPhone", "added": 1e9, "has_key": True}]  # the helper's status shape
    st = setup.status(cfg, devs, 1e9, True)
    assert st["trust"][0] and st["phone"][0] and "iPhone" in st["phone"][1] and st["connected"] and st["last_heard"]
    assert st["helper"][0] is False and "not isolated" in st["helper"][1]  # P6: in-process mode is labelled
    assert setup.status(cfg, devs, 0, False, "service")["helper"][0]
    setup._AGENT_CACHE.clear()


def test_init_trusts_the_claude_agent_folder_and_doctor_checks_it(tmp_path, monkeypatch, capsys):
    cli = setup._cli()
    home = tmp_path / "h"
    monkeypatch.delenv("BV_CONFIG", raising=False)
    args = ["init", "--non-interactive", "--home", str(home), "--network", "lan", "--host", "127.0.0.1",
            "--ports", f"{_port()},{_port()},{_port()}"]
    assert cli.main([*args, "--agent", "codex"]) == 0
    assert not setup.is_trusted(home / "agent")  # only Claude Code needs it
    assert cli.main([*args, "--agent", "claude"]) == 0
    assert setup.is_trusted(home / "agent")
    monkeypatch.setenv("BV_HOME", str(home))
    monkeypatch.setattr(cli, "agent_version", lambda exe: "fake 1.0")
    monkeypatch.setattr(cli, "agent_run", lambda argv, interactive=False, quiet=False: 0)  # never the real `claude auth status`
    capsys.readouterr()
    cli.main(["doctor"])
    assert any(l.startswith("OK") and "Claude Code trusts" in l for l in capsys.readouterr().out.splitlines())
    setup.claude_json().write_text("{}", encoding="utf-8")
    cli.main(["doctor"])
    assert any(l.startswith("FIX") and "does not trust" in l for l in capsys.readouterr().out.splitlines())


def test_pair_opens_the_setup_page(tmp_path, monkeypatch, capsys):
    import webbrowser
    cli = setup._cli()
    home = tmp_path / "h"
    monkeypatch.delenv("BV_CONFIG", raising=False)
    cli.main(["init", "--non-interactive", "--home", str(home), "--agent", "codex", "--network", "lan",
              "--host", "127.0.0.1", "--ports", f"{_port()},{_port()},{_port()}"])
    monkeypatch.setenv("BV_HOME", str(home))
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)
    monkeypatch.setattr(cli, "own_relay", lambda c: True)
    assert cli.main(["pair"]) == 0
    from relay.config import local_token  # O-0138 final A2: the browser gets the install's token in the fragment
    assert opened == [f"http://127.0.0.1:{cli._cfg().speak_port}/setup#t={local_token(cli._cfg().home)}"]
    monkeypatch.setattr(cli, "own_relay", lambda c: False)  # relay down: no page, terminal path says so
    assert cli.main(["pair"]) == 2 and len(opened) == 1


def test_panel_routes(tmp_path, monkeypatch):
    """Phones › Remove, Agent › Use this: loopback page only. O-0092: no Recommended setup in the core."""
    cfg = Config(home=tmp_path, speak_port=_port(), network=NetworkConfig(mode="lan", host="192.0.2.10"))
    cfg = type(cfg)(**{**cfg.__dict__, "agent": type(cfg.agent)(cwd=tmp_path / "agent")})
    h = HelperStub()
    device_id, _ = h.pair_phone("iPhone", key=False)
    delivered, cut, ran, exits = [], [], [], []

    async def run():
        async def deliver(text):
            delivered.append(text)
            return True

        async def cut_off(identity):
            cut.append(identity)
        relay = type("R", (), {"phone_connected": False})()
        wiring = type("W", (), {"relay": relay, "_deliver": staticmethod(deliver), "cut_off": staticmethod(cut_off)})()
        monkeypatch.setattr(main.subprocess, "run", lambda argv, **k: ran.append(argv) or
                            type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})())
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "call_later", lambda d, f, *a: exits.append((f, a)))
        c = TestClient(TestServer(main.speak_app(cfg, h, relay, wiring), port=cfg.speak_port))
        await c.start_server()
        try:
            assert (await c.post("/setup/revoke", json={"device_id": "nope"})).status == 404
            r = await c.post("/setup/revoke", json={"device_id": device_id})  # review M1: keyless = admin only
            assert r.status == 403 and "admin revoke" in (await r.json())["error"]
            h.role = "admin"
            assert (await c.post("/setup/revoke", json={"device_id": device_id})).status == 200
            assert h.devices == {} and cut == [f"phone-{device_id}"]

            assert (await c.post("/setup/agent", json={"preset": "rm -rf"})).status == 400
            assert (await c.post("/setup/agent", json={"preset": "custom"})).status == 400
            assert (await c.post("/setup/agent", json={"preset": "codex"})).status == 200
            ran[:] = [a for a in ran if "init" in a]  # write_private runs icacls too
            assert ran[0][2:] == ["init", "--non-interactive", "--home", str(tmp_path), "--agent", "codex"]
            assert exits == [(main.os._exit, (0,))]  # `up` restarts the relay with the new agent


            assert (await c.post("/setup/recommended")).status in (404, 405) and (await c.post("/setup/discuss")).status in (404, 405)
            for route in ("/setup/revoke", "/setup/agent"):
                r = await c.post(route, json={}, headers={"Origin": "https://evil.example"})
                assert r.status == 403, route
        finally:
            await c.close()
    asyncio.run(run())


def test_desktop_shortcut_points_at_the_panel(tmp_path):
    import plistlib
    cfg = Config(home=tmp_path, speak_port=21787)
    f = setup.desktop_shortcut(cfg, tmp_path / "Desktop")
    from relay.config import local_token  # O-0138 final A2: the icon carries the install's token
    url = f"http://127.0.0.1:21787/setup#t={local_token(tmp_path)}"
    if f.suffix == ".url":
        assert f.read_text(encoding="ascii").splitlines() == ["[InternetShortcut]", f"URL={url}"]
    else:
        assert plistlib.loads(f.read_bytes()) == {"URL": url}


def test_panel_page_escapes_and_has_every_section():
    html = setup.page()
    for sec in ('id="status"', 'id="phones"', 'id="agent"', 'id="permissions"'):
        assert sec in html
    assert "{{" not in html and "testflight.apple.com" in html
    assert "esc(v.name)" in html  # the phone sets its own name: never raw into innerHTML
    assert "${k.demos}" not in html and "${p.expires_in}" not in html  # N14: every value escaped
    assert "esc(d.helper[1])" in html and "d.resume_hint" in html  # P6 helper line, keyless-Stop hint


def test_key_and_restart_routes(tmp_path, monkeypatch):
    """O-0092: the person pastes the Deepgram key on the page (never via an agent); restart = exit for `up`."""
    cfg = Config(home=tmp_path, speak_port=_port(), network=NetworkConfig(mode="lan", host="192.0.2.10"))
    h = HelperStub()
    exits = []

    async def run():
        relay = type("R", (), {"phone_connected": False})()
        wiring = type("W", (), {"relay": relay})()
        monkeypatch.setattr(asyncio.get_running_loop(), "call_later", lambda d, f, *a: exits.append((f, a)))
        c = TestClient(TestServer(main.speak_app(cfg, h, relay, wiring), port=cfg.speak_port))
        await c.start_server()
        try:
            for bad in ({}, {"deepgram": ""}, {"deepgram": "short"}, {"deepgram": "two words here"}, {"deepgram": 5}):
                assert (await c.post("/setup/key", json=bad)).status == 400, bad
            assert not (tmp_path / ".env").exists() and exits == []
            r = await c.post("/setup/key", json={"deepgram": "  dg-FAKE-0123456789  "})
            assert r.status == 200 and "dg-FAKE" not in await r.text()
            assert "DEEPGRAM_API_KEY=dg-FAKE-0123456789" in (tmp_path / ".env").read_text(encoding="utf-8")
            assert exits == [(main.os._exit, (0,))]
            assert (await c.post("/setup/restart")).status == 200 and len(exits) == 2
            for route in ("/setup/key", "/setup/restart"):
                r = await c.post(route, json={"deepgram": "dg-FAKE-0123456789"}, headers={"Origin": "https://evil.example"})
                assert r.status == 403, route
        finally:
            await c.close()
    asyncio.run(run())


def test_setup_page_has_the_phone_qr_codes():
    """O-0117: the page shows a QR for each phone app (Tailscale, then Handby Voice) before the pairing code,
    and a direct link to make a free Deepgram key. Scanning beats typing a store search."""
    html = setup.page()
    assert setup.TAILSCALE_IOS in html and setup.APP_LINK in html and setup.DEEPGRAM_SIGNUP in html
    assert html.count("<svg") >= 2
    assert html.index(setup.TAILSCALE_IOS) < html.index('id="qr"')
