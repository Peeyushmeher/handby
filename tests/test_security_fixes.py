"""O-0138 security review fixes: each must-fix / should-fix repro from .boss/al-reviewer-sec.md as a test."""
import asyncio

import pytest
import json
import time

from aiohttp.test_utils import TestClient, TestServer

from relay import approvals as ap
from relay import main
from relay.config import Config, NetworkConfig
from test_approvals import phone_key, sign, until, wiring


async def client(tmp_path, w):
    cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
    server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
    c = TestClient(server)
    await c.start_server()
    c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
    return c


def paired_with_key(w, sent):
    """The real phone: paired, and its Secure Enclave key registered."""
    code = w.store.new_pair_code(time.time())
    dev, _secret = w.store.redeem(code, "Real iPhone", time.time())

    async def send(m):
        sent.append(m)
        return True
    w.approvals.send = send
    k, pub = phone_key()
    return dev, k, pub


# ---------- M1: a local process can pair a fake phone and forge every Face ID approval ----------

@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the relay-side guard is in test_main::test_pair_code_route_loopback_only; the proof rule in test_helper_core")
def test_m1_pair_code_needs_the_guard(tmp_path):
    async def run():
        w = wiring(tmp_path)
        c = await client(tmp_path, w)
        try:
            assert (await c.post("/pair-code", json={}, headers={"Origin": "https://evil.example"})).status == 403
            assert (await c.post("/pair-code", json={}, headers={"Host": "evil.example"})).status == 403
            r = await c.post("/pair-code", json={})  # no phone yet: first pairing works as before
            assert r.status == 200 and (await r.json())["code"]
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by test_p6_wiring::test_new_pairing_while_paired_needs_face_id (real Core, forged sig refused)")
def test_m1_new_pairing_while_a_phone_is_paired_needs_its_face_id(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k, pub = paired_with_key(w, sent)
        await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_key", "key_id": "k1", "pub": pub}).encode())
        c = await client(tmp_path, w)
        try:
            # the reviewer's PoC step 1: a local process asks for a pair code -> now it waits for the real phone
            job = asyncio.create_task(c.post("/pair-code", json={}))
            await until(lambda: any(m["type"] == "approval_request" for m in sent))
            card = next(m for m in sent if m["type"] == "approval_request")
            assert json.loads(card["payload"])["action"] == "pair_new_device"
            await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                                "decision": "deny"}).encode())
            r = await job
            assert r.status == 403 and "code" not in await r.json()
            assert [d["device_id"] for d in w.store.devices()] == [dev]  # the real phone is still paired
            # the same through the panel's QR
            job = asyncio.create_task(c.post("/setup/pair", json={}))
            await until(lambda: len([m for m in sent if m["type"] == "approval_request"]) == 2)
            card = [m for m in sent if m["type"] == "approval_request"][-1]
            await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                                "decision": "approve", "key_id": "k1",
                                                                "sig": sign(k, card["payload"])}).encode())
            r = await job
            assert r.status == 200 and "<svg" in (await r.json())["svg"]
        finally:
            await c.close()
    asyncio.run(run())


def test_m1_floor_pair_new_device_is_face_id():
    pol = {"v": 1, "unknown_tier": 0, "actions": {"pair_new_device": 0}}
    assert ap.tier_of(pol, "pair_new_device") == 2


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the helper audits device_revoked (test_helper_core); the relay's notice: test_main::test_revoke_route_cuts_off_phone_now")
def test_m1_removing_a_phone_is_announced_and_audited(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "REMOVE_WAIT_S", 0.2)  # final B5: a keyless phone is asked too (24 h in real life)
    monkeypatch.setattr(main, "REMOVE_ASK_S", 0.05)
    monkeypatch.setattr(main, "REMOVE_EVERY_S", 0.05)

    async def run():
        w, sent = wiring(tmp_path), []
        dev, _, _ = paired_with_key(w, sent)
        cut = []

        async def cut_off(identity):
            cut.append(identity)
        w.cut_off = cut_off
        c = await client(tmp_path, w)
        try:
            r = await c.post("/setup/revoke", json={"device_id": dev})
            assert r.status == 202
            await until(lambda: cut)
            assert cut == [f"phone-{dev}"]
            assert any("removed" in s for s in w.spoken)  # said on the phone before it is cut off
            assert any(e["event"] == "device_revoked" for e in w.approvals.audit.tail(10))
        finally:
            await c.close()
    asyncio.run(run())


# ---------- M2: the agent undoing its own Stop, lowering tiers, editing state files silently ----------

async def _registered(w, sent):
    dev, k, pub = paired_with_key(w, sent)
    await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_key", "key_id": "k1", "pub": pub}).encode())
    return dev, k


async def _answer(w, sent, dev, k, n, approve):
    await until(lambda: len([m for m in sent if m["type"] == "approval_request"]) == n)
    card = [m for m in sent if m["type"] == "approval_request"][-1]
    msg = {"type": "approval_response", "id": card["id"], "decision": "approve" if approve else "deny"}
    if approve:
        msg.update(key_id="k1", sig=sign(k, card["payload"]))
    await w.approvals.on_phone_message(dev, json.dumps(msg).encode())
    return json.loads(card["payload"])


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by test_p6_wiring::test_resume_from_the_panel_needs_the_phones_signature")
def test_m2_panel_resume_needs_face_id_while_stopped(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        c = await client(tmp_path, w)
        try:
            assert (await c.post("/setup/stop", json={})).status == 200 and w.paused
            # the reviewer's PoC step 5: POST /setup/stop {"resume": true} with no Origin
            job = asyncio.create_task(c.post("/setup/stop", json={"resume": True}))
            card = await _answer(w, sent, dev, k, 1, approve=False)
            assert card["action"] == "resume_agent"
            r = await job
            assert r.status == 403 and w.paused and w.approvals.halted  # still stopped
            job = asyncio.create_task(c.post("/setup/stop", json={"resume": True}))
            await _answer(w, sent, dev, k, 2, approve=True)
            assert (await job).status == 200 and not w.paused and not w.approvals.halted
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by test_approvals::test_p6_* (save signs the diff) + test_helper_core policy_set")
def test_m2_lowering_tiers_needs_face_id_raising_does_not(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        c = await client(tmp_path, w)
        try:
            r = await c.post("/setup/approvals", json={"actions": {"admin_install": 3}})  # raising: free
            assert r.status == 200 and ap.tier_of(ap.load_policy(w.approvals.policy_path), "admin_install") == 3
            # the reviewer's PoC step 6: set admin_install etc. to 0
            job = asyncio.create_task(c.post("/setup/approvals", json={"actions": {"admin_install": 0,
                                                                                   "otp_autofill": 0}}))
            card = await _answer(w, sent, dev, k, 1, approve=False)
            assert card["action"] == "lower_approval_tiers" and "admin_install" in card["params"]["actions"]
            assert (await job).status == 403
            assert ap.tier_of(ap.load_policy(w.approvals.policy_path), "admin_install") == 3  # unchanged
        finally:
            await c.close()
    asyncio.run(run())


def test_m2_state_files_changed_outside_the_relay_are_announced(tmp_path):
    from relay import desktop as dk
    from relay.tls import write_private

    async def run():
        w = wiring(tmp_path)
        d = dk.Desktop(tmp_path, w.approvals, runner=lambda a: "", platform="darwin")
        w.approvals.watch_state()
        d._save(enabled=False)  # the relay's own write: no notice
        await w.approvals.check_state()
        assert not any("changed" in s for s in w.spoken)
        (tmp_path / "desktop.json").write_text('{"enabled": true}\n', encoding="utf-8")  # an agent editing it
        await w.approvals.check_state()
        assert any("computer control" in s and "changed" in s for s in w.spoken)
        assert any(e["event"] == "state_changed" and e["what"] == "computer control"
                   for e in w.approvals.audit.tail(10))
        n = len(w.spoken)
        await w.approvals.check_state()
        assert len(w.spoken) == n  # once per change
        write_private(tmp_path / "approval_keys.json", b"{}")  # own write through the helper: quiet
        await w.approvals.check_state()
        assert len(w.spoken) == n
    asyncio.run(run())


# ---------- M4: LAN mode's plain ws signalling, replayable token ----------

def test_m4_lan_is_labelled_trusted_home_wifi_only(tmp_path):
    from relay import setup
    from relay.helper_api import LAN_PHONE_TOKEN_TTL_S
    cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
    st = setup.status(cfg, [], None, False)
    assert "trusted" in st["network"][1].lower() and "tailscale" in st["network"][1].lower()
    assert LAN_PHONE_TOKEN_TTL_S <= 120  # P6: the helper mints phone tokens now


# ---------- M5: docs/privacy.md must match what ships ----------

def test_m5_privacy_doc_covers_what_ships():
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "docs" / "privacy.md").read_text(encoding="utf-8")
    low = doc.lower()
    for must in ("calls service", "cloudflare", "twilio", "screens/", "24 hours", "skills/", "until you delete",
                 "inbox", "outbox", "feedback", "keychain", "credential manager", "audit.log", "testflight"):
        assert must in low, must
    assert "no server run by the developer" not in low  # the managed calls service is one, when you use it
    assert "pending" not in [ln for ln in doc.splitlines() if ln.startswith("| Screenshots")][0].lower()


def test_m5_desktop_screenshots_are_deleted_after_24_hours(tmp_path):
    import os
    from relay import desktop as dk
    from test_approvals import make
    a = make(tmp_path)[0]
    d = dk.Desktop(tmp_path, a, runner=lambda argv: "1440\n" if "frame" in argv[-1] else "", platform="darwin")
    d.approvals.state_store.set("desktop_enabled", "1")
    shots = tmp_path / "screens"
    shots.mkdir()
    old, new = shots / "screen-1.png", shots / "screen-2.png"
    old.write_bytes(b"x")
    new.write_bytes(b"y")
    os.utime(old, (time.time() - 25 * 3600,) * 2)
    asyncio.run(d.do("screenshot", []))
    assert not old.exists() and new.exists()


# ---------- S1: speak-port routes without the Host/Origin guard (drive-by CSRF, DNS rebinding) ----------

def test_s1_every_local_route_refuses_other_sites(tmp_path):
    async def run():
        w = wiring(tmp_path)
        c = await client(tmp_path, w)
        try:
            for route, body in (("/speak", {"text": "hi"}), ("/show", {"path": "x.png"}), ("/status", {"state": "idle"}),
                                ("/revoke", {"device_id": "x"}), ("/pair-code", {})):
                for h in ({"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Origin": "null"}):
                    r = await c.post(route, json=body, headers=h)
                    assert r.status == 403, (route, h, r.status)
            assert w.spoken == []  # the reviewer's PoC step 8: the phone said "hi"
        finally:
            await c.close()
    asyncio.run(run())


# ---------- S6: tier-1 voice yes: unlimited guesses over 48 words ----------

def test_s6_a_wrong_word_denies_no_walking_the_list(tmp_path):
    from test_approvals import make

    async def run():
        a, spoken, _ = make(tmp_path)
        t = asyncio.create_task(a.request("install_user_app", {}, "Install an app"))
        await until(lambda: spoken)
        word = next(p.word for p in a.pending.values())
        wrong = next(x for x in ap.WORDS if x != word)
        assert await a.on_voice("[voice] yes") is True and not t.done()  # no word yet: one reminder, not a guess
        assert await a.on_voice(f"[voice] yes {wrong}") is True  # the reviewer's PoC C: walk the list
        r = await t
        assert r["decision"] == "denied" and "wrong word" in r["reason"]
    asyncio.run(run())


# ---------- S11: ~/.handby is not private ----------

def test_s11_home_is_locked_to_the_user_at_init_and_up(tmp_path, monkeypatch):
    from relay import config as rc
    modes = []
    monkeypatch.setattr(rc, "_POSIX", True)  # Windows can't fake os.name: pathlib follows it
    monkeypatch.setattr(rc.os, "chmod", lambda p, m: modes.append((str(p), m)))
    rc.save_config(Config(home=tmp_path), tmp_path / "config.json")  # what init does
    assert (str(tmp_path), 0o700) in modes
    modes.clear()
    rc.lock_home(tmp_path)  # what up does
    assert modes == [(str(tmp_path), 0o700)]
    import importlib.util
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "bin" / "handby.py").read_text(encoding="utf-8")
    up = src[src.index("def cmd_up(a)"):src.index("def cmd_up(a)") + 400]
    assert "lock_home(cfg.home)" in up


# ---------- re-test (al-reviewer-sec-2) ----------

def test_f2_swapping_the_key_file_cannot_forge_an_approval(tmp_path):
    """h_swap_restore.py: overwrite the paired device's pub with the attacker's, sign, restore within 15 s."""
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        real = (tmp_path / "approval_keys.json").read_bytes()
        evil, evil_pub = phone_key()
        keys = json.loads(real)
        keys[dev]["pub"] = evil_pub
        (tmp_path / "approval_keys.json").write_text(json.dumps(keys), encoding="utf-8")  # the agent's edit
        job = asyncio.create_task(w.approvals.request("money_transfer", {"to": "x", "amount": "900"}, "Send 900"))
        await until(lambda: any(m["type"] == "approval_request" for m in sent))
        card = [m for m in sent if m["type"] == "approval_request"][-1]
        await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                            "decision": "approve", "key_id": "k1",
                                                            "sig": sign(evil, card["payload"])}).encode())
        (tmp_path / "approval_keys.json").write_bytes(real)  # restored before the 15 s check
        await asyncio.sleep(0.05)
        assert not job.done()  # the forged signature is refused: the relay trusts only the key it registered
        assert any(e["event"] == "signature_refused" for e in w.approvals.audit.tail(10))
        w.approvals.deny(card["id"])
        assert (await job)["decision"] == "denied"
        # and the genuine key still works
        job = asyncio.create_task(w.approvals.request("money_transfer", {}, "Send 1"))
        await until(lambda: len([m for m in sent if m["type"] == "approval_request"]) == 2)
        card = [m for m in sent if m["type"] == "approval_request"][-1]
        await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                            "decision": "approve", "key_id": "k1",
                                                            "sig": sign(k, card["payload"])}).encode())
        assert (await job)["decision"] == "approved"
    asyncio.run(run())


def test_f2_a_key_file_edited_while_the_relay_was_down_is_not_trusted_and_is_announced(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        w.approvals.watch_state()
        await w.approvals.check_state()  # baseline saved
        evil, evil_pub = phone_key()
        keys = json.loads((tmp_path / "approval_keys.json").read_text(encoding="utf-8"))
        keys[dev]["pub"] = evil_pub
        (tmp_path / "approval_keys.json").write_text(json.dumps(keys), encoding="utf-8")
        # the relay restarts
        a2 = ap.Approvals(tmp_path, w.approvals.speak, w.approvals.send, pc_name="pc")
        a2.watch_state()
        changed = await a2.check_state()
        assert "the phone's approval key" in changed  # announced at start (the baseline was saved)
        assert a2.trusted_keys()[dev]["pub"] != evil_pub  # final B4: the real key, from the OS store
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by Stop lives in the helper: test_main::test_restore_stop_reads_the_helper_and_fails_closed, test_helper_core restart")
def test_f3_stop_survives_a_restart_and_restart_is_refused_while_stopped(tmp_path):
    """e_retest.py M2-a: stop, then a fresh relay -> halted was False."""
    async def run():
        w, sent = wiring(tmp_path), []
        await _registered(w, sent)
        c = await client(tmp_path, w)
        try:
            await c.post("/setup/stop", json={})
            assert (tmp_path / "stopped").exists()
            r = await c.post("/setup/restart", json={})
            assert r.status == 403 and "resume" in (await r.json())["error"]
        finally:
            await c.close()
        w2 = wiring(tmp_path)  # what a restart (or a killed relay + up) gives
        w2.restore_stop()
        assert w2.paused and w2.approvals.halted
        assert (await w2.approvals.request("admin_install"))["decision"] == "denied"
        w2.resume_agent()  # the phone's Resume
        assert not (tmp_path / "stopped").exists() and not w2.approvals.halted
    asyncio.run(run())


def test_f3_computer_control_switched_on_while_the_relay_was_down_is_announced(tmp_path):
    """e_retest.py M2-c: desktop.json {"enabled": true} written while down -> check_state returned []."""
    async def run():
        w = wiring(tmp_path)
        w.approvals.watch_state()
        await w.approvals.check_state()  # the running relay saved its baseline
        (tmp_path / "desktop.json").write_text('{"enabled": true}\n', encoding="utf-8")  # relay down: edited
        w2 = wiring(tmp_path)
        w2.approvals.watch_state()
        assert "computer control" in await w2.approvals.check_state()
        assert any("computer control" in s for s in w2.spoken)
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by there is no Stop file in the user's home any more (helper state)")
def test_f3_deleting_the_stop_file_while_down_is_announced(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        await _registered(w, sent)
        w.approvals.watch_state()
        await w.stop()
        await w.approvals.check_state()
        assert not any("Stop" in s and "changed" in s for s in w.spoken)  # own write: quiet
        (tmp_path / "stopped").unlink()  # relay down: someone resumes by deleting the file
        w2 = wiring(tmp_path)
        w2.approvals.watch_state()
        assert "Stop" in await w2.approvals.check_state()
        w2.resume_agent()  # a real resume later updates the baseline: no false alarm
        assert await w2.approvals.check_state() == []
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the 24 h timer is the helper's, restart-proof: test_helper_core")
def test_f1_revoke_then_pair_needs_the_phone_or_a_10_minute_wait(tmp_path, monkeypatch):
    """e_retest.py M1-b: POST /revoke real -> 200, then /pair-code in 0.01 s -> rogue phone."""
    monkeypatch.setattr(main, "REMOVE_WAIT_S", 0.4)  # 24 hours in real life (re-test 3 G3)
    monkeypatch.setattr(main, "REMOVE_ASK_S", 0.05)  # each card stays up 10 minutes
    monkeypatch.setattr(main, "REMOVE_EVERY_S", 0.1)  # asked again every hour

    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        cut = []

        async def cut_off(identity):
            cut.append(identity)
        w.cut_off = cut_off
        c = await client(tmp_path, w)
        try:
            r = await c.post("/revoke", json={"device_id": dev})  # the attacker's first step
            body = await r.json()
            assert r.status == 202 and body["pending"] and not body["revoked"] and "24 hours" in body["message"]
            assert [d["device_id"] for d in w.store.devices()] == [dev]  # still paired
            card = await _answer(w, sent, dev, k, 1, approve=False)  # the real phone says no
            assert card["action"] == "remove_phone"
            await asyncio.sleep(0.05)
            assert [d["device_id"] for d in w.store.devices()] == [dev] and cut == []
            # a lost phone: nobody answers -> removed after the wait (then pairing is open again)
            r = await c.post("/setup/revoke", json={"device_id": dev})
            assert r.status == 202
            await asyncio.sleep(0.25)
            assert not cut  # not before the long wait is over
            asks = len([m for m in sent if m["type"] == "approval_request"])
            await until(lambda: cut)
            assert asks >= 3  # asked again and again while waiting
            assert w.store.devices() == [] and any(e["event"] == "device_revoked" and "no answer" in e.get("why", "")
                                                   for e in w.approvals.audit.tail(20))
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by revoke with approved(remove_phone): test_helper_core; relay ask loop in main._revoke")
def test_f1_the_phone_itself_can_approve_its_removal_at_once(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        cut = []

        async def cut_off(identity):
            cut.append(identity)
        w.cut_off = cut_off
        c = await client(tmp_path, w)
        try:
            await c.post("/setup/revoke", json={"device_id": dev})
            await _answer(w, sent, dev, k, 1, approve=True)
            await until(lambda: cut)
            assert w.store.devices() == []
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the message is main._pair_code's 403 (test_main::test_pair_code_route_loopback_only)")
def test_f1_a_new_phone_while_one_is_paired_says_how_to_remove_a_lost_one(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        c = await client(tmp_path, w)
        try:
            job = asyncio.create_task(c.post("/pair-code", json={}))
            await _answer(w, sent, dev, k, 1, approve=False)
            r = await job
            assert r.status == 403 and "remove" in (await r.json())["error"].lower()
        finally:
            await c.close()
    asyncio.run(run())


def test_f5_old_screenshots_go_even_without_new_ones(tmp_path):
    import os
    from relay import desktop as dk
    from test_approvals import make
    shots = tmp_path / "screens"
    shots.mkdir()
    old = shots / "screen-1.png"
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 25 * 3600,) * 2)
    dk.Desktop(tmp_path, make(tmp_path)[0], runner=lambda a: "", platform="darwin")  # relay start
    assert not old.exists()
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 25 * 3600,) * 2)
    dk.prune_screens(tmp_path)  # what the 15 s watch loop calls
    assert not old.exists()


def test_f4_init_warns_where_lan_is_chosen():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "bin" / "handby.py").read_text(encoding="utf-8")
    assert "trusted home network only" in src and "10-min tokens" not in src


def test_f6_privacy_doc_says_most_and_covers_incoming_calls():
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "docs" / "privacy.md").read_text(encoding="utf-8").lower()
    assert "most password and card screens" in doc and "incoming calls" in doc
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8").lower()
    assert "any change to those files made outside handby is spoken" not in readme


def test_f7_a_card_that_could_not_be_deleted_is_reported_and_its_record_kept(tmp_path):
    from relay import card

    class Locked:
        def delete_password(self, service, user):
            raise RuntimeError("KeyringLocked")  # a locked keychain, or Deny on the Mac prompt
    (tmp_path / "cards.json").write_text('[{"last4": "4242", "exp": "12/30"}]', encoding="utf-8")
    deleted, failed = card.forget_all(tmp_path, store=Locked())
    assert (deleted, failed) == (0, 1) and (tmp_path / "cards.json").exists()

    class Gone:
        def delete_password(self, service, user):
            import keyring.errors
            raise keyring.errors.PasswordDeleteError("not found")

        def get_password(self, service, user):
            return None
    assert card.forget_all(tmp_path, store=Gone()) == (1, 0) and not (tmp_path / "cards.json").exists()


# ---------- S4: a revoked phone stays in the room; anyone in the room hears the relay ----------

@pytest.mark.skip(reason="P6: moved to the safety helper; covered by test_main::test_revoke_route_cuts_off_phone_now (kicks via the helper)")
def test_s4_revoke_kicks_the_phone_out_of_the_room_now(tmp_path):
    async def run():
        w = wiring(tmp_path)
        kicked = []

        async def kick(identity):
            kicked.append(identity)
        w.kick = kick
        w.stt_task = None
        w.phone_identity = "phone-other"  # the revoked phone needn't be the one talking now
        await w.cut_off("phone-abc")
        assert kicked == ["phone-abc"]
    asyncio.run(run())


def test_s4_only_the_paired_phone_may_hear_the_relay(tmp_path):
    w = wiring(tmp_path)
    perms = []

    class LP:
        def set_track_subscription_permissions(self, *, allow_all_participants, participant_permissions=None):
            perms.append((allow_all_participants, [p.participant_identity for p in participant_permissions or []]))
    w.room = type("R", (), {"local_participant": LP()})()
    w.limit_subscribers("phone-abc")
    assert perms == [(False, ["phone-abc"])]
    w.limit_subscribers(None)
    assert perms[-1] == (False, [])


# ---------- re-test 3 (al-reviewer-sec-3) ----------

@pytest.mark.skip(reason="P6: moved to the safety helper; covered by keys live in the helper: a broken state.json fails closed (test_helper_core)")
def test_g2_a_corrupt_key_file_fails_closed(tmp_path):
    """j_live.py part C: '{}' into approval_keys.json, relay restarts while stopped -> panel resume 200, /pair-code 200."""
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        w.approvals.watch_state()
        await w.stop()
        (tmp_path / "approval_keys.json").write_text("{}", encoding="utf-8")  # the agent, relay down
        w2, sent2 = wiring(tmp_path), []

        async def send(m):
            sent2.append(m)
            return True
        w2.approvals.send = send
        w2.restore_stop()
        assert dev in w2.approvals.trusted_keys() and w2.approvals.has_phone_key([dev])  # final B4: from the OS store
        c = await client(tmp_path, w2)
        try:
            assert (await c.post("/pair-code", json={})).status == 403  # stopped: no new phone at all
            job = asyncio.create_task(c.post("/setup/stop", json={"resume": True}))
            await until(lambda: any(m["type"] == "approval_request" for m in sent2))
            await asyncio.sleep(0.05)
            assert not job.done() and w2.approvals.halted  # asks Face ID, doesn't open
            # the real phone connects again: registers its key (TOFU on the untrusted file), then approves
            await w2.approvals.on_phone_message(dev, json.dumps({"type": "approval_key", "key_id": "k1",
                                                                 "pub": w.approvals._trusted[dev]["pub"]}).encode())
            card = [m for m in sent2 if m["type"] == "approval_request"][0]
            await w2.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                                 "decision": "approve", "key_id": "k1",
                                                                 "sig": sign(k, card["payload"])}).encode())
            assert (await job).status == 200 and not w2.approvals.halted
            job2 = asyncio.create_task(c.post("/pair-code", json={}))  # running again: a new phone still asks
            await until(lambda: len([m for m in sent2 if m["type"] == "approval_request"]) == 2)
            assert not job2.done()
            w2.approvals.deny([m for m in sent2 if m["type"] == "approval_request"][1]["id"])
            assert (await job2).status == 403
        finally:
            await c.close()
    asyncio.run(run())


def test_g4_a_denied_delete_on_macos_is_not_counted_as_deleted(tmp_path):
    """keyring's macOS backend wraps every error (Deny, locked) in PasswordDeleteError: check it's really gone."""
    import keyring.errors
    from relay import card

    class MacDenied:
        def delete_password(self, service, user):
            raise keyring.errors.PasswordDeleteError("KeychainDenied(-128)")

        def get_password(self, service, user):
            return '{"number": "4242424242424242"}'  # still there
    (tmp_path / "cards.json").write_text('[{"last4": "4242", "exp": "12/30"}]', encoding="utf-8")
    assert card.forget_all(tmp_path, store=MacDenied()) == (0, 1) and (tmp_path / "cards.json").exists()

    class MacGone(MacDenied):
        def get_password(self, service, user):
            return None
    assert card.forget_all(tmp_path, store=MacGone()) == (1, 0)


def _down_and_tamper(tmp_path, rogue_pub, dev, also):
    """i_restart_forge.py: the relay is down; the agent edits every file it can."""
    keys = json.loads((tmp_path / "approval_keys.json").read_text(encoding="utf-8"))
    keys[dev]["pub"] = rogue_pub
    (tmp_path / "approval_keys.json").write_text(json.dumps(keys), encoding="utf-8")
    (tmp_path / "desktop.json").write_text('{"enabled": true}\n', encoding="utf-8")
    (tmp_path / "stopped").unlink(missing_ok=True)
    if also == "forge":  # rewrite the old baseline file to match
        (tmp_path / "state_hashes.json").write_text(json.dumps(
            {n: ap._file_hash(tmp_path / n) for n in ap.WATCHED}), encoding="utf-8")
    elif also == "delete":
        (tmp_path / "state_hashes.json").unlink(missing_ok=True)


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the OS-store baseline is gone in helper mode (state_store None); files moved to the helper")
@pytest.mark.parametrize("also", ["forge", "delete"])
def test_g1_baseline_and_stop_in_the_os_store_survive_file_edits(tmp_path, also):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        w.approvals.watch_state()
        await w.stop()
        await w.approvals.check_state()
        rogue, rogue_pub = phone_key()
        _down_and_tamper(tmp_path, rogue_pub, dev, also)
        w2 = wiring(tmp_path)
        w2.restore_stop()
        assert w2.approvals.halted and w2.paused  # Stop kept (the OS store says so)
        w2.approvals.watch_state()
        changed = await w2.approvals.check_state()
        assert "the phone's approval key" in changed and "computer control" in changed
        assert w2.approvals.trusted_keys()[dev]["pub"] != rogue_pub  # final B4: keys come from the OS store
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the OS-store baseline is gone in helper mode")
def test_g1_a_deleted_os_store_entry_fails_closed(tmp_path):
    """The same user can delete the keychain item too: then the relay starts stopped, distrusts keys, and says so."""
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        w.approvals.watch_state()
        await w.approvals.check_state()
        ap.StateStore(tmp_path).clear()  # the agent removes the saved state from the OS store
        w2 = wiring(tmp_path)
        w2.restore_stop()
        assert w2.approvals.halted and w2.approvals.keys_untrusted
        w2.approvals.watch_state()
        assert "the saved state" in await w2.approvals.check_state()
        assert any("saved state" in s for s in w2.spoken)
    asyncio.run(run())


def test_g5_docs_name_what_is_not_covered_and_g7_installers_warn():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    doc = (root / "docs" / "approvals.md").read_text(encoding="utf-8")
    assert "not covered (P6)" in doc and "can undo Stop and change keys" in doc
    assert "a restart doesn't undo it" in doc  # still true for a plain restart, now qualified by the bullet above
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "A determined hijacked agent can still get round all of it" in readme
    for f in ("install.ps1", "install.sh"):
        assert "trusted home network only" in (root / f).read_text(encoding="utf-8"), f


def test_s4_the_app_trusts_exactly_the_relays_room_identity():
    """The iPhone app accepts data only from `relay` (fromRelay in VoiceSession.swift): it must be the relay's id."""
    from pathlib import Path
    swift = (Path(__file__).resolve().parents[1] / "ios" / "BossVoice" / "VoiceSession.swift").read_text(encoding="utf-8")
    assert f'func fromRelay(_ identity: String?) -> Bool {{ identity == "{main.RELAY_ID}" }}' in swift
    assert swift.count("guard fromRelay(") == 3  # show files, reply text, data (cards, status)


# ---------- final review (al-reviewer-sec-4) ----------

def test_a1_no_real_github_account_in_the_one_liners_and_it_fails_loudly(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for f in ("get.sh", "get.ps1", "README.md"):
        assert "github.com/OWNER" not in (root / f).read_text(encoding="utf-8"), f
    import re
    sh = (root / "get.sh").read_text(encoding="utf-8")
    repo = re.search(r'^REPO="([^"]*)"', sh, re.M).group(1)
    # the source keeps the placeholder; the public tree / release has it filled with a real owner/repo
    assert repo == "__HANDBY_RELEASE_REPO__" or re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo), repo
    assert repo.split("/")[0] != "OWNER"
    bash = shutil.which("bash")
    if bash and repo.startswith("__"):  # with the placeholder still in, get.sh stops before contacting anything
        r = subprocess.run([bash, str(root / "get.sh")], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
        assert r.returncode != 0 and "release location" in r.stderr


def test_a1_export_refuses_the_owner_placeholder_and_release_fills_the_repo(tmp_path):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    if (root / "scripts" / "export_public.py").exists():  # the dev tree only; the public export leaves it out
        spec = importlib.util.spec_from_file_location("exp", root / "scripts" / "export_public.py")
        exp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exp)
        assert exp.forbidden_placeholder("curl https://github.com/OWNER/handby/releases") is not None
        assert exp.forbidden_placeholder("https://github.com/__HANDBY_RELEASE_REPO__/releases") is None
    spec = importlib.util.spec_from_file_location("rel", root / "scripts" / "build_release.py")
    rel = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rel)
    assert rel.fill_repo("x https://github.com/__HANDBY_RELEASE_REPO__/releases y", "example-owner/handby") == \
        "x https://github.com/example-owner/handby/releases y"
    import pytest
    with pytest.raises(ValueError):
        rel.fill_repo("x", "not a repo")


def test_a2_every_local_route_needs_the_install_token(tmp_path, monkeypatch):
    """probe1.py: POST /pair-code from any local process -> 200 with a code. Now: 401 without the token."""
    from relay import config as rc
    monkeypatch.setattr(main, "LOCAL_TOKEN_REQUIRED", True)

    async def run():
        w = wiring(tmp_path)
        w.approvals = ap.Approvals(tmp_path, w.approvals.speak, w._send_approval, helper=w.helper)  # P6 helper mode
        c = await client(tmp_path, w)
        token = rc.local_token(tmp_path)
        good = {"X-Handby-Token": token}
        try:
            for method, route in (("POST", "/pair-code"), ("GET", "/setup/status"), ("POST", "/speak"),
                                  ("POST", "/desktop/do"), ("POST", "/setup/key"), ("POST", "/learn")):
                r = await c.request(method, route, json={"text": "hi"})
                assert r.status == 401, route
                r = await c.request(method, route, json={"text": "hi"}, headers={"X-Handby-Token": "wrong"})
                assert r.status == 401, route
            assert (await c.post("/pair-code", json={}, headers=good)).status == 200
            assert (await c.post("/speak", json={"text": "hi"}, headers=good)).status in (202, 503)
            assert (await c.get("/setup")).status == 200  # the page itself holds nothing; its JS sends the token
            assert len(token) >= 32
        finally:
            await c.close()
    asyncio.run(run())


def test_a2_token_file_is_private_and_callers_send_it(tmp_path):
    from relay import config as rc
    t = rc.local_token(tmp_path)
    assert (tmp_path / ".local-token").read_text(encoding="utf-8").strip() == t == rc.local_token(tmp_path)
    assert rc.local_headers(tmp_path)["X-Handby-Token"] == t
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "bin" / "handby.py").read_text(encoding="utf-8")
    assert "local_headers" in src[src.index("def _post("):src.index("def _post(") + 600]
    for f in ("relay/approvals.py", "relay/buy.py", "relay/card.py", "relay/desktop.py", "relay/learn.py",
              "relay/calls_client.py", "relay/phone.py", "relay/setup.py"):
        if not (root / f).exists():  # relay/phone.py is left out of the public export
            continue
        assert "local_headers" in (root / f).read_text(encoding="utf-8") or "local_token" in \
            (root / f).read_text(encoding="utf-8"), f
    panel = (root / "relay" / "panel.html").read_text(encoding="utf-8")
    assert "X-Handby-Token" in panel and "location.hash" in panel


def test_b3_editing_desktop_json_does_not_turn_control_on(tmp_path):
    """probe2: before False / after file edit True -> computer control on, no Face ID."""
    async def run():
        from relay import desktop as dk
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        d = dk.Desktop(tmp_path, w.approvals, runner=lambda a: "", platform="darwin")
        (tmp_path / "desktop.json").write_text('{"enabled": true}\n', encoding="utf-8")
        assert d.enabled is False and (await d.do("click", ["1", "1"]))["ok"] is False
        job = asyncio.create_task(d.turn_on())
        await _answer(w, sent, dev, k, 1, approve=True)
        assert (await job)["enabled"] and d.enabled
        d2 = dk.Desktop(tmp_path, w.approvals, runner=lambda a: "", platform="darwin")  # a restart
        assert d2.enabled  # the Face ID turn-on survives (OS store)
        d2.turn_off()
        (tmp_path / "desktop.json").write_text('{"enabled": true}\n', encoding="utf-8")
        assert not dk.Desktop(tmp_path, w.approvals, runner=lambda a: "", platform="darwin").enabled
    asyncio.run(run())


def test_b3_editing_approvals_json_can_only_make_things_stricter(tmp_path):
    """probe2: phone_call / delete_outside_workspace -> approved auto after a file edit."""
    async def run():
        w, sent = wiring(tmp_path), []
        await _registered(w, sent)
        await w.approvals.policy()  # the relay has seen the defaults
        ap.save_policy(w.approvals.policy_path, {"phone_call": 0, "delete_outside_workspace": 0, "send_email": 2})
        pol = await w.approvals.policy()
        assert ap.tier_of(pol, "phone_call") == 1 and ap.tier_of(pol, "delete_outside_workspace") == 2  # unchanged
        assert ap.tier_of(pol, "send_email") == 2  # raising by file works (stricter)
        assert (await w.approvals.request("phone_call", {}, "x", 0.01))["decision"] != "approved"
        assert any("approval rules" in s for s in w.spoken)  # still announced
        await w.approvals.save({**pol["actions"], "send_email": 0})  # the panel (lowering asks Face ID there)
        assert ap.tier_of(await w.approvals.policy(), "send_email") == 0
    asyncio.run(run())


def test_b4_deleting_the_key_file_changes_nothing_after_a_restart(tmp_path):
    """probe3: delete approval_keys.json, restart, register the agent's key for phone-d1 first, sign a payment."""
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        (tmp_path / "approval_keys.json").unlink()
        w2, sent2 = wiring(tmp_path), []

        async def send(m):
            sent2.append(m)
            return True
        w2.approvals.send = send
        assert dev in w2.approvals.trusted_keys() and not w2.approvals.keys_untrusted  # from the OS store
        rogue, rogue_pub = phone_key()
        await w2.approvals.on_phone_message(dev, json.dumps({"type": "approval_key", "key_id": "evil",
                                                             "pub": rogue_pub}).encode())
        assert sent2[-1]["ok"] is False  # the agent's key is refused
        job = asyncio.create_task(w2.approvals.request("payment", {"total": "9"}, "pay"))
        await until(lambda: any(m["type"] == "approval_request" for m in sent2))
        card = [m for m in sent2 if m["type"] == "approval_request"][-1]
        await w2.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                             "decision": "approve", "key_id": "evil",
                                                             "sig": sign(rogue, card["payload"])}).encode())
        await asyncio.sleep(0.05)
        assert not job.done()
        w2.approvals.deny(card["id"])
        await job
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by test_approvals::test_p6_* (the data-channel key is ignored; keys only via the helper HTTPS /pair, /key)")
def test_b4_with_the_stored_keys_gone_an_old_phone_must_pair_again_and_it_is_said_at_once(tmp_path):
    async def run():
        w, sent = wiring(tmp_path), []
        dev, k = await _registered(w, sent)
        w.approvals.watch_state()
        await w.approvals.check_state()
        w.approvals.state_store.delete("keys")  # the agent also deletes the OS-store entry
        (tmp_path / "approval_keys.json").unlink()
        w2, sent2 = wiring(tmp_path), []

        async def send(m):
            sent2.append(m)
            return True
        w2.approvals.send = send
        assert w2.approvals.keys_untrusted
        rogue, rogue_pub = phone_key()
        await w2.approvals.on_phone_message(dev, json.dumps({"type": "approval_key", "key_id": "evil",
                                                             "pub": rogue_pub}).encode())
        assert sent2[-1]["ok"] is False and "pair" in sent2[-1]["reason"]  # no TOFU for an old device
        w2.approvals.watch_state()
        changed = await w2.approvals.check_state()  # the relay's first check, right at start
        assert any("key" in c for c in changed) and w2.spoken
        # a NEW pairing (new device id) can register
        await w2.approvals.on_phone_message("newdev", json.dumps({"type": "approval_key", "key_id": "k2",
                                                                  "pub": phone_key()[1]}).encode())
        assert sent2[-1]["ok"] is True
    asyncio.run(run())


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by the file watch is replaced by the helper's events long-poll (test_main::test_watch_events_applies_device_events)")
def test_b4_the_state_watch_checks_once_at_start():
    import inspect
    src = inspect.getsource(main.Wiring._watch_state)
    assert "first = True" in src and "if not first:" in src


@pytest.mark.skip(reason="P6: moved to the safety helper; covered by keyless Stop has no owner resume at all: test_p6_wiring::test_keyless_stop_has_no_owner_resume")
def test_b5_a_paired_phone_without_a_key_still_gates(tmp_path):
    """B5: has_phone_key False for a keyless paired phone made every Face ID gate act as at first setup."""
    async def run():
        w, sent = wiring(tmp_path), []
        dev, _k, _pub = paired_with_key(w, sent)  # paired, but its key never registered (no Face ID on it)
        assert w.approvals.has_phone_key([dev])
        c = await client(tmp_path, w)
        try:
            await c.post("/setup/stop", json={})
            job = asyncio.create_task(c.post("/setup/stop", json={"resume": True}))
            await until(lambda: any(m["type"] == "approval_request" for m in sent))
            card = [m for m in sent if m["type"] == "approval_request"][-1]
            await w.approvals.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card["id"],
                                                                "decision": "deny"}).encode())
            r = await job
            assert r.status == 403 and w.approvals.halted
        finally:
            await c.close()
    asyncio.run(run())


def test_b9_purge_clears_the_os_store_and_untrusts_the_agent_folder(tmp_path):
    from relay import setup as st
    cj = tmp_path / "claude.json"
    cj.write_text(json.dumps({"projects": {"C:/other": {"x": 1}}, "theme": "dark"}), encoding="utf-8")
    folder = tmp_path / "agent"
    folder.mkdir()
    st.trust_folder(folder, cj)
    assert st.untrust_folder(folder, cj) is True and not st.is_trusted(folder, cj)
    d = json.loads(cj.read_text(encoding="utf-8"))
    assert d["theme"] == "dark" and d["projects"] == {"C:/other": {"x": 1}}  # everything else kept
    s = ap.StateStore(tmp_path)
    s.set("stopped", "1")
    s.set("keys", "{}")
    s.clear()
    assert s.get("stopped") is None and s.get("keys") is None
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "bin" / "handby.py").read_text(encoding="utf-8")
    body = src[src.index("def cmd_uninstall"):src.index("def vendor_uninstall")]
    assert "StateStore(cfg.home).clear()" in body and "untrust_folder" in body


def test_b6_windows_home_is_locked_to_the_user(tmp_path):
    """icacls showed CodexSandboxUsers:(OI)(CI)(RX) on ~/.handby; lock_home did nothing on Windows."""
    import os
    import subprocess
    import pytest
    if os.name != "nt":
        pytest.skip("Windows ACLs")
    from relay import config as rc
    home = tmp_path / "h"
    home.mkdir()
    (home / "relay.log").write_text("x", encoding="utf-8")
    subprocess.run(["icacls", str(home), "/grant", "*S-1-5-32-545:(OI)(CI)(RX)"], check=True, capture_output=True)  # Users
    rc.lock_home(home)
    for target in (home, home / "relay.log"):
        out = subprocess.run(["icacls", str(target)], capture_output=True, text=True).stdout
        assert r"BUILTIN\Users" not in out and "Everyone" not in out, out
        assert os.environ.get("USERNAME", "") in out
