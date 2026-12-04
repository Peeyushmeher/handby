"""P6 helper: the contract (relay/helper_api.py) and the stub's documented semantics. Core tests follow below."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from helper_stub import FAKE_PUB, HelperStub, fake_sig  # noqa: E402

from relay import helper_api as api  # noqa: E402
from relay.helper_api import HelperError  # noqa: E402


def code_of(fn, *a):
    with pytest.raises(HelperError) as e:
        fn(*a)
    return e.value.code


# ---------- contract ----------

def test_check_args_roles_and_types():
    api.check_args("hello", {"api": 1}, "owner")
    assert code_of(api.check_args, "nope", {}, "owner") == "unknown_method"
    assert code_of(api.check_args, "hello", {"api": True}, "owner") == "bad_request"  # a bool is not an int
    assert code_of(api.check_args, "hello", {}, "owner") == "bad_request"
    assert code_of(api.check_args, "hello", {"api": 1, "x": 1}, "owner") == "bad_request"
    assert code_of(api.check_args, "admin_wipe", {}, "owner") == "forbidden"
    api.check_args("status", {}, "admin")  # admin may call owner methods
    for m in ("phone_pair", "phone_token", "phone_key", "phone_stop", "phone_resume", "phone_forget"):
        assert code_of(api.check_args, m, {}, "owner") == "forbidden"  # never a socket peer
        assert code_of(api.check_args, m, {}, "admin") == "forbidden"


def test_wire_round_trip_and_limits():
    line = api.request(7, "hello", {"api": 1})
    assert line.endswith(b"\n") and api.decode(line) == {"v": 1, "id": 7, "m": "hello", "a": {"api": 1}}
    assert api.result_of(api.decode(api.reply_ok(7, {"x": 1}))) == {"x": 1}
    with pytest.raises(HelperError) as e:
        api.result_of(api.decode(api.reply_err(7, "stopped", "resume first")))
    assert e.value.code == "stopped"
    assert api.decode(api.reply_err(1, "made-up"))["err"] == "internal"
    assert code_of(api.decode, b"x" * (api.MAX_LINE + 1)) == "bad_request"
    assert code_of(api.decode, b"[1]") == "bad_request"
    assert code_of(api.encode, {"x": "y" * api.MAX_LINE}) == "bad_request"


def test_paths_and_mode(tmp_path):
    w, m = api.paths("win32"), api.paths("darwin")
    assert str(w["addr"]) == r"\\.\pipe\handby-helper" and w["backup"] != w["data"]
    assert m["addr"] == "/Library/Application Support/Handby/run/helper.sock" and str(m["data"]) == "/var/db/handby"
    assert api.read_mode(tmp_path) == {"mode": "inprocess"}
    (tmp_path / api.MODE_FILE).write_text('{"mode": "service", "addr": "x"}')
    assert api.read_mode(tmp_path)["mode"] == "service"
    (tmp_path / api.MODE_FILE).write_text("{broken")
    assert api.read_mode(tmp_path) == {"mode": "inprocess"}


def test_actions_sha256_is_canonical():
    assert api.actions_sha256({"a": 1, "b": 2}) == api.actions_sha256({"b": 2, "a": 1})
    assert api.actions_sha256({"a": 1}) != api.actions_sha256({"a": 1}, unknown_tier=2)


# ---------- the stub (what I3/I4 code against) ----------

def paired(h):
    c = h.call("pair_code")
    return h.dispatch("phone_pair", {"code": c["code"], "key_id": "k1", "pub": FAKE_PUB}, "web")


def test_stub_gates_need_signed_proof():
    h = HelperStub()
    dev = paired(h)["device_id"]
    assert code_of(h.call, "pair_code") == "needs_approval"
    assert code_of(h.call, "desktop_set", {"enabled": True}) == "needs_approval"
    tap = h.call("approval_create", {"action": "confirm_item"})  # tier 1: never proof
    h.approve(tap["id"])
    assert code_of(h.call, "resume", {"approval_id": tap["id"]}) == "needs_approval"
    r = h.call("approval_create", {"action": "resume_agent"})
    bad = {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone", "key_id": "k1",
           "sig": fake_sig(r["payload"] + "x")}
    assert code_of(h.call, "approval_respond", bad) == "denied"
    assert h.approve(r["id"])["id"] == r["id"]
    h.call("stop", {"why": "t"})
    assert h.call("resume", {"approval_id": r["id"]}) == {"stopped": False}
    assert code_of(h.call, "resume", {"approval_id": r["id"]}) == "needs_approval"  # used once


def test_stub_card_release_rules():
    h = HelperStub()
    paired(h)
    h.call("card_add", {"number": "4242 4242 4242 4242", "exp": "12/30", "name": "M"})
    p = h.call("pay_create", {"total": "9.99", "currency": "CAD", "merchant": "A", "card": "4242", "item": "i"})
    assert code_of(h.call, "card_release", {"payment_id": p["id"], "field": "number"}) == "needs_approval"
    h.approve(p["id"])
    assert h.call("card_release", {"payment_id": p["id"], "field": "number"})["value"] == "4242424242424242"
    assert code_of(h.call, "card_release", {"payment_id": p["id"], "field": "number"}) == "conflict"
    assert len(h.call("ledger")) == 1


def test_stub_admin_import_tls():
    h = HelperStub(role="admin")
    r = h.call("admin_import", {"bundle": {"tls": {"key_pem": "k", "cert_pem": "c"}, "open_key_slot": True}})
    assert r["tls"] and not r["key_slot_open"]  # review M4: no key slot


def test_stub_resume_without_proof_is_admin_only():
    h = HelperStub()
    h.call("stop", {"why": "t"})
    assert code_of(h.call, "resume", {}) == "needs_approval"
    assert h.dispatch("resume", {}, "admin") == {"stopped": False}
    assert h.audit[-1]["via"] == "admin"


# ---------- the real Core ----------

import base64  # noqa: E402
import threading  # noqa: E402

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

from relay.helper import core as core_mod  # noqa: E402
from relay.helper.core import Core  # noqa: E402


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Phone:
    """A paired phone with a real P-256 key (what the Secure Enclave does)."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        raw = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint)
        self.pub, self.key_id = base64.b64encode(raw).decode(), "se-1"

    def sign(self, payload, decision="approve"):
        sig = self.key.sign(f"{payload}\n{decision}".encode(), ec.ECDSA(hashes.SHA256()))
        return base64.b64encode(sig).decode()


@pytest.fixture
def env(tmp_path):
    clock, kicked = Clock(), []
    c = Core(tmp_path / "data", {"pc_name": "pc", "pair_url": "https://pc.example.com:1", "lk_relay_url": "ws://127.0.0.1:7880",
                                 "lk_phone_url": "ws://192.168.1.2:7880", "cert_fp": "ab"},
             clock=clock, kicker=kicked.append)
    return c, clock, kicked


def own(c, m, a=None):
    return c.dispatch(m, a or {}, "owner")


def pair(c, phone=None, with_key=True):
    phone = phone or Phone()
    code = c.dispatch("pair_code", {}, "admin")["code"]  # admin: no proof needed even while paired (test setup)
    a = {"code": code, "device_name": "iPhone"}
    if with_key:
        a.update(key_id=phone.key_id, pub=phone.pub)
    r = c.dispatch("phone_pair", a, "web")
    c.dispatch("pair_confirm", {"device_id": r["device_id"]}, "admin")  # the person typed yes (review T1)
    return phone, r["device_id"], r["secret"]


def signed_yes(c, phone, dev, rid):
    payload = own(c, "approval_get", {"id": rid})["payload"]
    return own(c, "approval_respond", {"id": rid, "decision": "approve", "device_id": dev, "via": "phone",
                                       "key_id": phone.key_id, "sig": phone.sign(payload)})


def proof(c, phone, dev, action, params=None):
    r = own(c, "approval_create", {"action": action, "params": params or {}})
    assert signed_yes(c, phone, dev, r["id"])["decision"] == "approved"
    return r["id"]


def test_core_hello_and_version(env):
    c, _, _ = env
    assert own(c, "hello", {"api": api.API})["api"] == api.API
    assert code_of(own, c, "hello", {"api": 99}) == "version"
    assert code_of(own, c, "nope") == "unknown_method"
    assert code_of(c.dispatch, "admin_wipe", {}, "owner") == "forbidden"


def test_core_pairing_token_and_key(env):
    c, _, _ = env
    first = own(c, "pair_code")
    assert first["url"] == "https://pc.example.com:1" and first["fp"] == "ab"
    assert code_of(c.dispatch, "phone_pair", {"code": "wrong"}, "web") == "forbidden"
    phone = Phone()
    r = c.dispatch("phone_pair", {"code": first["code"], "device_name": "iPhone"}, "web")
    dev, secret = r["device_id"], r["secret"]
    t = c.dispatch("phone_token", {"secret": secret}, "web")
    from livekit import api as lk
    k, s = c.livekit_keys()
    assert lk.TokenVerifier(k, s).verify(t["participantToken"]).identity == f"phone-{dev}"
    assert code_of(c.dispatch, "phone_token", {"secret": "nope"}, "web") == "forbidden"
    assert lk.TokenVerifier(k, s).verify(own(c, "room_token")["token"]).identity == "relay"  # never phone-*
    assert c.dispatch("phone_key", {"secret": secret, "key_id": phone.key_id, "pub": phone.pub}, "web") == {"ok": True}
    other = Phone()
    assert code_of(c.dispatch, "phone_key", {"secret": secret, "key_id": "x", "pub": other.pub}, "web") == "conflict"
    assert code_of(c.dispatch, "phone_key", {"secret": secret, "key_id": "x", "pub": "bad"}, "web") == "bad_request"
    assert own(c, "status")["devices"][0]["has_key"]
    # paired: a new code needs the phone's Face ID (the pairing itself is what M1 protects)
    assert code_of(own, c, "pair_code") == "needs_approval"
    pid = proof(c, phone, dev, "pair_new_device")
    assert own(c, "pair_code", {"approval_id": pid})["code"]
    assert code_of(own, c, "pair_code", {"approval_id": pid}) == "needs_approval"  # used once


def test_core_pair_code_expires(env):
    c, clock, _ = env
    code = own(c, "pair_code")["code"]
    clock.t += core_mod.PAIR_TTL_S + 1
    assert code_of(c.dispatch, "phone_pair", {"code": code}, "web") == "forbidden"


def test_core_new_pairing_replaces_and_kicks_old_phone(env):
    c, _, kicked = env
    _, dev1, secret1 = pair(c)
    _, dev2, _ = pair(c)
    assert [d["device_id"] for d in own(c, "status")["devices"]] == [dev2] and kicked == [f"phone-{dev1}"]
    assert code_of(c.dispatch, "phone_token", {"secret": secret1}, "web") == "forbidden"


def test_core_forged_signature_is_refused(env):
    c, _, _ = env
    phone, dev, _ = pair(c)
    r = own(c, "approval_create", {"action": "payment_under_cap", "summary": "x"})
    payload = r["payload"]
    bad = {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone", "key_id": phone.key_id,
           "sig": Phone().sign(payload)}
    assert code_of(own, c, "approval_respond", bad) == "denied"
    bad["sig"] = phone.sign(payload + " ")
    assert code_of(own, c, "approval_respond", bad) == "denied"
    assert code_of(own, c, "approval_respond", dict(bad, via="phone-tap", sig="")) == "denied"
    assert code_of(own, c, "approval_respond", dict(bad, decision="maybe")) == "bad_request"
    assert code_of(own, c, "approval_respond", dict(bad, id="nope")) == "not_found"
    assert own(c, "approval_get", {"id": r["id"]})["decision"] == "pending"
    assert signed_yes(c, phone, dev, r["id"])["decision"] == "approved"


def test_core_tiers_auto_policy_stop(env):
    c, _, _ = env
    assert own(c, "approval_create", {"action": "read_files"})["decision"] == "approved"
    assert own(c, "approval_create", {"action": "export_vault"})["by"] == "policy"
    assert own(c, "approval_create", {"action": "brand_new_thing"})["tier"] == 2
    assert code_of(own, c, "approval_create", {"action": "Bad Name"}) == "bad_request"
    p = own(c, "approval_create", {"action": "payment"})
    assert own(c, "stop", {"why": "t"})["denied"] == 2  # this and brand_new_thing
    assert own(c, "approval_get", {"id": p["id"]})["decision"] == "denied"
    assert own(c, "approval_create", {"action": "read_files"})["by"] == "kill-switch"
    assert own(c, "approval_create", {"action": "resume_agent"})["decision"] == "pending"  # HALT_OK


def test_core_tier1_is_never_proof(env):
    c, _, _ = env
    pair(c)
    t1 = own(c, "approval_create", {"action": "confirm_item"})
    own(c, "stop")
    r = own(c, "approval_create", {"action": "resume_agent"})
    # the relay claiming a voice yes for a tier-2 approval is refused
    assert code_of(own, c, "approval_respond", {"id": r["id"], "decision": "approve", "via": "voice"}) == "denied"
    c.dispatch("resume", {}, "admin")
    t1 = own(c, "approval_create", {"action": "confirm_item"})
    assert own(c, "approval_respond", {"id": t1["id"], "decision": "approve", "via": "voice"})["by"] == "relay:voice"
    assert own(c, "approval_get", {"id": t1["id"]})["verified"] is False


def test_core_resume_rules(env):
    c, clock, _ = env
    phone, dev, secret = pair(c)
    own(c, "stop")
    assert code_of(own, c, "resume") == "needs_approval"
    assert code_of(own, c, "resume", {"approval_id": "nope"}) == "needs_approval"
    old = proof(c, phone, dev, "resume_agent")
    clock.t += api.PROOF_MAX_AGE_S + 1
    assert code_of(own, c, "resume", {"approval_id": old}) == "needs_approval"  # too old
    wrong = proof(c, phone, dev, "remove_phone")
    assert code_of(own, c, "resume", {"approval_id": wrong}) == "needs_approval"  # wrong action
    assert own(c, "resume", {"approval_id": proof(c, phone, dev, "resume_agent")}) == {"stopped": False}
    own(c, "stop")
    assert c.dispatch("resume", {}, "admin") == {"stopped": False}
    assert own(c, "audit_tail", {"n": 1})[0]["via"] == "admin"
    c.dispatch("phone_stop", {"secret": secret}, "web")
    assert own(c, "status")["stopped"]
    c.dispatch("phone_resume", {"secret": secret}, "web")
    assert not own(c, "status")["stopped"]
    assert code_of(c.dispatch, "phone_resume", {"secret": "x"}, "web") == "forbidden"


def test_core_state_survives_restart(env):
    c, clock, _ = env
    _, dev, secret = pair(c)
    own(c, "stop")
    c2 = Core(c.data, c.cfg, clock=clock, kicker=lambda i: None)
    st = own(c2, "status")
    assert st["stopped"] and st["devices"][0]["has_key"] and c2.st["ever_paired"]
    assert c2.livekit_keys() == c.livekit_keys()
    assert c2.dispatch("phone_token", {"secret": secret}, "web")["participantToken"]


def test_core_broken_state_fails_closed(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "state.json").write_text("{nope")
    c = Core(d, {}, clock=Clock())
    assert own(c, "status")["stopped"] and own(c, "status")["devices"] == []
    assert list(d.glob("state.broken-*.json"))


def test_core_lost_phone_is_removed_at_the_computer(env):
    """review M2: no lost-phone timer. A lost phone is removed by admin (`handby admin revoke`), at once."""
    c, clock, kicked = env
    _, dev, _ = pair(c)
    assert code_of(own, c, "revoke", {"device_id": dev}) == "needs_approval"
    clock.t += api.REVOKE_WAIT_S + 1
    assert own(c, "status")["devices"] and own(c, "status")["revoke_pending"] == []
    assert own(c, "revoke_cancel", {"device_id": dev}) == {}  # kept for old relays: a no-op
    assert c.dispatch("revoke", {"device_id": dev}, "admin") == {"revoked": True} and kicked == [f"phone-{dev}"]
    assert code_of(own, c, "revoke", {"device_id": dev}) == "not_found"


def test_core_revoke_now_with_proof_or_no_key(env):
    c, _, _ = env
    phone, dev, _ = pair(c)
    assert code_of(own, c, "revoke", {"device_id": dev, "approval_id": "x"}) == "needs_approval"
    assert own(c, "revoke", {"device_id": dev, "approval_id": proof(c, phone, dev, "remove_phone")})["revoked"]
    _, dev2, _ = pair(c, with_key=False)
    assert code_of(own, c, "revoke", {"device_id": dev2}) == "forbidden"  # review M1: keyless = admin only


def test_core_policy_set(env):
    c, _, _ = env
    phone, dev, _ = pair(c)
    acts = dict(core_mod.DEFAULT_ACTIONS, send_email=2)
    assert own(c, "policy_set", {"actions": acts})["actions"]["send_email"] == 2  # raising: free
    low = dict(acts, send_email=0)
    assert code_of(own, c, "policy_set", {"actions": low}) == "needs_approval"
    wrong = proof(c, phone, dev, "lower_approval_tiers", {"diff_sha256": "0" * 64})
    assert code_of(own, c, "policy_set", {"actions": low, "approval_id": wrong}) == "needs_approval"
    pid = proof(c, phone, dev, "lower_approval_tiers", {"diff_sha256": api.actions_sha256(low)})
    assert own(c, "policy_set", {"actions": low, "approval_id": pid})["actions"]["send_email"] == 0
    dropped = {k: v for k, v in low.items() if k != "confirm_item"}  # falls to unknown_tier 2: a raise
    assert own(c, "policy_set", {"actions": dropped})["actions"].get("confirm_item") is None
    assert own(c, "policy_set", {"actions": dict(dropped, payment=0)})["actions"]["payment"] == 2  # FLOOR clamps
    assert code_of(own, c, "policy_set", {"actions": low, "unknown_tier": 1}) == "forbidden"
    assert code_of(own, c, "policy_set", {"actions": {"x": 5}}) == "bad_request"
    assert code_of(own, c, "policy_set", {"actions": {"x": True}}) == "bad_request"
    assert c.dispatch("policy_set", {"actions": dict(low, confirm_item=0)}, "admin")["actions"]["confirm_item"] == 0


def test_core_policy_drop_name_that_lowers_needs_proof(env):
    c, _, _ = env
    pair(c)
    own(c, "policy_set", {"actions": dict(core_mod.DEFAULT_ACTIONS, mystery=3), "unknown_tier": 2})
    assert code_of(own, c, "policy_set", {"actions": dict(core_mod.DEFAULT_ACTIONS)}) == "needs_approval"


def test_core_desktop_set(env):
    c, _, _ = env
    phone, dev, _ = pair(c)
    assert code_of(own, c, "desktop_set", {"enabled": True}) == "needs_approval"
    assert own(c, "desktop_set", {"enabled": True, "approval_id": proof(c, phone, dev, "desktop_control_on")})
    assert own(c, "desktop_set", {"enabled": False}) == {"enabled": False}


def test_core_caps_and_payments(env):
    c, _, _ = env
    phone, dev, _ = pair(c)
    assert own(c, "caps_set", {"per_order": "50", "per_day": "60"}) == {"per_order": "50.00", "per_day": "60.00"}
    assert code_of(own, c, "caps_set", {"per_order": "70"}) == "forbidden"
    assert code_of(own, c, "caps_set", {"per_day": None}) == "forbidden"
    assert code_of(own, c, "caps_set", {"per_order": "-1"}) == "bad_request"
    assert own(c, "pay_create", {"total": "51", "currency": "CAD", "merchant": "A", "card": "4242",
                                 "item": "i"})["by"] == "cap"
    pay = {"total": "40", "currency": "CAD", "merchant": "A", "card": "4242", "item": "i", "site": "www.amazon.ca"}
    p1, p2 = own(c, "pay_create", pay), own(c, "pay_create", pay)
    assert own(c, "approval_get", {"id": p1["id"]})["params"]["site"] == "amazon.ca"
    assert signed_yes(c, phone, dev, p1["id"])["decision"] == "approved"
    assert signed_yes(c, phone, dev, p2["id"]) == {"id": p2["id"], "decision": "denied", "by": "cap"}  # day cap
    assert [r["payment_id"] for r in own(c, "ledger")] == [p1["id"]]
    own(c, "receipt_attach", {"payment_id": p1["id"], "path": "r.pdf"})
    assert code_of(own, c, "receipt_attach", {"payment_id": "x", "path": "r"}) == "not_found"
    assert c.dispatch("caps_set", {"per_day": None}, "admin")["per_day"] is None
    assert code_of(own, c, "pay_create", dict(pay, currency="dollars")) == "bad_request"
    assert code_of(own, c, "pay_create", dict(pay, site="not a site")) == "bad_request"


def test_core_card_release(env):
    c, clock, _ = env
    phone, dev, _ = pair(c)
    assert code_of(own, c, "card_add", {"number": "4242424242424241", "exp": "12/30", "name": "M"}) == "bad_request"
    assert own(c, "card_add", {"number": "4242 4242 4242 4242", "exp": "12/30", "name": "M"}) == \
        {"last4": "4242", "exp": "12/30"}
    assert "4242424242424242" not in (c.data / "state.json").read_text()
    assert "4242424242424242" not in c.audit.path.read_text()
    pay = {"total": "5", "currency": "CAD", "merchant": "A", "card": "4242", "item": "i", "site": "amazon.ca"}
    p = own(c, "pay_create", pay)
    rel = {"payment_id": p["id"], "field": "number"}
    assert code_of(own, c, "card_release", rel) == "needs_approval"  # not approved yet
    t1 = own(c, "approval_create", {"action": "confirm_item"})
    own(c, "approval_respond", {"id": t1["id"], "decision": "approve", "via": "voice"})
    assert code_of(own, c, "card_release", {"payment_id": t1["id"], "field": "number"}) == "needs_approval"
    plain = proof(c, phone, dev, "payment", pay)  # a signed "payment" not made by pay_create: no ledger, no card
    assert code_of(own, c, "card_release", {"payment_id": plain, "field": "number"}) == "needs_approval"
    signed_yes(c, phone, dev, p["id"])
    assert own(c, "card_release", rel) == {"value": "4242424242424242", "card": "4242", "site": "amazon.ca"}
    assert code_of(own, c, "card_release", rel) == "conflict"  # each field once
    c2 = Core(c.data, c.cfg, clock=clock)  # ...also after a restart
    assert code_of(own, c2, "card_release", rel) == "conflict"
    assert own(c2, "card_release", {"payment_id": p["id"], "field": "expiry"})["value"] == "12/30"
    assert code_of(own, c2, "card_release", {"payment_id": p["id"], "field": "cvv"}) == "bad_request"
    own(c2, "stop")
    assert code_of(own, c2, "card_release", {"payment_id": p["id"], "field": "name"}) == "stopped"
    c2.dispatch("resume", {}, "admin")
    clock.t += api.CARD_WINDOW_S + 1
    assert code_of(own, c2, "card_release", {"payment_id": p["id"], "field": "name"}) == "expired"
    own(c2, "card_remove", {"last4": "4242"})
    assert code_of(own, c2, "card_remove", {"last4": "4242"}) == "not_found"
    assert [e["event"] for e in own(c2, "audit_tail", {"n": 200})].count("card_release") == 2


def test_core_card_release_missing_card(env):
    c, _, _ = env
    phone, dev, _ = pair(c)
    p = own(c, "pay_create", {"total": "5", "currency": "CAD", "merchant": "A", "card": "1111", "item": "i", "site": "shop.ca"})
    signed_yes(c, phone, dev, p["id"])
    assert code_of(own, c, "card_release", {"payment_id": p["id"], "field": "number"}) == "not_found"


def test_core_expired_and_closed_approvals(env):
    c, clock, _ = env
    phone, dev, _ = pair(c)
    r = own(c, "approval_create", {"action": "payment_under_cap", "timeout_s": 5})
    clock.t += 6
    a = {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone", "key_id": phone.key_id,
         "sig": phone.sign(r["payload"])}
    assert own(c, "approval_respond", a)["decision"] == "timeout"  # the tick closed it first
    r2 = own(c, "approval_create", {"action": "payment_under_cap"})
    own(c, "approval_close", {"id": r2["id"], "decision": "timeout", "by": "relay"})
    assert own(c, "approval_get", {"id": r2["id"]})["decision"] == "timeout"
    assert code_of(own, c, "approval_close", {"id": r2["id"], "decision": "approved"}) == "bad_request"
    assert code_of(own, c, "approval_close", {"id": "nope", "decision": "denied"}) == "not_found"
    assert code_of(own, c, "approval_get", {"id": "nope"}) == "not_found"
    r3 = own(c, "approval_create", {"action": "payment_under_cap"})
    assert own(c, "approval_respond", {"id": r3["id"], "decision": "deny", "via": "voice"})["decision"] == "denied"


def test_core_expired_error_code(tmp_path):
    clock = Clock()
    c = Core(tmp_path, {}, clock=clock)
    phone, dev, _ = pair(c)
    r = own(c, "approval_create", {"action": "payment_under_cap", "timeout_s": 5})
    c.st["approvals"][r["id"]]["expires_at"] = clock.t - 1  # past its time but not yet ticked
    c._tick = lambda: False
    assert code_of(own, c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev,
                                                "via": "phone", "key_id": phone.key_id,
                                                "sig": phone.sign(r["payload"])}) == "expired"


def test_core_audit(env):
    c, _, _ = env
    assert own(c, "audit_write", {"event": "spoke", "fields": {"prev": "fake", "x": 1}})["seq"] == c.audit.count
    last = own(c, "audit_tail", {"n": 1})[0]
    assert last["src"] == "relay" and last["f_prev"] == "fake" and last["prev"] != "fake"
    assert own(c, "audit_verify") == {"ok": True, "bad_line": None}
    assert code_of(own, c, "audit_write", {"event": "Bad Event"}) == "bad_request"
    own(c, "audit_write", {"event": "second"})
    lines = c.audit.path.read_bytes().splitlines()
    lines[0] = lines[0].replace(b'"event"', b'"event" ', 1)
    c.audit.path.write_bytes(b"\n".join(lines) + b"\n")
    assert own(c, "audit_verify")["bad_line"] == 2
    assert not own(c, "status")["audit_ok"]


def test_core_events_long_poll(env):
    c, _, _ = env
    seq = own(c, "events", {"after": 0})["seq"]
    got = {}
    t = threading.Thread(target=lambda: got.update(own(c, "events", {"after": seq, "timeout_s": 5})))
    t.start()
    own(c, "stop", {"why": "x"})  # must not deadlock with the waiting long-poll
    t.join(5)
    assert [e["kind"] for e in got["events"]] == ["stopped"]
    assert own(c, "events", {"after": 10_000})["seq"] == got["seq"]  # the helper restarted: start over


def test_core_admin_import_and_key_slot(env):
    c, _, _ = env
    from relay.tls import ensure_cert
    cert, key, fp = ensure_cert(c.data.parent / "oldtls", "127.0.0.1")
    bundle = {"devices": [{"device_id": "d1", "device_name": "iPhone", "paired_at": 1, "secret_hash": "h" * 64}],
              "keys": {}, "policy": {"unknown_tier": 3, "actions": {"send_email": 2, "payment": 0}},
              "stopped": True, "caps": {"per_order": "10", "per_day": None},
              "ledger": [{"payment_id": "p", "total": "1.00", "currency": "CAD"}], "desktop_enabled": True,
              "audit_lines": ['{"old": 1}'], "open_key_slot": True,
              "tls": {"key_pem": key.read_text(), "cert_pem": cert.read_text()}}
    assert code_of(own, c, "admin_import", {"bundle": bundle}) == "forbidden"
    rep = c.dispatch("admin_import", {"bundle": bundle}, "admin")
    assert rep == {"devices": 1, "keys": 0, "ledger": 1, "audit_lines": 1, "key_slot_open": False, "tls": True}
    st = own(c, "status")
    assert st["stopped"] and st["desktop_enabled"] and st["caps"]["per_order"] == "10.00"
    pol = own(c, "policy_get")
    assert pol["actions"]["send_email"] == 2 and pol["actions"]["payment"] == 2 and pol["unknown_tier"] == 3
    c.cfg.pop("cert_fp")
    assert c._cert_fp() == fp  # the same cert: paired phones need no re-pair
    assert code_of(own, c, "import_keys", {"keys": {"d1": {"key_id": "k", "pub": "nope"}}}) == "forbidden"
    assert code_of(own, c, "import_keys", {"keys": {"d1": {"key_id": "k", "pub": Phone().pub}}}) == "forbidden"


def test_core_import_keys_is_gone(env):
    """review M4: no key slot: a migrated phone without a trusted key pairs again at the computer."""
    c, clock, _ = env
    bundle = {"devices": [{"device_id": "d1", "secret_hash": "h"}], "open_key_slot": True}
    c.dispatch("admin_import", {"bundle": bundle}, "admin")
    assert code_of(own, c, "import_keys", {"keys": {"d1": {"key_id": "k", "pub": Phone().pub}}}) == "forbidden"
    assert code_of(c.dispatch, "admin_import", {"bundle": {"devices": [{"x": 1}]}}, "admin") == "bad_request"


def test_core_admin_wipe(env):
    c, _, _ = env
    pair(c)
    own(c, "card_add", {"number": "4242424242424242", "exp": "12/30", "name": "M"})
    c.dispatch("admin_wipe", {}, "admin")
    assert own(c, "status")["devices"]  # no purge: kept for a reinstall
    c.dispatch("admin_wipe", {"purge": True}, "admin")
    st = own(c, "status")
    assert st["devices"] == [] and st["cards"] == [] and not (c.data / "cards.json").exists()


def test_core_kick_uses_twirp(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(core_mod.jwt, "remove_participant", lambda *a, **k: seen.append(a))
    c = Core(tmp_path, {"lk_relay_url": "ws://127.0.0.1:7880"}, clock=Clock())
    own(c, "kick", {"identity": "phone-x"})
    assert seen and seen[0][0] == "ws://127.0.0.1:7880" and seen[0][4] == "phone-x"
    r = core_mod.jwt.remove_participant_request("ws://127.0.0.1:7880", "k", "s" * 32, "boss", "phone-x")
    assert r.full_url == "http://127.0.0.1:7880/twirp/livekit.RoomService/RemoveParticipant"
    from livekit import api as lk
    g = lk.TokenVerifier("k", "s" * 32).verify(r.headers["Authorization"].removeprefix("Bearer "))
    assert g.video.room_admin and g.video.room == "boss"


def test_core_data_files_hold_no_secret_in_the_clear(env):
    c, _, _ = env
    _, _, secret = pair(c)
    assert secret not in (c.data / "state.json").read_text()


def test_status_does_not_rehash_the_whole_audit_log_each_call(env, monkeypatch):
    """al-fable-2 #5: the panel polls status every 3 s under the helper's global lock; the log is never trimmed."""
    from relay.helper import core as core_mod
    c, _, _ = env
    for i in range(50):
        c.audit.write("x", i=i)
    calls = []
    real = core_mod.verify_chain
    monkeypatch.setattr(core_mod, "verify_chain", lambda p: calls.append(1) or real(p))
    for _ in range(5):
        assert own(c, "status")["audit_ok"]
    c.audit.write("y")
    assert own(c, "status")["audit_ok"] and len(calls) <= 1  # verified at most once, then kept up by write()
    assert [r["i"] for r in own(c, "audit_tail", {"n": 3})[:2]] == [48, 49]
    with open(c.audit.path, "ab") as f:  # someone else edits the file: noticed on the next status
        f.write(b'{"prev": "bad"}\n')
    assert own(c, "status")["audit_ok"] is False


def test_a_method_that_raises_keeps_no_half_change(env):
    """al-fable-2 #10: admin_import failing at the caps step kept the devices it had already added (in memory and on
    disk); a re-run then double-counted the ledger."""
    c, clock, _ = env
    bad = {"devices": [{"device_id": "d1", "secret_hash": "00" * 32}], "ledger": [{"payment_id": "p1", "total": "5"}],
           "caps": {"per_order": "lots"}}
    with pytest.raises(HelperError):
        c.dispatch("admin_import", {"bundle": bad}, "admin")
    assert own(c, "status")["devices"] == [] and c.st["ledger"] == []
    assert Core(c.data, c.cfg, clock=clock).st["devices"] == {}
    good = {**bad, "caps": {}}
    c.dispatch("admin_import", {"bundle": good}, "admin")
    c.dispatch("admin_import", {"bundle": good}, "admin")
    assert [r["payment_id"] for r in c.st["ledger"]] == ["p1"]


class FakeVault:
    """keyring-shaped: get/set/delete_password."""
    def __init__(self):
        self.d = {}

    def set_password(self, s, a, v):
        self.d[(s, a)] = v

    def get_password(self, s, a):
        return self.d.get((s, a))

    def delete_password(self, s, a):
        if self.d.pop((s, a), None) is None:
            raise Exception("not there")


def test_inprocess_card_number_never_on_disk(tmp_path):
    """hb-win-test B2: in-process mode (a normal user file, no helper ACL) the number goes to the OS keyring, as
    before P6; cards.json keeps last4 + expiry only. An old plaintext cards.json is cleaned on start."""
    data, vault, clock = tmp_path / "data", FakeVault(), Clock()
    data.mkdir()
    (data / "cards.json").write_text('{"5555": {"number": "5555555555554444", "exp": "11/29", "name": "Old"}}')
    cfg = {"mode": "inprocess", "vault": vault, "pc_name": "pc", "pair_url": "https://pc.example.com:1",
           "lk_relay_url": "ws://127.0.0.1:7880", "lk_phone_url": "ws://192.168.1.2:7880", "cert_fp": "ab"}
    c = Core(data, cfg, clock=clock)
    assert b"5555555555554444" not in (data / "cards.json").read_bytes()  # the old plaintext is gone at start
    own(c, "card_add", {"number": "4242 4242 4242 4242", "exp": "12/30", "name": "M"})
    on_disk = "".join(p.read_text(errors="ignore") for p in data.rglob("*") if p.is_file())
    assert "4242424242424242" not in on_disk and "5555555555554444" not in on_disk
    assert any("4242424242424242" in v for v in vault.d.values())
    assert {r["last4"] for r in own(c, "status")["cards"]} == {"4242", "5555"}
    phone, dev, _ = pair(c)
    pay = {"total": "5", "currency": "CAD", "merchant": "A", "card": "4242", "item": "i", "site": "amazon.ca"}
    p = own(c, "pay_create", pay)
    signed_yes(c, phone, dev, p["id"])
    assert own(c, "card_release", {"payment_id": p["id"], "field": "number"})["value"] == "4242424242424242"
    assert own(c, "card_release", {"payment_id": p["id"], "field": "name"})["value"] == "M"
    own(c, "card_remove", {"last4": "4242"})
    assert not any("4242424242424242" in v for v in vault.d.values())
    c.dispatch("admin_wipe", {"purge": True}, "admin")
    assert vault.d == {}


def test_inprocess_card_refused_without_keyring(tmp_path):
    """No OS keyring in in-process mode: refuse, never fall back to a plaintext file."""
    class Broken(FakeVault):
        def set_password(self, s, a, v):
            raise RuntimeError("no backend")
    c = Core(tmp_path / "d", {"mode": "inprocess", "vault": Broken()}, clock=Clock())
    assert code_of(own, c, "card_add", {"number": "4242424242424242", "exp": "12/30", "name": "M"}) == "denied"
    assert not (tmp_path / "d" / "cards.json").exists() or "4242424242424242" not in (tmp_path / "d" / "cards.json").read_text()
