"""O-0146 the user's side of managed calls: setup page step (invite + mobile -> the code to type) and `handby call`
through the service, with the summary spoken on the user's OWN phone (their relay)."""
import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from relay import calls_client as cc
from relay import main
from relay.config import Config, NetworkConfig
from test_approvals import wiring


def fake_service(seen):
    app = web.Application()

    async def onboard(r):
        seen.append(("onboard", r.headers["Authorization"], await r.json()))
        return web.json_response({"code": "654321"})

    async def status(r):
        seen.append(("status", r.headers["Authorization"], None))
        return web.json_response({"mobile": "+14165550123", "verified": True, "tab": "0.028", "tab_limit": "10.00",
                                  "daily_calls": 10, "daily_minutes": 30})

    async def call(r):
        b = await r.json()
        seen.append(("call", r.headers["Authorization"], b))
        if "prank" in b["goal"]:
            return web.json_response({"reason": "not allowed: prank calls"}, status=403)
        return web.json_response({"summary": "Booked: table for 2 at 8.", "cost": "0.028"})
    app.router.add_post("/managed/onboard", onboard)
    app.router.add_get("/managed/status", status)
    app.router.add_post("/managed/call", call)
    return app


def test_invite_round_trip():
    code = cc.make_invite("https://calls.example", "sam", "tok")
    assert cc.parse_invite(code) == {"url": "https://calls.example", "user": "sam", "token": "tok"}
    for bad in ("hbcall1.e30", cc.make_invite("http://plain.example", "sam", "t"), cc.make_invite("https://calls.example", "Bad Id", "t")):
        with pytest.raises(ValueError):
            cc.parse_invite(bad)


def test_call_reports_back_on_the_users_own_phone(tmp_path):
    async def run():
        seen, spoken = [], []
        svc = TestServer(fake_service(seen))
        await svc.start_server()
        relay = web.Application()

        async def speak(r):
            spoken.append(await r.json())
            return web.json_response({}, status=202)
        relay.router.add_post("/speak", speak)
        rs = TestServer(relay)
        await rs.start_server()
        invite = cc.make_invite(str(svc.make_url("")).replace("http://", "https://"), "sam", "tok")
        try:
            async with aiohttp.ClientSession() as http:
                c = cc.Client(http, invite)
                c.base = str(svc.make_url("")).rstrip("/")  # the test server is plain http
                orig = cc.Client
                cc.Client = lambda h, i: c
                try:
                    rc, text = await cc.call_and_report(http, invite, "+14165550199", "book a table for 2", rs.port)
                    assert rc == 0 and text == "Booked: table for 2 at 8."
                    rc, text = await cc.call_and_report(http, invite, "+14165550199", "prank call", rs.port)
                    assert rc == 1 and "prank" in text
                finally:
                    cc.Client = orig
            assert [s["text"] for s in spoken] == ["Booked: table for 2 at 8.",
                                                   "I couldn't make that call: not allowed: prank calls."]
            assert seen[0][1] == "Bearer sam.tok"
        finally:
            await svc.close()
            await rs.close()
    asyncio.run(run())


def test_setup_page_step_saves_the_invite_and_shows_the_code(tmp_path, monkeypatch):
    async def run():
        seen = []
        svc = TestServer(fake_service(seen))
        await svc.start_server()
        orig_init = cc.Client.__init__

        def init(self, http, invite):
            orig_init(self, http, invite)
            self.base = str(svc.make_url("")).rstrip("/")
        monkeypatch.setattr(cc.Client, "__init__", init)
        w = wiring(tmp_path)
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.store, "", w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        invite = cc.make_invite("https://calls.example", "sam", "tok")
        try:
            body = {"invite": invite, "mobile": "+14165550123"}
            assert (await c.post("/setup/calls", json=body, headers={"Origin": "https://evil.example"})).status == 403
            assert (await c.post("/setup/calls", json={**body, "invite": "nope"})).status == 400
            assert (await c.post("/setup/calls", json={**body, "mobile": "555"})).status == 400
            r = await c.post("/setup/calls", json=body)
            assert r.status == 200 and (await r.json())["code"] == "654321"
            assert f"{cc.ENV_KEY}={invite}" in (tmp_path / ".env").read_text(encoding="utf-8")
            assert "tok" not in await r.text()
            st = await (await c.post("/setup/calls/status", json={})).json()
            assert st["verified"] is True and st["mobile"] == "+14165550123" and "tok" not in json.dumps(st)
            assert seen[0][2] == {"mobile": "+14165550123"}
        finally:
            await c.close()
            await svc.close()
    asyncio.run(run())


def test_s8_a_call_is_asked_first_with_the_number_and_goal(tmp_path, monkeypatch, capsys):
    """O-0138 S8: an injected agent must not phone anyone silently: phone_call (tier 1) shows number + goal."""
    import argparse
    from relay import approvals
    asked, called = [], []

    def fake_ask(port, action, params, summary, timeout_s=None):
        asked.append((action, params, summary))
        return {"decision": "denied" if "prank" in params["goal"] else "approved"}
    monkeypatch.setattr(approvals, "ask", fake_ask)

    async def fake_call(http, invite, number, goal, port, headers=None):
        called.append(number)
        return 0, "done"
    monkeypatch.setattr(cc, "call_and_report", fake_call)
    monkeypatch.setattr(cc, "read_invite", lambda cfg: cc.make_invite("https://calls.example", "sam", "t"))
    cfg = Config(home=tmp_path)
    assert cc.cmd_call(argparse.Namespace(number="+14165550199", goal=["prank", "call"]), cfg) == 1
    assert called == [] and "not approved" in capsys.readouterr().err
    assert cc.cmd_call(argparse.Namespace(number="+14165550199", goal=["book", "a", "table"]), cfg) == 0
    assert called == ["+14165550199"]
    assert asked[-1][0] == "phone_call" and asked[-1][1] == {"number": "+14165550199", "goal": "book a table"}
    from relay.approvals import DEFAULT_ACTIONS
    assert DEFAULT_ACTIONS["phone_call"] == 1
