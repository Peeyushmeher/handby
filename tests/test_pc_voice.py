"""O-0153: talk on the PC, switch phone <-> PC (PLAN.md v2). Fakes only: no LiveKit, Kokoro, Whisper or ports."""
import asyncio
import json
import plistlib
from pathlib import Path

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from relay import handoff, main
from relay.config import Config, load_config
from relay.core import Relay
from test_main import wiring as base_wiring

ROOT = Path(__file__).resolve().parent.parent


# ---------- phrases (pure) ----------

@pytest.mark.parametrize("text", [
    "[voice] I'm home, connect me on my computer.", "[voice] connect me on my computer",
    "[voice] Switch to my computer please", "[voice] im home connect me on the PC", "[voice] Move me to my laptop."])
def test_phrase_to_pc(text):
    assert handoff.phrase(text) == handoff.PC


@pytest.mark.parametrize("text", [
    "[voice] I'm heading out.", "[voice] I'm heading out now", "[voice] switch to my phone",
    "[voice] Switch back to my iPhone.", "[voice] connect me on my phone"])
def test_phrase_to_phone(text):
    assert handoff.phrase(text) == handoff.PHONE


@pytest.mark.parametrize("text", [
    "[voice] I'm heading out to the store, remind me to buy milk", "[voice] I'm home",
    "[voice] can you connect me on my computer to the VPN", "[voice] switch to my computer's dark mode",
    "[text] switch to my phone", "[voice] [image: C:/x.png] switch to my phone", "switch to my phone", ""])
def test_near_misses_are_not_phrases(text):
    assert handoff.phrase(text) is None


# ---------- config ----------

def test_pc_voice_on_unless_set_false(tmp_path):
    assert load_config(tmp_path / "none.json").pc_voice is True  # no key = on (upgrades too); false stays off
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"pc_voice": "yes"}))
    with pytest.raises(ValueError):
        load_config(p)


# ---------- the Wiring side, with fakes ----------

class FakeWS:
    def __init__(self):
        self.json, self.bytes, self.closed = [], [], False

    async def send_json(self, m):
        self.json.append(m)

    async def send_bytes(self, b):
        self.bytes.append(b)

    async def close(self, code=1000, message=b""):
        self.closed = True

    def kinds(self):
        return [m.get("type") for m in self.json]


def wiring(tmp_path, on=True):
    w, got = base_wiring(tmp_path, Config(home=tmp_path, pc_voice=on))
    played, said = [], []

    async def play(text):
        played.append(text)
    w.relay = Relay(w._deliver, play)
    w.relay.muted = True
    w.source = type("S", (), {"clear_queue": lambda self: None})()
    w.stt_task = None
    w.approvals = None
    w._seg, w._local_pending, w.room = None, set(), None

    async def say_on(side, text):
        said.append((side, text))
    w._say_on = say_on
    w.said, w.played = said, played
    started = []
    w._start_pc_stt = lambda: started.append("pc")
    w._start_phone_stt = lambda: started.append("phone")
    w.started = started
    return w, got


async def settle():
    for _ in range(5):
        await asyncio.sleep(0.02)  # the audit call runs in a thread


def test_flag_off_phrase_reaches_agent_and_no_switch(tmp_path):
    w, got = wiring(tmp_path, on=False)

    async def run():
        assert await w._deliver("[voice] I'm heading out.") is True
        assert await w.switch(handoff.PC, "test") is False
        await settle()
    asyncio.run(run())
    assert got == ["[voice] I'm heading out."]
    assert w.active == handoff.PHONE and w.said == []


def test_phrase_switches_and_never_reaches_agent(tmp_path):
    w, got = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        assert await w._deliver("[voice] I'm home, connect me on my computer.") is True
        await settle()
    asyncio.run(run())
    assert got == []
    assert w.active == handoff.PC
    assert w.pc_muted is True  # edit 1: a phrase moves the speaker, never turns the PC mic on
    assert w.said == [(handoff.PHONE, "Moved to your computer.")]  # edit 2: on the side that loses
    hs = [a for a in w.helper.audit if a["event"] == "handoff"]
    assert len(hs) == 1 and hs[0]["to"] == "pc" and hs[0]["by"] == "voice"


def test_switch_to_pc_without_window_is_refused(tmp_path):
    w, got = wiring(tmp_path)

    async def run():
        await w._deliver("[voice] connect me on my computer")
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and got == []
    assert w.said and w.said[0][0] == handoff.PHONE


def test_audio_gating_each_way(tmp_path):
    w, _ = wiring(tmp_path)
    frame = b"\0\1" * 160

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        assert w.pc_audio(frame) is False  # phone live: PC frames dropped
        await w.pc_mic(True)  # the click at the computer: take over + unmute
        assert w.active == handoff.PC and not w.pc_muted and not w.relay.muted
        assert w.pc_audio(frame) is True
        w._pc_play_end = asyncio.get_running_loop().time() + 5  # the PC is speaking: echo guard
        assert w.pc_audio(frame) is False
        w._clear_audio()  # barge-in / Stop: the page's buffer is emptied too
        await settle()
        assert ws.json[-1] == {"type": "clear"}
        assert w.pc_audio(frame) is True
        await w.pc_mic(False)
        assert w.pc_audio(frame) is False and w.relay.muted
    asyncio.run(run())
    assert "pc" in w.started


def test_phone_stt_stopped_while_pc_live_and_restarted_after(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        w.stt_task = asyncio.create_task(asyncio.sleep(60))  # the phone's STT
        w._phone_track = object()
        await w.pc_attach(FakeWS())
        await w.switch(handoff.PC, "pc button")
        await settle()
        assert w.stt_task.cancelled()  # phone audio is not transcribed while the PC is live
        # a new phone track while the PC is live does not start STT either
        track = type("T", (), {"kind": main.rtc.TrackKind.KIND_AUDIO})()
        dev, _s = w.helper.pair_phone("iPhone")
        w.devices = w.helper.call("status")["devices"]
        w._watch_phone_track(track, None, type("P", (), {"identity": f"phone-{dev}"})())
        assert w._phone_track is track and w.started == ["pc"]
        await w.switch(handoff.PHONE, "pc button")
        assert w.started == ["pc", "phone"]
    asyncio.run(run())


def test_phone_unmute_takes_back(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        dev, _s = w.helper.pair_phone("iPhone")
        w.devices = w.helper.call("status")["devices"]
        ws = FakeWS()
        await w.pc_attach(ws)
        await w.pc_mic(True)
        p = type("P", (), {"identity": f"phone-{dev}"})()
        pub = type("Pub", (), {"kind": main.rtc.TrackKind.KIND_AUDIO})()
        w._on_muted(p, pub, True)  # phone mute while the PC is live: ignored
        await settle()
        assert w.active == handoff.PC and not w.relay.muted
        w._on_muted(p, pub, False)
        await settle()
        assert w.active == handoff.PHONE and not w.relay.muted and w.pc_muted
        assert (handoff.PC, "Moved to your phone.") in w.said
        assert ws.json[-1]["type"] == "state" and ws.json[-1]["active"] == "phone" and ws.json[-1]["muted"]
    asyncio.run(run())


def test_window_gone_makes_phone_live(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        await w.pc_mic(True)
        await w.pc_detach(ws)
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and w.pc_ws is None
    assert w.said[-1] == (handoff.PHONE, "Back on your phone.")


def test_second_window_replaces_first(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        a, b = FakeWS(), FakeWS()
        await w.pc_attach(a)
        await w.pc_mic(True)
        await w.pc_attach(b)
        assert a.closed and w.pc_ws is b
        assert w.active == handoff.PHONE  # the new window starts muted, phone live (edit 1)
        await w.pc_detach(a)  # the old one's late close changes nothing
        assert w.pc_ws is b
    asyncio.run(run())


def test_phone_stop_works_while_pc_live(tmp_path):
    w, _ = wiring(tmp_path)
    halted = []

    async def halt():
        halted.append(1)
        w.paused = True
    w._halt_local = halt

    async def run():
        await w.pc_attach(FakeWS())
        await w.pc_mic(True)
        await w.on_event({"kind": "stopped"})  # the phone's Stop button goes through the helper
    asyncio.run(run())
    assert halted == [1] and w.paused


def test_reply_audio_goes_to_live_side(tmp_path):
    w, _ = wiring(tmp_path)
    pushed = []

    async def capture(frame):
        pushed.append(frame)
    w.source = type("S", (), {"capture_frame": staticmethod(capture), "clear_queue": lambda self: None})()

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        await w._pcm_out(b"\1\0" * 2400)
        assert ws.bytes == [] and len(pushed) == 10  # phone live: LiveKit, 10 ms frames
        await w.switch(handoff.PC, "pc button")
        await w._pcm_out(b"\1\0" * 2400)
        assert ws.bytes == [b"\1\0" * 2400] and len(pushed) == 10
    asyncio.run(run())


# ---------- the routes ----------

async def client(tmp_path, on=True, token=True, monkeypatch=None):
    w, _ = wiring(tmp_path, on)
    cfg = Config(home=tmp_path, pc_voice=on)
    server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
    c = TestClient(server)
    await c.start_server()
    c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, pc_voice=on)
    return c, w


def host(c):
    return {"Host": f"127.0.0.1:{c.server.port}"}


def test_routes_404_when_off(tmp_path):
    async def run():
        c, _ = await client(tmp_path, on=False)
        try:
            assert (await c.get("/voice", headers=host(c))).status == 404
            assert (await c.get("/voice/ws", headers=host(c))).status == 404
        finally:
            await c.close()
    asyncio.run(run())


def test_page_guarded_and_holds_no_token(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "LOCAL_TOKEN_REQUIRED", True)

    async def run():
        c, _ = await client(tmp_path)
        try:
            r = await c.get("/voice", headers=host(c), allow_redirects=False)  # O-0208: the talk screen is in the panel
            assert r.status == 302 and r.headers["Location"] == "/setup#talk"
            r = await c.get("/setup", headers=host(c))
            assert r.status == 200
            page = await r.text()
            assert main.local_token(tmp_path) not in page and "{{" not in page
            assert (await c.get("/voice", headers={"Host": "evil.example"})).status == 403
            assert (await c.get("/voice", headers={**host(c), "Origin": "http://evil.example"})).status == 403
        finally:
            await c.close()
    asyncio.run(run())


def _ws_case(tmp_path, monkeypatch, first, headers=None):
    monkeypatch.setattr(main, "LOCAL_TOKEN_REQUIRED", True)
    monkeypatch.setattr(main, "VOICE_AUTH_S", 0.3)

    async def run():
        c, w = await client(tmp_path)
        try:
            h = {**host(c), **(headers or {})}
            try:
                ws = await c.ws_connect("/voice/ws", headers=h)
            except Exception as e:  # the guard refused the upgrade
                return "refused", w, str(e)
            if first is not None:
                await (ws.send_bytes(first) if isinstance(first, bytes) else ws.send_str(first))
            got = []
            while True:
                m = await ws.receive(timeout=2)
                if m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
                    return "closed", w, got
                got.append(m)
                if len(got) > 0 and m.type == WSMsgType.TEXT and json.loads(m.data).get("type") == "state":
                    await ws.close()
                    return "open", w, got
        finally:
            await c.close()
    return asyncio.run(run())


def test_ws_good_token_gets_state(tmp_path, monkeypatch):
    tok = main.local_token(tmp_path)
    how, w, got = _ws_case(tmp_path, monkeypatch, json.dumps({"token": tok}))
    assert how == "open"
    assert json.loads(got[0].data) == {"type": "state", "active": "phone", "muted": True, "paused": False}


@pytest.mark.parametrize("first", [None, json.dumps({"token": "wrong"}), json.dumps({}), b"\0\0" * 160, "not json"])
def test_ws_bad_or_late_token_closed_nothing_heard(tmp_path, monkeypatch, first):
    how, w, got = _ws_case(tmp_path, monkeypatch, first)
    assert how == "closed" and got == []  # nothing played or sent before the proof
    assert w.pc_ws is None


@pytest.mark.parametrize("headers", [{"Origin": "http://evil.example"}, {"Host": "evil.example"}])
def test_ws_foreign_origin_or_host_refused(tmp_path, monkeypatch, headers):
    tok = main.local_token(tmp_path)
    how, w, _ = _ws_case(tmp_path, monkeypatch, json.dumps({"token": tok}), headers)
    assert how == "refused" and w.pc_ws is None


# ---------- Mac window (UNTESTED ON MAC: text checks only, Swift can't compile here) ----------

def test_mac_mic_permission_bits():
    from desktop import app
    pl = plistlib.loads(app.mac_info_plist("1.0"))
    assert pl["NSMicrophoneUsageDescription"]
    ent = plistlib.loads((ROOT / "desktop/mac/entitlements.plist").read_bytes())
    assert ent == {"com.apple.security.device.audio-input": True}
    assert "--entitlements" in (ROOT / "desktop/mac/build_app.sh").read_text()
    swift = (ROOT / "desktop/mac/main.swift").read_text()
    assert "requestMediaCapturePermissionFor" in swift
    assert '.microphone' in swift and '"127.0.0.1"' in swift and "origin.port == port" in swift


def test_rejoined_phone_with_open_mic_is_heard(tmp_path):
    """2026-11-30: the phone left while muted and came back with its mic already open: no 'unmuted' event, so the
    relay stayed muted and dropped every word. The track's own state now decides."""
    w, _ = wiring(tmp_path)

    async def run():
        dev, _s = w.helper.pair_phone("iPhone")
        w.devices = w.helper.call("status")["devices"]
        p = type("P", (), {"identity": f"phone-{dev}"})()
        track = type("T", (), {"kind": main.rtc.TrackKind.KIND_AUDIO})()
        muted = type("Pub", (), {"kind": main.rtc.TrackKind.KIND_AUDIO, "muted": True})()
        open_ = type("Pub", (), {"kind": main.rtc.TrackKind.KIND_AUDIO, "muted": False})()
        w._watch_phone_track(track, muted, p)
        await settle()
        assert w.relay.muted  # first visit: joined muted
        w._watch_phone_track(track, open_, p)  # back with the mic open, no event
        await settle()
        assert not w.relay.muted and w.active == handoff.PHONE
        # PC live and the phone comes back with its mic open: the phone takes over
        await w.pc_attach(FakeWS())
        await w.switch(handoff.PC, "pc button")
        w._watch_phone_track(track, open_, p)
        await settle()
        assert w.active == handoff.PHONE and not w.relay.muted
    asyncio.run(run())
