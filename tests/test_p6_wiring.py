"""P6 integration (I4): the relay's wiring + the real Approvals shell + the real helper Core, in-process by default,
or the helper over a real pipe/socket as another process with HANDBY_TEST_HELPER=pipe (conftest `helper`).

The rule under test (plan §0): nothing the relay (= the agent's user) sends gets past a gate without the phone's
signature or bearer secret.
"""
import asyncio
import base64
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from relay import approvals as approvals_mod
from relay import main
from relay.config import Config


class Phone:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        raw = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint)
        self.pub, self.key_id = base64.b64encode(raw).decode(), "se-1"

    def sign(self, payload, decision="approve"):
        return base64.b64encode(self.key.sign(f"{payload}\n{decision}".encode(), ec.ECDSA(hashes.SHA256()))).decode()


def pair(helper, phone):
    """The phone redeems a code over the helper's HTTPS (role web), with its key, as build >= 18 does."""
    code = helper.call("pair_code", {})["code"]  # no phone paired yet: the owner may
    return helper.web("phone_pair", {"code": code, "device_name": "iPhone", "key_id": phone.key_id, "pub": phone.pub})


def wiring(tmp_path, helper, answer=None):
    """A Wiring with the real Approvals in helper mode. `answer(card)` plays the phone: returns the message it sends."""
    w = main.Wiring.__new__(main.Wiring)
    w.cfg, w.helper, w.helper_mode = Config(home=tmp_path), helper, "inprocess"
    w.paused, w.phone_identity, w.devices = False, None, []
    spoken, cards = [], []

    async def speak(text, reply=False):
        spoken.append(text)
        return 1

    async def send(msg):
        cards.append(msg)
        if answer and msg.get("type") == "approval_request":
            outs = answer(msg)
            outs = outs if isinstance(outs, list) else [outs] if outs else []

            async def reply():
                for out in outs:  # in order: e.g. a forged yes (refused, the card keeps waiting), then a no
                    await w.approvals.on_phone_message(w.devices[0]["device_id"], json.dumps(out).encode())
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(reply()))
        return True

    class Adapter:
        name, stopped = "fake", 0

        async def stop(self):
            Adapter.stopped += 1

        async def deliver(self, text):
            return True
    w.adapter = Adapter()
    w.relay = type("R", (), {"speak": staticmethod(speak), "phone_connected": True})()
    w.source = type("S", (), {"clear_queue": lambda self: None})()
    w.approvals = approvals_mod.Approvals(tmp_path, lambda t: speak(t, True), send, pc_name="pc", helper=helper)
    w.spoken, w.cards = spoken, cards
    w.restore_stop()
    return w


def signed_yes(phone):
    return lambda card: {"type": "approval_response", "id": card["id"], "decision": "approve",
                         "key_id": phone.key_id, "sig": phone.sign(card["payload"])}


def forged_yes(card):  # the agent's own key: the helper refuses it; then the real phone says no (ends the wait)
    return [{"type": "approval_response", "id": card["id"], "decision": "approve", "key_id": "se-1",
             "sig": Phone().sign(card["payload"])},
            {"type": "approval_response", "id": card["id"], "decision": "deny"}]


async def panel(w, path, body=None):
    app = main.speak_app(w.cfg, w.helper, w.relay, w)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.post(path, json=body or {}, headers={"Host": f"127.0.0.1:{w.cfg.speak_port}"})
        return r.status, await r.json()
    finally:
        await c.close()


def test_resume_from_the_panel_needs_the_phones_signature(tmp_path, helper):
    phone = Phone()
    pair(helper, phone)
    for answer, ok in ((forged_yes, False), (signed_yes(phone), True)):
        w = wiring(tmp_path, helper, answer)
        w.devices = helper.call("status")["devices"]

        async def run():
            await w.stop()
            assert helper.call("status")["stopped"] and w.paused
            status, body = await asyncio.wait_for(panel(w, "/setup/stop", {"resume": True}), 30)
            return status, body
        status, body = asyncio.run(run())
        assert (status == 200) is ok, body
        assert helper.call("status")["stopped"] is (not ok)


def test_keyless_stop_has_no_owner_resume(tmp_path, helper):
    helper.call("stop", {"why": "test"})
    w = wiring(tmp_path, helper)
    assert w.paused  # restore_stop read the helper
    status, body = asyncio.run(panel(w, "/setup/stop", {"resume": True}))
    assert status == 403 and "admin resume" in body["error"]
    st = asyncio.run(panel_get(w))
    assert st["stopped"] and "admin resume" in st["resume_hint"]


async def _get(w, path):
    app = main.speak_app(w.cfg, w.helper, w.relay, w)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.get(path, headers={"Host": f"127.0.0.1:{w.cfg.speak_port}"})
        return await r.json()
    finally:
        await c.close()


def panel_get(w):
    return _get(w, "/setup/status")


def test_phone_stop_over_https_reaches_the_relay_and_resume_too(tmp_path, helper):
    phone = Phone()
    secret = pair(helper, phone)["secret"]
    w = wiring(tmp_path, helper)

    async def run():
        task = asyncio.create_task(w.watch_events(backoff=0.01, poll_s=0.2))
        await asyncio.sleep(0.2)
        await asyncio.to_thread(helper.web, "phone_stop", {"secret": secret})
        for _ in range(300):
            if w.paused:
                break
            await asyncio.sleep(0.02)
        assert w.paused
        await asyncio.to_thread(helper.web, "phone_resume", {"secret": secret})
        for _ in range(300):
            if not w.paused:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        assert not w.paused and not w.approvals.halted
    asyncio.run(run())


def test_new_pairing_while_paired_needs_face_id(tmp_path, helper):
    phone = Phone()
    pair(helper, phone)
    w = wiring(tmp_path, helper, forged_yes)
    w.devices = helper.call("status")["devices"]
    status, body = asyncio.run(asyncio.wait_for(panel(w, "/setup/pair"), 30))
    assert status == 403 and "Face ID" in body["error"]
    w2 = wiring(tmp_path, helper, signed_yes(phone))
    w2.devices = helper.call("status")["devices"]
    status, body = asyncio.run(asyncio.wait_for(panel(w2, "/setup/pair"), 30))
    assert status == 200 and "<svg" in body["svg"]


def test_relay_never_holds_a_livekit_secret_or_a_phone_token(tmp_path, helper):
    rt = helper.call("room_token")
    claims = json.loads(base64.urlsafe_b64decode(rt["token"].split(".")[1] + "=="))
    assert claims["sub"] == "relay"
    with pytest.raises(Exception):
        helper.call("phone_token", {"secret": "x"})  # role web only
    assert not list(tmp_path.glob(".env.livekit"))


def test_restart_is_refused_while_stopped(tmp_path, helper):
    """review S7 (old F3): no way round Stop by restarting the relay."""
    w = wiring(tmp_path, helper)
    asyncio.run(w.stop())
    status, body = asyncio.run(panel(w, "/setup/restart"))
    assert status == 403 and "resume first" in body["error"]


def test_removing_a_phone_needs_its_yes_and_is_announced(tmp_path, helper):
    """review S7 (old M1-announce) + M1/M2: the phone's signed yes removes it, and the relay says so out loud;
    a no keeps it; a keyless phone is refused with the admin hint."""
    phone = Phone()
    dev = pair(helper, phone)["device_id"]
    w = wiring(tmp_path, helper, forged_yes)
    w.devices = helper.call("status")["devices"]

    async def remove(w):
        status, body = await panel(w, "/setup/revoke", {"device_id": dev})
        await asyncio.sleep(0)
        for t in list(getattr(w, "_removals", [])):
            await t
        return status, body
    status, body = asyncio.run(asyncio.wait_for(remove(w), 30))
    assert status == 202 and "admin revoke" in body["message"]
    w2 = wiring(tmp_path, helper, signed_yes(phone))
    w2.devices = helper.call("status")["devices"]

    async def remove_and_wait():
        app = main.speak_app(w2.cfg, w2.helper, w2.relay, w2)
        c = TestClient(TestServer(app))
        await c.start_server()
        try:
            r = await c.post("/setup/revoke", json={"device_id": dev}, headers={"Host": f"127.0.0.1:{w2.cfg.speak_port}"})
            assert r.status == 202
            for t in list(app.get("removals", [])):
                await asyncio.wait_for(t, 30)
        finally:
            await c.close()
    w2.cut_off = lambda identity: asyncio.sleep(0)
    asyncio.run(remove_and_wait())
    assert helper.call("status")["devices"] == []
    assert any("being removed" in t for t in w2.spoken)


def test_setup_status_never_blocks_the_event_loop_on_the_helper(tmp_path, helper):
    """al-fable-2 #4: the panel polls every 3 s; a slow helper call must not freeze audio, transcripts and Stop."""
    import time
    from relay import buy as buy_mod, card as card_mod, desktop as desktop_mod

    class Slow:
        def __getattr__(self, name):
            return getattr(helper, name)

        def call(self, method, args=None):
            time.sleep(0.3)
            return helper.call(method, args or {})
    w = wiring(tmp_path, Slow())
    w.desktop = desktop_mod.Desktop(tmp_path, w.approvals)
    w.buying = buy_mod.Buying(tmp_path, w.approvals, None)
    w.cards = card_mod.Cards(tmp_path, w.approvals, w.buying)

    async def run():
        gaps, stop = [], asyncio.Event()

        async def tick():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.02)
                now = time.monotonic()
                gaps.append(now - last)
                last = now
        t = asyncio.create_task(tick())
        st = await _get(w, "/setup/status")
        stop.set()
        await t
        return st, max(gaps)
    st, worst = asyncio.run(run())
    assert "desktop" in st and "buy_caps" in st and "cards" in st
    assert worst < 0.25, f"event loop blocked {worst:.2f}s"
