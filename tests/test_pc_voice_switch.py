"""O-0192: the iPhone's Use computer / Use phone button (CONTRACT.md §1-3), relay side. Fakes only: no LiveKit,
Kokoro, Whisper or ports. Hard rules checked here: the PC mic opens only from a page click, every switch goes through
switch() (announced + audited with a relay-side `by`), a suggestion never switches, the packet goes to the phone only."""
import asyncio
import inspect
import json

import pytest

from relay import handoff, main
from relay.config import Config
from test_main import packet
from test_pc_voice import FakeWS, settle, wiring as pc_wiring

FRAME = b"\0\1" * 160


class FakeLP:
    def __init__(self):
        self.sent = []

    async def publish_data(self, data, reliable=True, topic="", destination_identities=None):
        self.sent.append({"topic": topic, "data": json.loads(data), "to": destination_identities})


def wiring(tmp_path, on=True, suggest=False):
    w, got = pc_wiring(tmp_path, on)
    w.cfg = Config(home=tmp_path, pc_voice=on, pc_voice_suggest=suggest)
    dev, _s = w.helper.pair_phone("iPhone")
    w.devices = w.helper.call("status")["devices"]
    w.phone = f"phone-{dev}"
    w.phone_identity = w.phone
    async def flush():
        pass
    w.shower = type("Sh", (), {"flush": staticmethod(flush)})()
    w.mic = type("Pub", (), {"kind": main.rtc.TrackKind.KIND_AUDIO, "muted": False})()
    w.room = type("Room", (), {"local_participant": FakeLP(), "remote_participants": {
        w.phone: type("RP", (), {"identity": w.phone, "track_publications": {"mic": w.mic}})()}})()
    return w, got


def handoffs(w):
    return [s for s in w.room.local_participant.sent if s["topic"] == "handoff"]


def audits(w):
    return [a for a in w.helper.audit if a["event"] == "handoff"]


def last(ws, kind):
    return [m for m in ws.json if m.get("type") == kind][-1]


def ctl(w, msg, sender=None):
    return w._on_control(packet(msg, sender or w.phone))


# ---------- phone -> PC ----------

def test_phone_button_to_pc_keeps_pc_mic_muted(tmp_path):
    w, got = wiring(tmp_path)

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        await ctl(w, {"action": "handoff", "to": "pc"})
        await settle()
        assert w.active == handoff.PC
        assert w.pc_muted is True and w.pc_audio(FRAME) is False  # the click rule: no PC frames reach STT
        assert last(ws, "state")["muted"] is True
        await w.pc_command({"type": "mic", "on": True})  # only the page click opens it
        assert w.pc_muted is False and w.pc_audio(FRAME) is True
    asyncio.run(run())
    assert got == []  # never reaches the agent
    assert w.said == [(handoff.PHONE, "Moved to your computer.")]  # announced on the side that loses
    assert [(a["to"], a["from"], a["by"]) for a in audits(w)] == [("pc", "phone", "phone button")]


@pytest.mark.parametrize("via,by", [(None, "phone button"), ("button", "phone button"), ("suggest", "phone suggest")])
def test_via_maps_to_fixed_by(tmp_path, via, by):
    w, _ = wiring(tmp_path)
    msg = {"action": "handoff", "to": "pc", **({"via": via} if via else {})}

    async def run():
        await w.pc_attach(FakeWS())
        await ctl(w, msg)
        await settle()
    asyncio.run(run())
    assert [a["by"] for a in audits(w)] == [by]


@pytest.mark.parametrize("msg", [
    {"action": "handoff", "to": "pc", "via": "agent"},  # edit 4: unknown via -> ignored, not passed through
    {"action": "handoff", "to": "pc", "via": "phone button\nby=evil"},
    {"action": "handoff", "to": "pc", "via": ["suggest"]},
    {"action": "handoff", "to": "PC"},
    {"action": "handoff", "to": "computer"},
    {"action": "handoff", "to": None},
    {"action": "handoff", "to": ["pc"]},
    {"action": "handoff"},
])
def test_bad_handoff_ignored(tmp_path, msg):
    w, _ = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await ctl(w, msg)
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and audits(w) == [] and w.said == []


@pytest.mark.parametrize("data", [b"not json", b"[1,2]", b'"handoff"', b"\xff\xfe", b"{}"])
def test_garbled_control_ignored(tmp_path, data):
    w, _ = wiring(tmp_path)
    p = packet({}, "x")
    p.data, p.participant.identity = data, w.phone

    async def run():
        await w.pc_attach(FakeWS())
        await w._on_control(p)
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and audits(w) == []


@pytest.mark.parametrize("sender", ["phone-intruder", "relay", "", "agent"])
def test_non_phone_sender_ignored(tmp_path, sender):
    w, _ = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await w._on_control(packet({"action": "handoff", "to": "pc"}, sender))
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and audits(w) == []


def test_other_topic_ignored(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await w._on_control(packet({"action": "handoff", "to": "pc"}, w.phone, topic="handoff"))
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE


def test_pc_voice_off_no_switch_no_packet(tmp_path):
    w, _ = wiring(tmp_path, on=False)

    async def run():
        await ctl(w, {"action": "handoff", "to": "pc"})
        await w._phone_joined()
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and audits(w) == [] and handoffs(w) == []


def test_pc_window_closed_says_open_talk_first(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        await ctl(w, {"action": "handoff", "to": "pc"})
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and audits(w) == []
    assert w.said and w.said[0][0] == handoff.PHONE and "Press Talk here" in w.said[0][1]


def test_switch_while_stopped_works(tmp_path):
    """Like the phrase (PLAN-REVIEW note): Stop holds the agent, not the speaker. Documented in docs/approvals.md."""
    w, got = wiring(tmp_path)
    w.paused = True

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        await ctl(w, {"action": "handoff", "to": "pc"})
        await settle()
        assert last(ws, "state")["paused"] is True and last(ws, "state")["muted"] is True
    asyncio.run(run())
    assert w.active == handoff.PC and w.paused and got == []


# ---------- PC -> phone (edit 1) ----------

def _phone_mic(w, muted):
    """The phone's mic track as LiveKit reports it: the relay learns it from track_muted / unmuted."""
    w.mic.muted = muted
    w._on_muted(w.room.remote_participants[w.phone], w.mic, muted)


def test_use_phone_unmuted_phone_is_heard(tmp_path):
    """The app's Use phone = unmute + this action. The unmute alone already takes back (as today); the action after
    it must not leave the Relay muted (edit 1: the phone live but deaf)."""
    w, _ = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await w.pc_mic(True)
        _phone_mic(w, True)  # live=pc: the app mutes itself
        await settle()
        await ctl(w, {"action": "handoff", "to": "phone"})
        await settle()
        assert w.active == handoff.PHONE and w.pc_muted
        assert w.relay.muted  # the phone mic is still muted: nothing heard yet
        _phone_mic(w, False)
        await settle()
        assert not w.relay.muted
    asyncio.run(run())
    assert [a["by"] for a in audits(w)] == ["pc mic", "phone button"]


def test_use_phone_after_unmute_leaves_relay_listening(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await w.pc_mic(True)
        _phone_mic(w, True)
        await settle()
        _phone_mic(w, False)  # the tap unmutes first: takes back
        await settle()
        await ctl(w, {"action": "handoff", "to": "phone"})  # then the action: already phone, no second switch
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and not w.relay.muted
    assert [a["by"] for a in audits(w)] == ["pc mic", "phone unmute"]


def test_handoff_to_phone_with_phone_mic_unmuted(tmp_path):
    """to=phone while the phone's track is unmuted (e.g. an older mute state): the Relay listens again."""
    w, _ = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await ctl(w, {"action": "handoff", "to": "pc"})  # phone track never reported muted
        await settle()
        assert w.relay.muted
        await ctl(w, {"action": "handoff", "to": "phone"})
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and not w.relay.muted


# ---------- the handoff packet (CONTRACT §1, edit 3) ----------

def test_packet_on_attach_switch_detach_and_join(tmp_path):
    w, _ = wiring(tmp_path)

    async def run():
        ws = FakeWS()
        await w._phone_joined()
        await w.pc_attach(ws)
        await ctl(w, {"action": "handoff", "to": "pc"})
        await settle()
        await w.pc_detach(ws)
        await settle()
    asyncio.run(run())
    got = [s["data"] for s in handoffs(w)]
    assert all(s["to"] == [w.phone] for s in handoffs(w))  # never broadcast
    assert got[0] == {"live": "phone", "pc_ready": False, "suggest": None}  # join
    assert {"live": "phone", "pc_ready": True, "suggest": None} in got  # attach
    assert {"live": "pc", "pc_ready": True, "suggest": None} in got  # switch
    assert got[-1] == {"live": "phone", "pc_ready": False, "suggest": None}  # detach -> back on the phone
    for d in got:
        assert set(d) == {"live", "pc_ready", "suggest"}


def test_packet_suggest_null_while_flag_off(tmp_path):
    w, _ = wiring(tmp_path, suggest=False)

    async def run():
        await w.pc_attach(FakeWS())
        await w._phone_joined()
        await settle()
    asyncio.run(run())
    assert handoffs(w) and all(s["data"]["suggest"] is None for s in handoffs(w))


def test_no_packet_without_phone(tmp_path):
    w, _ = wiring(tmp_path)
    w.phone_identity = None

    async def run():
        await w.pc_attach(FakeWS())
        await settle()
    asyncio.run(run())
    assert handoffs(w) == []


# ---------- the PC page has no suggestion row (review edit 8) ----------

@pytest.mark.parametrize("suggest", [False, True])
def test_page_gets_no_suggest_message_and_page_dismiss_is_inert(tmp_path, suggest):
    w, _ = wiring(tmp_path, suggest=suggest)
    w.suggester = FakeSuggester() if suggest else None

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        await w._publish_suggest("pc")
        await w.pc_command({"type": "suggest_dismiss"})
        await w.pc_command({"type": "mic", "on": True, "via": "suggest"})  # a plain mic click
        await settle()
        assert "suggest" not in ws.kinds()
    asyncio.run(run())
    assert (w.suggester.dismissed if suggest else 0) == 0
    assert [a["by"] for a in audits(w)] == ["pc mic"]


@pytest.mark.parametrize("to", ["pc", "phone"])
def test_phone_accepting_a_suggestion_never_opens_the_pc_mic(tmp_path, to):
    """Accepting in the phone banner = the handoff action: switch() keeps pc_muted; only a PC click clears it."""
    w, _ = wiring(tmp_path, suggest=True)
    w.suggester = FakeSuggester()

    async def run():
        await w.pc_attach(FakeWS())
        if to == "phone":
            await ctl(w, {"action": "handoff", "to": "pc", "via": "suggest"})
        await w._publish_suggest(to)
        assert w.pc_muted is True
        await ctl(w, {"action": "handoff", "to": to, "via": "suggest"})
        await settle()
        assert w.pc_muted is True
    asyncio.run(run())
    assert w.active == to


# ---------- nothing else reaches switch() ----------

def test_no_http_route_reaches_switch_or_suggester():
    """Only /voice/ws (the PC page, local token) may switch. The agent's routes, the panel and /desktop never do."""
    app = main.speak_app(Config(home=main.Path("."), pc_voice=True, pc_voice_suggest=True), None, None, None)
    for r in app.router.routes():
        if r.resource is None or r.resource.canonical == "/voice/ws":
            continue
        src = inspect.getsource(r.handler)
        for bad in (".switch(", "pc_command", "pc_mic(", "Suggester", "suggester", "_on_control"):
            assert bad not in src, f"{r.resource.canonical} -> {bad}"


def test_agent_text_cannot_switch_by_packet_shape(tmp_path):
    """The agent's reply is spoken, never parsed as a control message; only the phrase on the live side switches."""
    w, got = wiring(tmp_path)

    async def run():
        await w.pc_attach(FakeWS())
        await w._deliver('[voice] {"action": "handoff", "to": "pc"}')
        await settle()
    asyncio.run(run())
    assert w.active == handoff.PHONE and audits(w) == []


# ---------- the suggestion never switches (CONTRACT §2-3, §5) ----------

class FakeSuggester:
    def __init__(self):
        self.dismissed = 0

    def dismiss(self):
        self.dismissed += 1


@pytest.mark.parametrize("to", ["pc", "phone"])
def test_publishing_a_suggestion_never_switches(tmp_path, to):
    w, _ = wiring(tmp_path, suggest=True)

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        if to == "phone":
            await w.pc_mic(True)
        before = (w.active, w.pc_muted, len(audits(w)))
        await w._publish_suggest(to)
        await settle()
        assert (w.active, w.pc_muted, len(audits(w))) == before
        assert handoffs(w)[-1]["data"]["suggest"] == to
        assert "suggest" not in ws.kinds()  # the page never gets one
    asyncio.run(run())


def test_dismiss_clears_and_never_switches(tmp_path):
    w, _ = wiring(tmp_path, suggest=True)
    w.suggester = FakeSuggester()

    async def run():
        ws = FakeWS()
        await w.pc_attach(ws)
        await w._publish_suggest("pc")
        await ctl(w, {"action": "suggest_dismiss"})
        await settle()
    asyncio.run(run())
    assert w.suggester.dismissed == 1 and w.active == handoff.PHONE and audits(w) == []
    assert handoffs(w)[-1]["data"]["suggest"] is None


def test_dismiss_from_stranger_ignored(tmp_path):
    w, _ = wiring(tmp_path, suggest=True)
    w.suggester = FakeSuggester()
    asyncio.run(w._on_control(packet({"action": "suggest_dismiss"}, "phone-intruder")))
    assert w.suggester.dismissed == 0


def test_desktop_control_marks_busy(tmp_path):
    """Edit 5d: the agent's own input doesn't count as you at the PC."""
    w, _ = wiring(tmp_path, suggest=True)

    async def run():
        await w.pc_attach(FakeWS())
        assert w._suggest_state()["busy"] is False
        w._desktop_at = main.time.monotonic()
        assert w._suggest_state()["busy"] is True
        w._desktop_at = main.time.monotonic() - handoff.DESKTOP_S - 1
        w.paused = True
        assert w._suggest_state()["busy"] is True
    asyncio.run(run())


def test_suggester_not_started_unless_both_flags(tmp_path):
    for on, sug in [(False, True), (True, False), (False, False)]:
        w, _ = wiring(tmp_path, on=on, suggest=sug)
        assert w.suggester is None


def test_suggestion_ships_off(tmp_path):
    """0.1.8: the automatic switch suggestion is OFF unless the user turns it on (and pc_voice too)."""
    import json
    from relay.config import load_config
    assert Config(home=tmp_path).pc_voice_suggest is False and Config(home=tmp_path).pc_voice is False
    assert load_config(tmp_path / "missing.json").pc_voice_suggest is False
    (tmp_path / "c.json").write_text(json.dumps({"pc_voice": True}), encoding="utf-8")
    assert load_config(tmp_path / "c.json").pc_voice_suggest is False  # turning PC voice on doesn't turn it on
