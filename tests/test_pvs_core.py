"""O-0192 core wiring (relay/main.py): the phone handoff action, the handoff packet, agent input marked synthetic."""
import pytest
import asyncio, json, types
from relay import handoff
from relay.handoff import PC, PHONE
from test_pc_voice import wiring, FakeWS, settle

class Pkt:
    def __init__(self, d, ident="phone-a"):
        self.data = json.dumps(d).encode(); self.topic = "control"
        self.participant = types.SimpleNamespace(identity=ident)

class Room:
    def __init__(self, muted=False):
        self.sent = []
        lp = types.SimpleNamespace()
        async def pub(data, reliable, topic, destination_identities):
            self.sent.append((topic, json.loads(data), destination_identities))
        lp.publish_data = pub
        self.local_participant = lp
        from livekit import rtc
        pubk = types.SimpleNamespace(kind=rtc.TrackKind.KIND_AUDIO, muted=muted)
        self.remote_participants = {"phone-a": types.SimpleNamespace(track_publications={"x": pubk})}

def test_smoke(tmp_path):
    w, got = wiring(tmp_path)
    w.is_phone = lambda i: i.startswith("phone-")
    w.room, w.phone_identity = Room(), "phone-a"
    unm = []
    async def on_unmute(): unm.append(1)
    w.relay.on_unmute = on_unmute
    async def run():
        await w.pc_attach(FakeWS())
        await w._on_control(Pkt({"action": "handoff", "to": "pc"}))
        await settle()
        assert w.active == PC and w.pc_muted
        await w._on_control(Pkt({"action": "handoff", "to": "pc", "via": "evil"}))
        await w._on_control(Pkt({"action": "handoff", "to": "phone", "via": ["x"]}))
        await w._on_control(Pkt({"action": "handoff", "to": "phone"}, ident="stranger"))
        assert w.active == PC
        await w._on_control(Pkt({"action": "handoff", "to": "phone", "via": "suggest"}))
        await settle()
        assert w.active == PHONE and unm == [1]
    asyncio.run(run())
    hs = [s for s in w.room.sent if s[0] == "handoff"]
    assert hs[0][1] == {"live": "phone", "pc_ready": True, "suggest": None}
    assert {"live": "pc", "pc_ready": True, "suggest": None} in [h[1] for h in hs]
    assert all(h[2] == ["phone-a"] for h in hs)


# ---------- edit 5d: the agent's desktop input must not look like you at the PC ----------

@pytest.mark.parametrize("action,marks", [("click", 1), ("type", 1), ("key", 1), ("screenshot", 0), ("bogus", 1)])
def test_desktop_route_marks_agent_input_synthetic(monkeypatch, action, marks):
    from relay import idle, main
    calls = []
    monkeypatch.setattr(idle, "note_synthetic", lambda *a: calls.append(1))
    monkeypatch.setattr(main, "_setup_guard", lambda r: None)

    async def body(r):
        return {"action": action, "args": []}
    monkeypatch.setattr(main, "_setup_json", body)

    async def do(a, args):
        if a == "bogus":
            raise ValueError("unknown action")
        return {"ok": True}
    w = types.SimpleNamespace(desktop=types.SimpleNamespace(do=do))
    req = types.SimpleNamespace(app={"wiring": w})
    r = asyncio.run(main.handle_desktop_do(req))
    assert len(calls) == marks and r.status in (200, 400)
    assert w._desktop_at > 0  # busy window for the Suggester too


def test_suggest_busy_while_speaking(tmp_path):
    w, _ = wiring(tmp_path)
    w.approvals = types.SimpleNamespace(pending={}, speaking=False)

    async def run():
        assert w._suggest_state()["busy"] is False
        w.approvals.speaking = True  # play() sets this for phone and PC replies
        assert w._suggest_state()["busy"] is True
    asyncio.run(run())
