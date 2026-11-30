"""P4a approval core: tiers, voice yes with echo guard, phone-signed yes, audit chain, kill switch, HTTP."""
import asyncio
import base64
import json

import pytest

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from relay import approvals as ap
from relay import main
from relay.config import Config, NetworkConfig
from relay.pairing import DeviceStore


def make(tmp_path):
    spoken, sent = [], []

    async def speak(t):
        spoken.append(t)

    async def send(m):
        sent.append(m)
        return True
    return ap.Approvals(tmp_path, speak, send, pc_name="pc"), spoken, sent


def phone_key():
    k = ec.generate_private_key(ec.SECP256R1())
    pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return k, base64.b64encode(pub).decode()


def sign(k, payload, decision="approve"):
    return base64.b64encode(k.sign(ap.signed_message(payload, decision), ec.ECDSA(hashes.SHA256()))).decode()


async def until(cond):
    for _ in range(200):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("timed out waiting")


def test_policy_defaults_floor_and_broken_file(tmp_path):
    p = tmp_path / "approvals.json"
    pol = ap.load_policy(p)
    assert ap.tier_of(pol, "web_fetch") == 0 and ap.tier_of(pol, "admin_install") == 2
    assert ap.tier_of(pol, "send_email") == 0 and ap.tier_of(pol, "send_message") == 0  # owner: optional setting
    assert ap.tier_of(pol, "never_heard_of") == 2
    ap.save_policy(p, {"change_tiers": 0, "send_email": 1})
    pol = ap.load_policy(p)
    assert ap.tier_of(pol, "change_tiers") == 3 and ap.tier_of(pol, "send_email") == 1  # floor holds
    for bad in ({"Bad Name": 1}, {"x": 9}, {"x": "1"}):
        try:
            ap.save_policy(p, bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    p.write_text("{oops", encoding="utf-8")
    assert ap.tier_of(ap.load_policy(p), "web_fetch") == 3  # fails closed


def test_audit_chain_detects_edits(tmp_path):
    a = ap.Audit(tmp_path / "audit.log")
    for i in range(3):
        a.write("x", n=i)
    assert ap.verify_chain(a.path) is None
    assert ap.Audit(a.path)._prev == a._prev  # reopening continues the chain
    lines = a.path.read_bytes().splitlines()
    lines[1] = lines[1].replace(b'"n": 1', b'"n": 7')
    a.path.write_bytes(b"\n".join(lines) + b"\n")
    assert ap.verify_chain(a.path) == 3  # the line after the edited one no longer matches


def test_auto_and_pc_only_tiers(tmp_path):
    async def run():
        a, spoken, sent = make(tmp_path)
        assert (await a.request("web_fetch", {"url": "x"}))["decision"] == "approved"
        r = await a.request("export_vault")
        assert r["decision"] == "denied" and r["tier_name"] == "pc"
        assert spoken == [] and sent == []
        events = [e["event"] for e in a.audit.tail(10)]
        assert events == ["requested", "decided"] * 2
    asyncio.run(run())


def test_voice_yes_needs_exact_word_and_echo_guard(tmp_path):
    async def run():
        a, spoken, _ = make(tmp_path)
        t = asyncio.create_task(a.request("install_user_app", {"to": "sam"}, "Draft a note to Sam"))
        await until(lambda: spoken)
        word = next(p.word for p in a.pending.values())
        assert f"yes {word}" in spoken[0]
        a.speaking = True
        assert not a.hearing()  # transcripts dropped while TTS plays
        a.speaking = False
        assert a.hearing()
        assert await a.on_voice("[voice] Yes.") is True  # yes without the word: asked again, not approved
        assert "word" in spoken[-1] and not t.done()
        assert await a.on_voice("[voice] tell me a joke") is False  # goes to the agent
        assert await a.on_voice(f"[voice] Yes, {word.title()}!") is True
        r = await t
        assert r["decision"] == "approved" and r["by"] == "voice" and word not in json.dumps(r)
        assert await a.on_voice(f"yes {word}") is False  # nothing waiting any more
    asyncio.run(run())


def test_voice_no_and_timeout(tmp_path):
    async def run():
        a, spoken, _ = make(tmp_path)
        t = asyncio.create_task(a.request("install_user_app"))
        await until(lambda: a.pending)
        assert await a.on_voice("[voice] no") is True
        assert (await t)["decision"] == "denied"
        r = await a.request("install_user_app", timeout_s=0.05)
        assert r["decision"] == "timeout" and not a.pending
    asyncio.run(run())


def test_phone_signed_yes(tmp_path):
    async def run():
        a, _, sent = make(tmp_path)
        k, pub = phone_key()
        await a.on_phone_message("dev1", json.dumps({"type": "approval_key", "key_id": "se1", "pub": pub}).encode())
        assert sent[-1] == {"type": "approval_key_ack", "v": 1, "key_id": "se1", "ok": True}
        other, pub2 = phone_key()
        await a.on_phone_message("dev1", json.dumps({"type": "approval_key", "key_id": "se2", "pub": pub2}).encode())
        assert sent[-1]["ok"] is False  # no silent key swap
        t = asyncio.create_task(a.request("admin_install", {"to": "sam@x.com", "subject": "Invoice"}, "Send invoice"))
        await until(lambda: any(m["type"] == "approval_request" for m in sent))
        card = sent[-1]
        payload = json.loads(card["payload"])
        assert payload["params"] == {"to": "sam@x.com", "subject": "Invoice"} and payload["action"] == "admin_install"
        resp = {"type": "approval_response", "id": card["id"], "decision": "approve", "key_id": "se1"}
        # wrong key, then a signature over different params: both refused, still waiting
        await a.on_phone_message("dev1", json.dumps({**resp, "sig": sign(other, card["payload"])}).encode())
        tampered = card["payload"].replace("sam@x.com", "eve@x.com")
        await a.on_phone_message("dev1", json.dumps({**resp, "sig": sign(k, tampered)}).encode())
        await a.on_phone_message("dev2", json.dumps({**resp, "sig": sign(k, card["payload"])}).encode())  # other phone
        await asyncio.sleep(0.01)
        assert not t.done()
        await a.on_phone_message("dev1", json.dumps({**resp, "sig": sign(k, card["payload"])}).encode())
        r = await t
        assert r["decision"] == "approved" and r["by"] == "phone:dev1:se1"
        assert sent[-1] == {"type": "approval_done", "v": 1, "id": card["id"], "decision": "approved"}
        assert sum(e["event"] == "signature_refused" for e in a.audit.tail(20)) == 3
        assert ap.verify_chain(a.audit.path) is None
    asyncio.run(run())


def test_phone_deny_needs_no_signature_and_resend(tmp_path):
    async def run():
        a, _, sent = make(tmp_path)
        t = asyncio.create_task(a.request("payment_under_cap", {"amount": "5"}))
        await until(lambda: sent)
        await a.resend()
        assert [m["type"] for m in sent] == ["approval_request", "approval_request"]
        await a.on_phone_message("dev1", json.dumps({"type": "approval_response", "id": sent[0]["id"],
                                                     "decision": "deny"}).encode())
        assert (await t)["decision"] == "denied"
    asyncio.run(run())


def test_kill_switch_denies_waiting_and_new(tmp_path):
    async def run():
        a, _, _ = make(tmp_path)
        t = asyncio.create_task(a.request("admin_install"))
        await until(lambda: a.pending)
        assert a.kill() == 1
        assert (await t)["by"] == "kill-switch"
        assert (await a.request("web_fetch"))["decision"] == "denied"  # even auto, while stopped
        a.resume()
        assert (await a.request("web_fetch"))["decision"] == "approved"
    asyncio.run(run())


def test_policy_change_is_logged_and_announced(tmp_path):
    async def run():
        a, spoken, _ = make(tmp_path)
        ap.save_policy(a.policy_path, {"admin_install": 0})  # e.g. an agent editing the file behind our back
        assert (await a.request("admin_install"))["decision"] == "approved"
        assert any("rules" in s for s in spoken)
        assert any(e["event"] == "policy_changed" and e["by"] == "file" for e in a.audit.tail(10))
        spoken.clear()
        await a.request("admin_install")
        assert spoken == []  # once per change
    asyncio.run(run())


class FakeAdapter:
    name = "fake"

    def __init__(self):
        self.got, self.stopped = [], 0

    async def deliver(self, text):
        self.got.append(text)
        return True

    async def stop(self):
        self.stopped += 1


class StoreShim:
    """P6 integration (i4): the old tests pair through `w.store`; the phones now live in the helper (a stub here),
    and the relay's own list (w.devices) follows it as the events task would."""

    def __init__(self, w, helper):
        self.w, self.h = w, helper

    def _sync(self):
        self.w.devices = self.h.call("status")["devices"]

    def new_pair_code(self, now=None):
        return self.h.dispatch("pair_code", {}, "admin")["code"]

    def redeem(self, code, name, now=None):
        try:
            r = self.h.dispatch("phone_pair", {"code": code, "device_name": name}, "web")
        except Exception:
            return None
        self._sync()
        return r["device_id"], r["secret"]

    def devices(self):
        return [{"device_id": d["device_id"], "device_name": d["name"], "paired_at": d["added"]}
                for d in self.h.call("status")["devices"]]

    def revoke(self, device_id):
        ok = device_id in self.h.devices
        self.h._do_revoke(device_id, "test")
        self._sync()
        return ok


def wiring(tmp_path):
    from helper_stub import HelperStub
    w = main.Wiring.__new__(main.Wiring)
    w.cfg, w.adapter = Config(home=tmp_path), FakeAdapter()
    w.helper, w.helper_mode, w.devices = HelperStub(), "inprocess", []
    w.store = StoreShim(w, w.helper)
    w.paused, w.phone_identity, w.room = False, None, None
    w.spoken = []

    async def speak(text, reply=False):
        w.spoken.append(text)
    w.relay = type("R", (), {"speak": staticmethod(speak), "phone_connected": True, "paused": False})()
    w.source = type("S", (), {"clear_queue": lambda self: None})()
    w.approvals = ap.Approvals(tmp_path, lambda t: speak(t, True), w._send_approval)
    return w


def packet(payload, identity, topic):
    return type("D", (), {"data": json.dumps(payload).encode(), "topic": topic,
                          "participant": type("P", (), {"identity": identity})()})()


def test_wiring_voice_answer_never_reaches_agent_and_stop_kills(tmp_path):
    async def run():
        w = wiring(tmp_path)
        t = asyncio.create_task(w.approvals.request("install_user_app"))
        await until(lambda: w.approvals.pending)
        word = next(p.word for p in w.approvals.pending.values())
        await w._deliver(f"[voice] yes {word}")
        assert (await t)["decision"] == "approved" and w.adapter.got == []
        t = asyncio.create_task(w.approvals.request("admin_install"))
        await until(lambda: w.approvals.pending)
        await w._deliver("[voice] stop stop stop")
        assert (await t)["by"] == "kill-switch" and w.paused
        w.resume_local()
        assert not w.paused and not w.approvals.halted
    asyncio.run(run())


def test_wiring_approval_topic_from_paired_phone_only(tmp_path):
    async def run():
        w = wiring(tmp_path)
        code = w.store.new_pair_code(1e12)
        dev, _ = w.store.redeem(code, "iPhone", 1e12)
        _, pub = phone_key()
        msg = {"type": "approval_key", "key_id": "se1", "pub": pub}
        await w._on_control(packet(msg, "phone-intruder", "approval"))
        assert not w.approvals.keys_path.exists()
        await w._on_control(packet(msg, f"phone-{dev}", "approval"))
        assert dev in json.loads(w.approvals.keys_path.read_text())
    asyncio.run(run())


def test_http_request_blocks_until_decided_and_is_guarded(tmp_path):
    async def run():
        w = wiring(tmp_path)
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        cfg = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        c.server.app["cfg"] = cfg
        try:
            r = await c.post("/approvals/request", json={"action": "web_search", "params": {"q": "x"}})
            assert (await r.json())["decision"] == "approved"
            assert (await c.post("/approvals/request", json={"action": "web_search"},
                                 headers={"Origin": "https://evil.example"})).status == 403
            assert (await c.post("/approvals/request", json={"action": "Bad Name"})).status == 400
            pending = asyncio.create_task(c.post("/approvals/request", json={"action": "admin_install"}))
            await until(lambda: w.approvals.pending)
            rid = next(iter(w.approvals.pending))
            assert (await (await c.post("/setup/approvals/deny", json={"id": rid})).json())["denied"]
            assert (await (await pending).json())["decision"] == "denied"
            r = await c.post("/setup/approvals", json={"actions": {"admin_install": 1}})
            assert r.status == 200 and ap.tier_of(ap.load_policy(w.approvals.policy_path), "admin_install") == 1
            assert (await c.post("/setup/stop", json={})).status == 200 and w.paused
            r = await c.post("/setup/stop", json={"resume": True})  # P6 (boss decision): no keyless owner resume
            assert r.status == 403 and "admin resume" in (await r.json())["error"] and w.paused
        finally:
            await c.close()
    asyncio.run(run())


def test_tier1_can_be_a_tap_on_the_phone_but_tier2_still_needs_the_signature(tmp_path):
    """O-0144: 'do you mean this?' = a Yes tap on the phone card (no Face ID) or the voice yes; tier 2 unchanged."""
    async def run():
        a, spoken, sent = make(tmp_path)
        t = asyncio.create_task(a.request("confirm_item", {"item": "Kleenex"}, "Is this the right item: Kleenex?"))
        await until(lambda: any(m["type"] == "approval_request" for m in sent))
        card = next(m for m in sent if m["type"] == "approval_request")
        assert json.loads(card["payload"])["tier"] == 1 and "yes" in spoken[-1].lower()  # voice still offered
        await a.on_phone_message("dev1", json.dumps({"type": "approval_response", "id": card["id"],
                                                     "decision": "approve"}).encode())
        r = await t
        assert r["decision"] == "approved" and r["by"] == "phone-tap:dev1"
        assert sent[-1] == {"type": "approval_done", "v": 1, "id": card["id"], "decision": "approved"}
        t = asyncio.create_task(a.request("admin_install"))  # tier 2: an unsigned tap is ignored
        await until(lambda: len([m for m in sent if m["type"] == "approval_request"]) == 2)
        rid = [m for m in sent if m["type"] == "approval_request"][-1]["id"]
        await a.on_phone_message("dev1", json.dumps({"type": "approval_response", "id": rid,
                                                     "decision": "approve"}).encode())
        await asyncio.sleep(0.05)
        assert not t.done()
        a.deny(rid)
        assert (await t)["decision"] == "denied"
    asyncio.run(run())


# ---------- P6 helper mode: the helper decides, the relay asks and forwards (relay/helper_api.py) ----------

def make_helper(tmp_path, key=True):
    from helper_stub import HelperStub
    h = HelperStub()
    dev, _ = h.pair_phone(key=key)
    spoken, sent = [], []

    async def speak(t):
        spoken.append(t)

    async def send(m):
        sent.append(m)
        return True
    return ap.Approvals(tmp_path, speak, send, pc_name="pc", helper=h), h, dev, spoken, sent


async def phone_answers(a, sent, dev, sig=None, decision="approve"):
    """The phone: waits for the card, then answers it over the data channel (as the relay forwards it)."""
    from helper_stub import fake_sig
    await until(lambda: any(m["type"] == "approval_request" for m in sent))
    card = next(m for m in sent if m["type"] == "approval_request")
    msg = {"type": "approval_response", "id": card["id"], "decision": decision, "key_id": "k1",
           "sig": sig if sig is not None else fake_sig(card["payload"])}
    await a.on_phone_message(dev, json.dumps(msg).encode())
    return card


def test_p6_helper_tier2_needs_the_helpers_signature_check(tmp_path):
    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)
        t = asyncio.create_task(a.request("payment", {"total": "1"}, "pay", timeout_s=0.5))
        card = await phone_answers(a, sent, dev, sig=base64.b64encode(b"forged").decode())  # a relay-made sig
        r = await t
        assert r["decision"] == "timeout" and r["id"] == card["id"]  # helper id, for approval_id
        assert h.approvals[card["id"]]["decision"] == "timeout" and not (tmp_path / "audit.log").exists()
        sent.clear()
        t = asyncio.create_task(a.request("payment", {"total": "1"}, "pay"))
        card = await phone_answers(a, sent, dev)
        r = await t
        assert r["decision"] == "approved" and r["by"].startswith(f"phone:{dev}")
        assert h.approvals[r["id"]]["verified"]  # usable as approved(payment) proof
    asyncio.run(run())


def test_p6_helper_voice_yes_is_tier1_only_and_unverified(tmp_path):
    async def run():
        a, h, dev, spoken, sent = make_helper(tmp_path)
        t = asyncio.create_task(a.request("confirm_item", {"item": "x"}, "right item?"))
        await until(lambda: a.pending)
        word = next(iter(a.pending.values())).word
        assert word in spoken[-1] and word not in json.dumps(h.calls)  # the word never leaves the relay
        assert await a.on_voice(f"yes {word}")
        r = await t
        assert r["decision"] == "approved" and not h.approvals[r["id"]]["verified"]
        assert ("approval_respond", {"id": r["id"], "decision": "approve", "via": "voice"}) in h.calls
        assert (await a.request("web_fetch"))["decision"] == "approved"  # tier 0: decided by the helper
        assert (await a.request("raise_caps"))["decision"] == "denied"
    asyncio.run(run())


def test_p6_helper_ignores_keys_through_the_relay_and_panel_deny_closes(tmp_path):
    async def run():
        a, h, dev, _, sent = make_helper(tmp_path, key=False)
        _, pub = phone_key()
        await a.on_phone_message(dev, json.dumps({"type": "approval_key", "key_id": "x", "pub": pub}).encode())
        assert not sent and not h.devices[dev]["key"] and not (tmp_path / "approval_keys.json").exists()
        t = asyncio.create_task(a.request("payment", {}, "pay"))
        await until(lambda: a.pending)
        rid = next(iter(a.pending))
        assert a.deny(rid)
        assert (await t)["decision"] == "denied" and h.approvals[rid]["decision"] == "denied"
        assert a.state_store is None and a.view()["file"] == "(safety helper)"
    asyncio.run(run())


def test_p6_helper_stop_is_the_helpers_and_resume_needs_proof(tmp_path):
    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)
        t = asyncio.create_task(a.request("payment", {}, "pay"))
        await until(lambda: a.pending)
        a.kill("test")
        assert h.stopped and (await t)["decision"] == "denied"
        assert (await a.request("send_email"))["by"] == "kill-switch"  # refused by the helper's flag
        from relay.helper_api import HelperError
        a.halted = False  # a hostile relay flips its own cache: the helper still refuses
        assert (await a.request("send_email"))["by"] == "kill-switch"
        a.resume()  # no proof: follows the helper, still stopped
        assert a.halted
        with pytest.raises(HelperError):
            a.resume("made-up")
        a.resume(h.proof("resume_agent"))
        assert not a.halted and not h.stopped
        a.on_event({"kind": "stopped"})  # e.g. the phone's own POST /stop, seen by the events task
        assert a.halted
    asyncio.run(run())


def test_p6_helper_lowering_tiers_signs_exactly_the_new_tiers(tmp_path):
    async def run():
        from relay.helper_api import actions_sha256
        a, h, dev, _, sent = make_helper(tmp_path)
        full = dict(ap.DEFAULT_ACTIONS)  # the panel sends the whole table
        assert (await a.save({**full, "send_email": 2}))["actions"]["send_email"] == 2  # raising: no ask
        assert not sent
        t = asyncio.create_task(a.save({**full, "send_email": 0}))
        card = await phone_answers(a, sent, dev)
        assert json.loads(card["payload"])["params"] == {"diff_sha256": actions_sha256({**full, "send_email": 0})}
        assert (await t)["actions"]["send_email"] == 0
        sent.clear()
        t = asyncio.create_task(a.save({**full, "send_email": 0, "read_files": 1, "web_fetch": 0, "draft_email": 0, "open_app": 0,
                                         "web_search": 0, "confirm_item": 0}))
        await phone_answers(a, sent, dev, decision="deny")
        with pytest.raises(ValueError):
            await t
        assert h.policy["actions"]["send_email"] == 0
    asyncio.run(run())
