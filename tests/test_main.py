import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from relay import main

ROOT = Path(__file__).resolve().parent.parent


def test_speak_cli_exit_2_when_relay_down():
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", 8787)) == 0:
            pytest.skip("relay is running on 8787")
    r = subprocess.run([sys.executable, str(ROOT / "bin" / "speak.py"), "--reply", "hi"],
                       capture_output=True, text=True)
    assert r.returncode == 2
    assert "voice relay not running" in r.stderr


def test_watchdog_counts_only_empty_windows_while_expecting():
    n = 0
    for frames in (0, 0):
        n = main.next_empty_windows(n, frames, True)
    assert n == 2
    assert main.next_empty_windows(n, 1000, True) == 0   # frames reset it
    assert main.next_empty_windows(5, 0, False) == 0     # no phone track: never stalls


def test_mic_ticker_tick_runs_and_exits_on_stall(monkeypatch):
    import asyncio

    class Stop(BaseException):
        pass

    async def run():
        w = main.Wiring.__new__(main.Wiring)  # skip AudioSource/http setup
        w.mic_frames = w.mic_peak = 0
        w.stt_task = asyncio.get_running_loop().create_future()  # pending = track subscribed
        w.relay = type("R", (), {"phone_connected": True})()
        monkeypatch.setattr(main.asyncio, "sleep", _noop)
        monkeypatch.setattr(main.os, "_exit", lambda code: (_ for _ in ()).throw(Stop(code)))
        with pytest.raises(Stop):
            await w.mic_ticker()

    async def _noop(_):
        return None

    asyncio.run(run())


def test_split_sentences_for_streaming_tts():
    assert main.split_sentences("Done. Want the next one? Yes!") == ["Done.", "Want the next one?", "Yes!"]
    assert main.split_sentences("  no punctuation here ") == ["no punctuation here"]
    # decimals and lowercase continuations are not sentence ends
    assert main.split_sentences("It scored 3.5 out of 29. ok then") == ["It scored 3.5 out of 29. ok then"]
    assert main.split_sentences("") == []


def test_to_pcm16_clips_and_scales():
    import array
    import numpy as np
    pcm = main.to_pcm16(np.array([-2.0, -1.0, 0.0, 0.5, 1.0], dtype=np.float32))
    assert array.array("h", pcm).tolist() == [-32767, -32767, 0, 16383, 32767]


def test_phone_left_cancels_stt_task():
    """O-0015: a dead track's stt_task must not outlive `phone left`, or the watchdog fires on rejoin."""
    import asyncio

    async def run():
        w = main.Wiring.__new__(main.Wiring)
        w.stt_task = asyncio.get_running_loop().create_future()  # pending = old track's STT
        left = []
        w.relay = type("R", (), {"on_phone_left": lambda self: _done(left)})()
        w.is_phone = lambda identity: True
        phone = type("P", (), {"identity": "legacy-phone"})()
        w._on_phone(phone, False)
        await asyncio.sleep(0)
        assert w.stt_task.cancelled()
        assert left == [1]

    async def _done(left):
        left.append(1)

    asyncio.run(run())


# --- Task 2: relay reads Config ---
import dataclasses
import importlib
import logging

from relay.config import Config, load_config

OLD_DEEPGRAM_URL = ("wss://api.deepgram.com/v1/listen?model=nova-3&language=en&encoding=linear16"
                    "&sample_rate=16000&channels=1&interim_results=true&punctuate=true"
                    "&smart_format=true&endpointing=700")


def test_deepgram_url_from_config(tmp_path):
    cfg = Config(home=tmp_path, stt_model="nova-2", stt_language="de", stt_endpointing_ms=300)
    url = main.deepgram_url(cfg)
    assert "model=nova-2" in url and "language=de" in url and "endpointing=300" in url
    assert main.deepgram_url(Config(home=tmp_path)) == OLD_DEEPGRAM_URL


def test_transcript_not_logged_by_default(tmp_path, monkeypatch, caplog):
    import asyncio
    w, seen = wiring(tmp_path)
    with caplog.at_level(logging.INFO, logger="relay"):
        asyncio.run(w._deliver("my secret plans"))
    assert "secret" not in caplog.text and "sent=True" in caplog.text
    caplog.clear()
    w.cfg = Config(home=tmp_path, log_transcripts=True)
    with caplog.at_level(logging.INFO, logger="relay"):
        asyncio.run(w._deliver("my secret plans"))
    assert "my secret plans" in caplog.text


@pytest.fixture
def reload_main(monkeypatch):
    def go(cfg_path):
        monkeypatch.setenv("BV_CONFIG", str(cfg_path))
        return importlib.reload(main)
    yield go
    monkeypatch.delenv("BV_CONFIG", raising=False)
    importlib.reload(main)


def test_private_config_reproduces_constants(tmp_path, reload_main):
    """A gitignored config.<name>.json (start-voice.cmd's pick) must give the literals relay/main.py had
    before Task 2. The install-specific values (home, host, ids) come from that file itself."""
    real = next(iter(sorted(ROOT.glob("config.*.json"))), None)
    if real is None:
        pytest.skip("no private config.<name>.json present (gitignored)")
    m = reload_main(real)
    home = m.CFG.home
    assert m.CFG.agent.adapter == "herdr" and m.CFG.agent.terminal_file.name == "session.json"
    assert (m.ROOM, m.RELAY_ID) == ("boss", "relay") and m.CFG.legacy_phone_id
    assert m.CFG.legacy_open_token
    assert m.make_adapter(m.CFG.agent, None, None, home=m.CFG.home).name == "herdr"  # boss still gets [voice]
    assert (m.SPEAK_HOST, m.SPEAK_PORT, m.TOKEN_PORT) == ("127.0.0.1", 8787, 8788)
    assert m.CFG.tts_engine == "kokoro" and m.KOKORO_VOICE == "af_heart"
    assert m.KOKORO_MODEL == home / "models" / "kokoro-v1.0.onnx"
    assert (m.OUTBOX, m.INBOX) == (home / "outbox", home / "inbox")
    assert m.DEEPGRAM_URL == OLD_DEEPGRAM_URL
    assert m.TOKEN_HOST and m.phone_server_url(m.CFG) == f"ws://{m.TOKEN_HOST}:7880"


import asyncio
import time
from unittest import mock

import jwt
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from relay.config import NetworkConfig
from helper_stub import HelperStub


class FakeAdapter:
    name = "fake"

    def __init__(self):
        self.got, self.stopped = [], 0

    async def deliver(self, text):
        self.got.append(text)
        return True

    async def healthy(self):
        return True

    async def stop(self):
        self.stopped += 1


def wiring(tmp_path, cfg=None):
    w = main.Wiring.__new__(main.Wiring)  # skip AudioSource/http/kokoro setup
    w.cfg = cfg or Config(home=tmp_path)
    w.helper = HelperStub()
    w.devices = []
    w.adapter = FakeAdapter()
    w.paused = False
    w.phone_identity = None
    spoken = []

    async def speak(text, reply=False):
        spoken.append(text)
        return 1
    w.relay = type("R", (), {"speak": staticmethod(speak), "phone_connected": True})()
    w.spoken = spoken
    w.source = type("S", (), {"clear_queue": lambda self: None})()
    return w, w.adapter.got


def lan_cfg(tmp_path, **kw):
    return Config(home=tmp_path, network=NetworkConfig(mode="lan", host="127.0.0.1"), **kw)


async def client_for(app):
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


def paired(w, key=False):
    """A paired phone in the helper (stub), and the relay's device list refreshed as the event would."""
    dev, secret = w.helper.pair_phone("iPhone", key=key)
    w.devices = w.helper.call("status")["devices"]
    return dev, secret


def claims_of(tok):
    return jwt.decode(tok["participantToken"], options={"verify_signature": False})


def test_unpaired_identity_ignored(tmp_path):
    w, _ = wiring(tmp_path)
    device_id, _ = paired(w)
    assert w.is_phone(f"phone-{device_id}")
    assert not w.is_phone("phone-intruder") and not w.is_phone("legacy-phone")
    w2, _ = wiring(tmp_path, Config(home=tmp_path, legacy_phone_id="legacy-phone"))
    assert not w2.is_phone("legacy-phone")  # P6: the helper never mints a legacy identity
    track = type("T", (), {"kind": main.rtc.TrackKind.KIND_AUDIO})()
    w.stt_task = None
    w._watch_phone_track(track, None, type("P", (), {"identity": "phone-intruder"})())
    assert w.stt_task is None


def test_upload_from_unpaired_dropped(tmp_path):
    w, _ = wiring(tmp_path)
    reader = mock.Mock()
    w._uploads = set()
    w._on_upload(reader, "phone-intruder")
    reader.close.assert_called_once()
    assert not w._uploads


def test_utterance_goes_to_adapter(tmp_path):
    w, got = wiring(tmp_path)
    assert asyncio.run(w._deliver("[voice] hello & 100%")) is True
    assert got == ["[voice] hello & 100%"]


def test_pair_code_route_loopback_only(tmp_path):
    async def run():
        cfg = lan_cfg(tmp_path)
        h = HelperStub()
        app = main.speak_app(cfg, h, relay=None, wiring=None)
        c = await client_for(app)
        try:
            r = await c.post("/pair-code", headers={"Host": f"127.0.0.1:{cfg.speak_port}"})  # what the CLI sends
            assert r.status == 200
            body = await r.json()
            assert body["url"] == "https://127.0.0.1:8443" and body["fp"] == "ab" * 32  # the helper's answer
            assert h.dispatch("phone_pair", {"code": body["code"]}, "web")["device_id"]  # the code is real
        finally:
            await c.close()
        transport = mock.Mock()
        transport.get_extra_info.return_value = ("192.168.1.9", 5555)
        req = make_mocked_request("POST", "/pair-code", app=app, transport=transport)
        assert (await main.handle_pair_code(req)).status == 403
        # P6: a phone is paired now, so a new code needs its Face ID: the helper refuses without proof
        c = await client_for(app)
        try:
            r = await c.post("/pair-code", headers={"Host": f"127.0.0.1:{cfg.speak_port}"})
            assert r.status == 403 and "Face ID" in (await r.json())["error"]
        finally:
            await c.close()
        assert not {x.resource.canonical for x in app.router.routes()} & {"/pair", "/token"}  # none here now
    asyncio.run(run())


def packet(payload, identity, topic="control"):
    return type("D", (), {"data": json.dumps(payload).encode(), "topic": topic,
                          "participant": type("P", (), {"identity": identity})()})()


def test_control_stop_from_paired_phone_only(tmp_path):
    async def run():
        w, _ = wiring(tmp_path)
        device_id, _ = paired(w)
        await w._on_control(packet({"cmd": "stop"}, "phone-intruder"))
        assert w.adapter.stopped == 0 and not w.paused
        await w._on_control(packet({"cmd": "stop"}, f"phone-{device_id}", topic="other"))
        assert w.adapter.stopped == 0
        await w._on_control(packet({"cmd": "stop"}, f"phone-{device_id}"))
        assert w.adapter.stopped == 1 and w.paused
        assert "Stopped." in w.spoken
        assert await w._deliver("[voice] do more") is True
        assert w.adapter.got == []  # paused: nothing reaches the agent
    asyncio.run(run())


def test_spoken_stop_stop_stop_never_reaches_agent(tmp_path):
    async def run():
        w, got = wiring(tmp_path)
        assert await w._deliver("[voice] Stop, stop. Stop!") is True
        assert got == [] and w.adapter.stopped == 1 and w.paused
        w2, got2 = wiring(tmp_path)
        await w2._deliver("[voice] don't stop the build")
        assert got2 == ["[voice] don't stop the build"] and not w2.paused
    asyncio.run(run())


def test_resume_comes_from_the_helper_not_the_data_channel(tmp_path):
    """P6: a relayed data-channel resume is no proof; the phone POSTs /resume to the helper -> event "resumed"."""
    async def run():
        w, got = wiring(tmp_path)
        device_id, secret = paired(w)
        await w._on_control(packet({"cmd": "stop"}, f"phone-{device_id}"))
        assert w.helper.stopped and w.paused
        await w._on_control(packet({"cmd": "resume"}, f"phone-{device_id}"))
        assert w.paused and w.helper.stopped  # ignored
        w.helper.dispatch("phone_resume", {"secret": secret}, "web")  # the phone's own Resume (bearer)
        await w.on_event(w.helper.call("events", {"after": 0})["events"][-1])
        assert not w.paused
        await w._deliver("[voice] go on")
        assert got == ["[voice] go on"]
    asyncio.run(run())


def test_phone_stop_through_the_helper_stops_the_relay(tmp_path):
    """The phone's /stop reaches the helper even with the relay hung; the event then stops this process too."""
    async def run():
        w, got = wiring(tmp_path)
        _, secret = paired(w)
        w.helper.dispatch("phone_stop", {"secret": secret}, "web")
        await w.on_event(w.helper.call("events", {"after": 0})["events"][-1])
        assert w.paused and w.adapter.stopped == 1
        await w._deliver("[voice] do more")
        assert got == []
    asyncio.run(run())


def test_restore_stop_reads_the_helper_and_fails_closed(tmp_path):
    w, _ = wiring(tmp_path)
    w.approvals = None
    w.helper.stopped = True
    w.restore_stop()
    assert w.paused
    w2, _ = wiring(tmp_path)
    w2.approvals = None

    class Down:
        def call(self, m, a=None):
            raise OSError("no helper")
    w2.helper = Down()
    w2.restore_stop()
    assert w2.paused  # helper unreachable: start stopped


def test_watch_events_applies_device_events(tmp_path):
    async def run():
        w, _ = wiring(tmp_path)
        w.approvals = None
        cut = []

        async def cut_off(identity):
            cut.append(identity)
        w.cut_off = cut_off
        task = asyncio.create_task(w.watch_events(backoff=0.01, poll_s=0.2))
        await asyncio.sleep(0.05)
        dev, _ = w.helper.pair_phone("iPhone", key=False)
        w.helper._event("device_paired", device_id=dev)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if w.is_phone(f"phone-{dev}"):
                break
        assert w.is_phone(f"phone-{dev}")
        w.helper.dispatch("revoke", {"device_id": dev}, "admin")  # a keyless phone: only admin (review M1)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if cut:
                break
        task.cancel()
        assert cut == [f"phone-{dev}"] and not w.is_phone(f"phone-{dev}")
    asyncio.run(run())


def test_revoke_route_cuts_off_phone_now(tmp_path):
    """CLI `revoke` -> loopback /revoke on the running relay: the phone stops counting at once."""
    async def run():
        w, _ = wiring(tmp_path)
        device_id, secret = paired(w)
        w.phone_identity = f"phone-{device_id}"
        w.stt_task = asyncio.get_running_loop().create_future()  # its audio is being transcribed
        left = []

        async def on_phone_left():
            left.append(1)
        w.relay.on_phone_left = on_phone_left
        app = main.speak_app(w.cfg, w.helper, relay=w.relay, wiring=w)
        c = await client_for(app)
        H = {"Host": f"127.0.0.1:{app['cfg'].speak_port}"}  # what the CLI and hooks send (O-0138 S1)
        try:
            assert (await c.post("/revoke", headers=H, json={})).status == 400
            r = await c.post("/revoke", headers=H, json={"device_id": device_id})  # review M1: keyless = admin only
            assert r.status == 403 and "admin revoke" in (await r.json())["error"] and w.is_phone(f"phone-{device_id}")
            w.helper.role = "admin"  # as `handby admin revoke` would reach the helper: removed now
            r = await c.post("/revoke", headers=H, json={"device_id": device_id})
            assert r.status == 200 and (await r.json()) == {"revoked": True}
            assert (await (await c.post("/revoke", headers=H, json={"device_id": device_id})).json()) == {"revoked": False}
        finally:
            await c.close()
        assert not w.is_phone(f"phone-{device_id}") and not w.helper.devices
        assert w.helper.kicked == [f"phone-{device_id}"] * 2  # the helper's own kick + the relay's cut_off
        assert w.stt_task.cancelled() and w.phone_identity is None and left == [1]
        transport = mock.Mock()
        transport.get_extra_info.return_value = ("192.168.1.9", 5555)
        req = make_mocked_request("POST", "/revoke", app=app, transport=transport)
        assert (await main.handle_revoke(req)).status == 403
    asyncio.run(run())


def test_relay_room_never_uses_public_stun():
    """livekit-server sends Google/Twilio STUN by default and the SDK uses the SFU's list when ours
    is empty, so the relay passes its own loopback-only list (nothing leaves the PC for STUN)."""
    from urllib.parse import urlsplit
    servers = main.ROOM_OPTIONS.rtc_config.ice_servers
    assert servers, "an empty list falls back to the SFU's public STUN servers"
    for s in servers:
        for u in s.urls:
            host = urlsplit("//" + u.split(":", 1)[1]).hostname
            assert host == "127.0.0.1", u


def test_play_sends_reply_text_to_the_phone_only(tmp_path):
    """O-0076: the app's "Last reply" reads text stream topic `reply`; a send failure never stops speech."""
    async def run():
        w, _ = wiring(tmp_path)
        sent = []

        class LP:
            async def send_text(self, text, *, topic, destination_identities):
                sent.append((text, topic, destination_identities))
        w.room = type("Room", (), {"local_participant": LP()})()
        await w._send_reply_text("hi")
        assert sent == []  # no phone in the room: nothing to send
        w.phone_identity = "phone-abc"
        await w._send_reply_text("Done. Two files changed.")
        assert sent == [("Done. Two files changed.", "reply", ["phone-abc"])]

        async def boom(*a, **k):
            raise RuntimeError("phone left")
        w.room.local_participant.send_text = boom
        await w._send_reply_text("still fine")  # logged, not raised
    asyncio.run(run())


def test_control_pause_resume_from_paired_phone_only(tmp_path):
    """O-0078: {"action": "pause"|"resume"} on topic control holds/releases speech; shows flush on resume."""
    async def run():
        w, _ = wiring(tmp_path)
        device_id, _ = paired(w)
        calls, flushed = [], []
        w.relay = type("R", (), {"pause": lambda self: calls.append("pause"),
                                 "resume": lambda self: calls.append("resume")})()

        async def flush():
            flushed.append(1)
        w.shower = type("S", (), {"flush": staticmethod(flush)})()
        await w._on_control(packet({"action": "pause"}, "phone-intruder"))
        assert calls == []
        await w._on_control(packet({"action": "pause"}, f"phone-{device_id}"))
        await w._on_control(packet({"action": "resume"}, f"phone-{device_id}"))
        assert calls == ["pause", "resume"] and flushed == [1]
        assert not w.paused  # the agent kill switch is a different thing: untouched
    asyncio.run(run())


def test_status_endpoint_and_send_status(tmp_path):
    async def run():
        w, _ = wiring(tmp_path)
        sent = []

        class LP:
            async def publish_data(self, data, reliable, topic, destination_identities):
                sent.append((json.loads(data), topic, destination_identities))
        w.room = type("Room", (), {"local_participant": LP()})()
        await w.send_status("heard")  # no phone in the room yet: nothing sent
        assert sent == []
        w.phone_identity = "phone-1"
        app = main.speak_app(Config(home=tmp_path), w.helper, relay=None, wiring=w)
        c = await client_for(app)
        H = {"Host": f"127.0.0.1:{app['cfg'].speak_port}"}  # what the CLI and hooks send (O-0138 S1)
        try:
            r = await c.post("/status", headers=H, json={"state": "working", "label": "Searching 3 sites"})
            assert r.status == 202
            assert (await c.post("/status", headers=H, json={"state": "dancing"})).status == 400
            assert (await c.post("/status", headers=H, json={"state": "idle", "label": 3})).status == 400
        finally:
            await c.close()
        assert sent == [({"state": "working", "label": "Searching 3 sites"}, "status", ["phone-1"])]
    asyncio.run(run())


def test_setup_uninstall_needs_confirm_then_runs_detached(tmp_path, monkeypatch):
    """O-0135: uninstall with no Terminal. The setup page asks first, then runs `uninstall --purge` in its own
    session (it stops `up`, and so this relay, on the way)."""
    spawned = []
    monkeypatch.setattr(main.subprocess, "Popen", lambda argv, **kw: spawned.append((argv, kw)))

    async def run():
        cfg = lan_cfg(tmp_path)
        c = await client_for(main.speak_app(cfg, HelperStub(), relay=None, wiring=None))
        h = {"Host": f"127.0.0.1:{cfg.speak_port}"}
        try:
            assert (await c.post("/setup/uninstall", json={}, headers=h)).status == 400 and not spawned
            r = await c.post("/setup/uninstall", json={"confirm": "uninstall"}, headers=h)
            assert r.status == 200 and (await r.json())["uninstalling"] is True
        finally:
            await c.close()
    asyncio.run(run())
    argv, kw = spawned[0]
    assert "uninstall" in argv and "--purge" in argv
    assert kw.get("start_new_session") or kw.get("creationflags")


def test_uninstall_argv_deletes_only_an_installed_program_folder(tmp_path):
    inst = tmp_path / "Library" / "Application Support" / "Handby"
    a = main.uninstall_argv(inst, "/py", win=False)
    assert a[0] == "/bin/sh" and str(inst) in a and "rm -rf" in a[2]
    dev = tmp_path / "alongside"  # a git checkout: never deleted
    assert "rm -rf" not in " ".join(main.uninstall_argv(dev, "/py", win=False))
    assert main.uninstall_argv(inst, "py.exe", win=True)[1:] == [str(inst / "bin" / "handby.py"), "uninstall", "--purge"]


def _local_wiring(tmp_path, monkeypatch):
    from relay import local_stt
    w, _ = wiring(tmp_path)
    heard = []

    async def on_transcript(text, final):
        heard.append((text, final))
    w.relay.on_transcript = on_transcript
    w.approvals, w.mic_frames, w.mic_peak = None, 0, 0
    w.local_stt_on, w._seg, w._local_pending = False, None, set()

    class FakeLocal:
        async def transcribe(self, pcm):
            return f"said {len(pcm) // 32000}s"
    w.local = FakeLocal()
    return w, heard, local_stt


def _frames(pcm, ms=20):
    from relay.local_stt import RATE
    step = RATE * ms // 1000 * 2

    class Ev:
        def __init__(self, b):
            import array
            self.frame = type("F", (), {"data": memoryview(array.array("h", b))})()

    async def gen():
        for i in range(0, len(pcm), step):
            yield Ev(pcm[i:i + step])
    return gen()


def test_no_deepgram_key_uses_local_whisper(tmp_path, monkeypatch):
    from tests.test_local_stt import tone
    w, heard, _ = _local_wiring(tmp_path, monkeypatch)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)

    async def run():
        with pytest.raises(main.TrackEnded):
            await w._local_session(_frames(tone(2.0, 3000) + tone(1.0, 0)))
        await asyncio.gather(*w._local_pending)
    asyncio.run(run())
    assert heard == [("said 2s", True)]


def test_mute_waits_for_the_last_local_words(tmp_path, monkeypatch):
    from tests.test_local_stt import tone
    from relay import local_stt
    w, heard, _ = _local_wiring(tmp_path, monkeypatch)
    w._seg = local_stt.Segmenter()
    for f in [tone(1.0, 3000)[i:i + 640] for i in range(0, 32000, 640)]:
        assert w._seg.feed(f) is None  # still talking when the phone mutes
    order = []

    async def on_mute():
        order.append(("mute", list(heard)))
    w.relay.on_mute = on_mute
    asyncio.run(w._muted())
    assert order == [("mute", [("said 1s", True)])]


def test_deepgram_402_switches_to_local_and_says_so_once(tmp_path, monkeypatch):
    w, heard, _ = _local_wiring(tmp_path, monkeypatch)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test")

    class Refused:
        def ws_connect(self, *a, **k):
            raise main.aiohttp.WSServerHandshakeError(mock.Mock(real_url="x"), (), status=402, message="Payment Required")
    w.http = Refused()
    went_local = []

    async def local_session(frames):
        went_local.append(True)
    w._local_session = local_session

    class Stream:
        def __aiter__(self):
            return self

        async def aclose(self):
            pass
    monkeypatch.setattr(main.rtc, "AudioStream", lambda *a, **k: Stream())
    asyncio.run(w.stt(None))
    asyncio.run(w._go_local("again"))
    assert went_local == [True] and w.local_stt_on
    assert len(w.spoken) == 1 and "Deepgram" in w.spoken[0]


def test_mute_waits_for_audio_still_in_transit(tmp_path, monkeypatch):
    """The mute signal beats the last audio frames: words that arrive just after it must still count."""
    from tests.test_local_stt import tone
    from relay import local_stt
    w, heard, _ = _local_wiring(tmp_path, monkeypatch)
    w._seg = local_stt.Segmenter()
    w._seg.feed(tone(0.5, 3000))
    w._last_frame = main.time.monotonic()

    async def late_frames():  # 0.5 s more speech arrives after the mute, 20 ms at a time
        for _ in range(25):
            await asyncio.sleep(0.02)
            w._seg.feed(tone(0.02, 3000))
            w._last_frame = main.time.monotonic()
    order = []

    async def on_mute():
        order.append(list(heard))
    w.relay.on_mute = on_mute

    async def run():
        t = asyncio.create_task(late_frames())
        await w._muted()
        await t
    asyncio.run(run())
    assert order == [[("said 1s", True)]]  # the whole second, not just the first half



def test_show_copies_off_the_event_loop(tmp_path, monkeypatch):
    """al-fable-2 #12: enqueue copies up to 100 MB; on the loop that freezes audio and Stop for the copy."""
    import asyncio
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(main, "enqueue", lambda *a, **k: time.sleep(0.3))

    async def flush():
        return 0
    fake = SimpleNamespace(shower=SimpleNamespace(flush=flush))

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
        await asyncio.sleep(0.05)
        await main.Wiring._show(fake, tmp_path / "x.png", "c")
        stop.set()
        await t
        return max(gaps)
    assert asyncio.run(run()) < 0.25


class _FakeHelper:
    def __init__(self):
        self.devices, self.stopped, self.boot, self.seq, self.queue = [], False, "b1", 0, []

    def call(self, method, args=None):
        if method == "status":
            return {"devices": self.devices, "stopped": self.stopped}
        if method == "events":
            if args["after"] > self.seq:
                args = {**args, "after": 0}
            evs = [e for e in self.queue if e["seq"] > args["after"]]
            return {"seq": self.seq, "events": evs, "boot": self.boot}
        return {}


def _bare_wiring(helper):
    from types import SimpleNamespace
    w = main.Wiring.__new__(main.Wiring)
    w.helper, w.devices, w.paused, w.approvals, w.phone_identity = helper, [], False, None, None
    w.cfg = SimpleNamespace(home=Path("."))
    w.joined = []
    w._on_phone = lambda p, joined: w.joined.append((p.identity, joined))
    return w


def test_a_phone_already_in_the_room_is_picked_up_when_its_pairing_arrives():
    """al-fable-2 #9b: the phone joined before the device_paired event; it was ignored until it reconnected."""
    import asyncio
    from types import SimpleNamespace
    h = _FakeHelper()
    w = _bare_wiring(h)
    w.room = SimpleNamespace(remote_participants={"phone-d1": SimpleNamespace(identity="phone-d1",
                                                                            track_publications={})})
    h.devices = [{"device_id": "d1"}]
    asyncio.run(w.on_event({"kind": "device_paired", "device_id": "d1"}))
    assert w.joined == [("phone-d1", True)]


def test_a_helper_restart_is_noticed_and_state_reread(monkeypatch):
    """al-fable-2 #9a: after a helper restart the relay's `after` can be below the new seq, so events since the
    restart are skipped, and a helper that came back stopped left the relay unpaused."""
    import asyncio
    h = _FakeHelper()
    w = _bare_wiring(h)
    halted = []

    async def halt():
        halted.append(1)
        w.paused = True
    w._halt_local = halt
    monkeypatch.setattr(main.desktop_mod, "prune_screens", lambda home: None)

    async def run():
        h.seq = 10
        task = asyncio.create_task(w.watch_events(backoff=0.01, poll_s=0))
        await asyncio.sleep(0.1)
        h.boot, h.seq, h.stopped = "b2", 12, True  # restarted, already past the relay's seq, and stopped
        h.queue = [{"seq": i, "kind": "noop"} for i in range(1, 13)]
        await asyncio.sleep(0.2)
        task.cancel()
    asyncio.run(run())
    assert w.paused and halted
