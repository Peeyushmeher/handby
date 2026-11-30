"""O-0139 Mac computer control: off by default, PC-only switch, Face ID session, kill switch, audit, safe argv."""
import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from relay import approvals as ap
from relay import desktop as dk
from relay import main
from relay.config import Config, NetworkConfig
from test_approvals import make, phone_key, sign, until, wiring


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return "1440\n" if argv[:2] == ["osascript", "-l"] and "frame" in argv[-1] else ""


def desk(tmp_path, approvals=None):
    a = approvals or make(tmp_path)[0]
    r = Runner()
    return dk.Desktop(tmp_path, a, runner=r, platform="darwin"), a, r


def test_floors_payments_and_turning_control_on_need_face_id(tmp_path):
    p = tmp_path / "approvals.json"
    ap.save_policy(p, {"payment": 0, "payment_under_cap": 1, "desktop_control_on": 0, "credential_fill": 1,
                       "bulk_delete": 0, "money_transfer": 1})
    pol = ap.load_policy(p)
    for k in ("payment", "payment_under_cap", "desktop_control_on", "credential_fill", "bulk_delete", "money_transfer"):
        assert ap.tier_of(pol, k) == 2, k
    assert "desktop_session" not in ap.DEFAULT_ACTIONS  # O-0139 correction: no per-session Face ID


def test_argv_is_built_safely():
    assert dk.argv("open", ["Safari"]) == [["open", "-a", "Safari"]]
    (c,) = dk.argv("click", ["10", "20", "--double"])
    assert c[:4] == ["osascript", "-l", "JavaScript", "-e"] and c[-4:] == ["10", "20", "2", "0"]
    (t,) = dk.argv("type", ['"; do shell script "rm -rf ~"'])
    assert t[-1] == '"; do shell script "rm -rf ~"'  # text is an argument, never part of the script
    assert all("rm -rf" not in part for part in t[:-1])
    (k,) = dk.argv("key", ["cmd+shift+4"])
    assert k[-3:] == ["4", "", "command,shift"]
    (k,) = dk.argv("key", ["return"])
    assert k[-3:] == ["", "36", ""]
    for bad in (("click", ["x", "1"]), ("click", ["1"]), ("key", ["hyper+q"]), ("key", ["cmd+"]),
                ("scroll", ["9999"]), ("nope", []), ("open", ["-a"]), ("type", ["x" * 5001])):
        with pytest.raises(ValueError):
            dk.argv(*bad)


async def phone(a):
    k, pub = phone_key()
    await a.on_phone_message("dev1", json.dumps({"type": "approval_key", "key_id": "k1", "pub": pub}).encode())
    return k


ANSWERED = set()


async def answer(a, sent, k, approve=True):
    """Answer the next card not answered yet (a stale one would be ignored and the request would wait 120 s)."""
    new = lambda: [m for m in sent if m["type"] == "approval_request" and m["id"] not in ANSWERED]  # noqa: E731
    await until(new)
    card = new()[0]
    ANSWERED.add(card["id"])
    msg = {"type": "approval_response", "id": card["id"], "decision": "approve" if approve else "deny"}
    if approve:
        msg.update(key_id="k1", sig=sign(k, card["payload"]))
    await a.on_phone_message("dev1", json.dumps(msg).encode())
    return json.loads(card["payload"])


def test_turning_on_needs_face_id_once_then_control_is_free(tmp_path):
    async def run():
        a, _, sent = make(tmp_path)
        d, _, r = desk(tmp_path, a)
        assert not d.enabled and (await d.do("screenshot", []))["ok"] is False and r.calls == []  # off by default
        k = await phone(a)
        job = asyncio.create_task(d.turn_on())
        payload = await answer(a, sent, k, approve=False)
        assert payload["action"] == "desktop_control_on"
        assert (await job)["enabled"] is False and not d.enabled  # refused: stays off
        job = asyncio.create_task(d.turn_on())
        await answer(a, sent, k)
        assert (await job)["enabled"] and d.enabled
        assert dk.Desktop(tmp_path, a, runner=r, platform="darwin").enabled  # persisted
        cards = len(sent)
        for act, args in (("click", ["5", "6"]), ("type", ["hello"]), ("open", ["Safari"]), ("key", ["cmd+t"])):
            assert (await d.do(act, args))["ok"], act
        assert len(sent) == cards  # no more Face ID for screen/mouse/keyboard/apps
        logged = [e for e in a.audit.tail(30) if e["event"] == "desktop"]
        assert len(logged) == 4 and logged[1]["args"] == ["<5 chars>"]  # audited; typed text never logged
        d.turn_off()  # off needs no Face ID
        assert not d.enabled and (await d.do("click", ["1", "1"]))["ok"] is False
    asyncio.run(run())


def test_stop_halts_control_and_resume_needs_no_new_face_id(tmp_path):
    async def run():
        a, _, sent = make(tmp_path)
        d, _, r = desk(tmp_path, a)
        d.approvals.state_store.set("desktop_enabled", "1")
        a.kill("stop")
        assert (await d.do("click", ["1", "1"]))["ok"] is False and r.calls == []
        a.resume()
        assert (await d.do("click", ["1", "1"]))["ok"] and sent == []
    asyncio.run(run())


def test_not_a_mac(tmp_path):
    async def run():
        d = dk.Desktop(tmp_path, make(tmp_path)[0], runner=Runner(), platform="win32")
        d.approvals.state_store.set("desktop_enabled", "1")
        assert "Mac" in (await d.do("screenshot", []))["reason"]
    asyncio.run(run())


def test_screenshot_is_scaled_to_click_points(tmp_path):
    async def run():
        d, a, r = desk(tmp_path)
        d.approvals.state_store.set("desktop_enabled", "1")
        out = await d.do("screenshot", [])
        assert out["ok"] and out["path"].endswith(".png") and out["width"] == 1440
        assert r.calls[0][:2] == ["screencapture", "-x"] and r.calls[-1][:2] == ["sips", "--resampleWidth"]
    asyncio.run(run())


def test_everyday_browser_and_app_use_is_not_gated(tmp_path):
    """Owner: no Face ID for normal browsing / apps; only payments, password fills and big risky actions."""
    pol = ap.load_policy(tmp_path / "approvals.json")
    for k in ("web_fetch", "web_search", "open_app", "read_files", "send_email", "send_message", "draft_email"):
        assert ap.tier_of(pol, k) == 0, k
    for k in ("payment", "credential_fill", "bulk_delete", "money_transfer"):
        assert ap.tier_of(pol, k) == 2, k


def test_http_route_is_guarded_and_panel_switch_asks_the_phone(tmp_path):
    async def run():
        w = wiring(tmp_path)
        _, sent = [], []

        async def send(m):
            sent.append(m)
            return True
        w.approvals.send = send
        w.desktop = dk.Desktop(tmp_path, w.approvals, runner=Runner(), platform="darwin")
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            assert (await c.post("/desktop/do", json={"action": "screenshot"},
                                 headers={"Origin": "https://evil.example"})).status == 403
            assert (await (await c.post("/desktop/do", json={"action": "screenshot"})).json())["ok"] is False
            assert (await c.post("/desktop/do", json={"action": "click", "args": ["a"]})).status == 400
            k = await phone(w.approvals)
            on = asyncio.create_task(c.post("/setup/desktop", json={"enabled": True}))
            await answer(w.approvals, sent, k)
            r = await on
            assert r.status == 200 and (await r.json())["enabled"] and w.desktop.enabled
            assert (await (await c.post("/desktop/do", json={"action": "click", "args": ["1", "2"]})).json())["ok"]
            r = await c.post("/setup/desktop", json={"enabled": False})
            assert r.status == 200 and not w.desktop.enabled
        finally:
            await c.close()
    asyncio.run(run())


# ---------- P6 helper mode: the on/off flag is the helper's ----------

def test_p6_desktop_on_needs_the_helpers_proof_off_needs_nothing(tmp_path):
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)
        d, _, r = desk(tmp_path, a)
        assert not d.enabled and not (await d.do("click", ["1", "2"]))["ok"]
        (tmp_path / "desktop.json").write_text('{"enabled": true}')  # the agent edits a file: nothing
        assert not d.enabled
        t = asyncio.create_task(d.turn_on())
        card = await phone_answers(a, sent, dev)
        assert json.loads(card["payload"])["action"] == "desktop_control_on"
        assert (await t)["enabled"] and h.desktop_enabled
        assert (await d.do("click", ["1", "2"]))["ok"]
        d.turn_off()
        assert not d.enabled and not h.desktop_enabled
        sent.clear()
        t = asyncio.create_task(d.turn_on())
        await phone_answers(a, sent, dev, decision="deny")
        out = await t
        assert out["decision"] == "denied" and not out["enabled"]
    asyncio.run(run())
