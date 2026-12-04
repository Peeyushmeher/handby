"""PLAN-pay2 P1: a value typed on the phone (cvv, password, code, address, email) reaches the helper with a Face ID
signature, lives in RAM for one release, and never reaches the audit, state, events or logs."""
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_helper_core import Clock, Phone, own, pair, signed_yes  # noqa: E402

from relay import helper_api as api  # noqa: E402
from relay.helper import web  # noqa: E402
from relay.helper.core import Core  # noqa: E402
from relay.helper_api import HelperError  # noqa: E402


def code_of(fn, *a, **kw):
    with pytest.raises(HelperError) as e:
        fn(*a, **kw)
    return e.value.code

MARK = "Zq7-marker-Zq7"
SITE = "shop.example"


@pytest.fixture(params=["darwin", "win32"])
def env(tmp_path, request):
    clock = Clock()
    c = Core(tmp_path / "data", {"pc_name": "pc", "mode": "daemon", "platform": request.param, "pair_mode": "lan",
                                 "cert_fp": "ab", "lk_phone_url": "ws://192.168.1.2:7880"}, clock=clock)
    phone, dev, secret = pair(c)
    c.dispatch("phone_card_set", {"enabled": True}, "admin")
    return c, clock, phone, dev, secret


def wcall(c, m, a):
    return c.dispatch(m, a, "web")


def ask(c, kind="password", site=SITE, **kw):
    return own(c, "value_ask", {"kind": kind, "site": site, **kw})


def post(c, phone, secret, r, value=MARK, **over):
    a = {"secret": secret, "id": r["id"], "key_id": phone.key_id, "sig": phone.sign(r["payload"]), "value": value}
    return wcall(c, "phone_value", {**a, **over})


def paid(c, phone, dev, site=SITE):
    p = own(c, "pay_create", {"total": "5", "currency": "CAD", "merchant": "Shop", "card": "4242", "item": "socks",
                              "site": site})
    assert signed_yes(c, phone, dev, p["id"])["decision"] == "approved"
    return p["id"]


def test_flow_password_once(env):
    c, _, phone, _, secret = env
    r = ask(c)
    assert r["tier"] == 2 and json.loads(r["payload"])["params"] == {"kind": "password", "site": SITE}
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"  # nothing typed yet
    assert post(c, phone, secret, r) == {"ok": True}
    assert own(c, "value_release", {"id": r["id"]}) == {"kind": "password", "site": SITE, "value": MARK}
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"  # second release refused


def test_bad_signature_stores_nothing(env):
    c, _, phone, _, secret = env
    r = ask(c)
    assert code_of(wcall, c, "phone_value", {"secret": secret, "id": r["id"], "key_id": phone.key_id,
                                             "sig": Phone().sign(r["payload"]), "value": MARK}) == "denied"
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"
    assert post(c, phone, secret, r) == {"ok": True}  # the real phone can still answer


def test_replay_refused(env):
    c, _, phone, _, secret = env
    r = ask(c)
    post(c, phone, secret, r)
    assert code_of(post, c, phone, secret, r, value="other") == "conflict"
    assert own(c, "value_release", {"id": r["id"]})["value"] == MARK  # the first value stands


def test_expired_and_wiped(env):
    c, clock, phone, _, secret = env
    r = ask(c)
    clock.t += 200
    assert code_of(post, c, phone, secret, r) in ("bad_request", "not_found", "conflict")
    r = ask(c)
    post(c, phone, secret, r)
    clock.t += api.VALUE_ONCE_S + 1
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"


def test_stop_wipes(env):
    c, _, phone, _, secret = env
    r = ask(c)
    post(c, phone, secret, r)
    own(c, "stop")
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "stopped"
    assert c.values == {}


def test_cvv_needs_a_payment_for_the_same_site(env):
    c, clock, phone, dev, secret = env
    assert code_of(ask, c, "cvv") == "needs_approval"  # no payment
    assert code_of(ask, c, "cvv", payment_id="nope") == "needs_approval"
    pid = paid(c, phone, dev, site="amazon.ca")
    assert code_of(ask, c, "cvv", payment_id=pid) == "bad_request"  # shop.example != amazon.ca
    r = ask(c, "cvv", site="amazon.ca", payment_id=pid)
    post(c, phone, secret, r, value="737")
    assert own(c, "value_release", {"id": r["id"]})["value"] == "737"
    clock.t += api.CARD_WINDOW_S + 1
    assert code_of(ask, c, "cvv", site="amazon.ca", payment_id=pid) == "expired"


def test_unsigned_payment_is_no_payment(env):
    c, *_ = env
    p = own(c, "pay_create", {"total": "5", "currency": "CAD", "merchant": "S", "card": "4242", "item": "i",
                              "site": SITE})
    assert code_of(ask, c, "cvv", payment_id=p["id"]) == "needs_approval"


def test_release_checks_the_signed_site(env):
    c, _, phone, _, secret = env
    r = ask(c)
    post(c, phone, secret, r)
    c.values[r["id"]]["site"] = "evil.example"  # a value entry that no longer matches what was signed
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"


def test_no_bearer_and_wrong_role(env):
    c, _, phone, _, secret = env
    r = ask(c)
    assert code_of(wcall, c, "phone_value", {"secret": "wrong", "id": r["id"], "key_id": "k", "sig": "s",
                                             "value": MARK}) == "forbidden"
    f = web.Fails()
    st, _ = web.respond(c, f, "1.2.3.4", "POST", "/value", "", json.dumps({"id": r["id"]}).encode())
    assert st == 401
    st, _ = web.respond(c, f, "1.2.3.4", "POST", "/profile", "", b"")
    assert st == 401
    a = {"secret": secret, "id": r["id"], "key_id": phone.key_id, "sig": phone.sign(r["payload"]), "value": MARK}
    assert code_of(own, c, "phone_value", a) == "forbidden"  # the agent can't post a value
    assert code_of(own, c, "phone_profile_get", {"secret": secret}) == "forbidden"
    assert code_of(wcall, c, "value_release", {"id": r["id"]}) == "forbidden"
    assert code_of(wcall, c, "value_ask", {"kind": "code", "site": SITE}) == "forbidden"


def test_over_http_route(env):
    c, _, phone, _, secret = env
    r = ask(c, "code")
    body = {"id": r["id"], "key_id": phone.key_id, "sig": phone.sign(r["payload"]), "value": "123456"}
    st, out = web.respond(c, web.Fails(), "1.2.3.4", "POST", "/value", f"Bearer {secret}", json.dumps(body).encode())
    assert (st, out) == (200, {"ok": True})
    assert own(c, "value_release", {"id": r["id"]})["value"] == "123456"


def test_marker_absent_everywhere(env, caplog):
    c, _, phone, dev, secret = env
    caplog.set_level(logging.DEBUG)
    for kind, val in (("password", MARK), ("code", "A1B2C3"), ("cvv", "737")):
        pid = paid(c, phone, dev) if kind == "cvv" else None
        r = ask(c, kind, **({"payment_id": pid} if pid else {}))
        post(c, phone, secret, r, value=val)
        own(c, "value_release", {"id": r["id"]})
    r = ask(c, "address")
    post(c, phone, secret, r, value={"line1": MARK, "city": "Toronto"}, save=True)
    own(c, "value_release", {"id": r["id"]})
    code_of(post, c, phone, secret, ask(c), value="bad\x00" + MARK)  # a refused value: errors must not echo it
    blob = " ".join([(c.data / n).read_text(encoding="utf-8", errors="replace")
                     for n in ("audit.log", "state.json")] + [json.dumps(c.events), caplog.text,
                                                              json.dumps(own(c, "status")),
                                                              json.dumps(own(c, "audit_tail", {"n": 200}))])
    for secret_text in (MARK, "A1B2C3", '"737"'):
        assert secret_text not in blob
    assert "Toronto" in json.dumps(c._profile())  # the saved profile is the one place it goes


def test_profile_only_through_the_phone(env):
    c, _, phone, _, secret = env
    assert wcall(c, "phone_profile_get", {"secret": secret}) == {"profile": {}}
    r = ask(c, "address")
    post(c, phone, secret, r, value={"line1": "1 Main St", "city": "Toronto"})  # not saved without save
    assert wcall(c, "phone_profile_get", {"secret": secret}) == {"profile": {}}
    own(c, "value_release", {"id": r["id"]})
    r = ask(c, "address")
    post(c, phone, secret, r, value={"line1": "1 Main St", "city": "Toronto"}, save=True)
    assert wcall(c, "phone_profile_get", {"secret": secret})["profile"] == {"line1": "1 Main St", "city": "Toronto"}
    r = ask(c, "email")
    post(c, phone, secret, r, value="a@b.example", save=True)
    assert wcall(c, "phone_profile_get", {"secret": secret})["profile"]["email"] == "a@b.example"
    assert own(c, "value_release", {"id": r["id"]})["value"] == {"email": "a@b.example"}
    r = ask(c)  # a password can't be saved
    assert code_of(post, c, phone, secret, r, save=True) == "bad_request"
    assert not any(m.startswith("profile") for m in api.METHODS if api.OWNER in api.METHODS[m][0])


def test_open_asks_capped_per_device(env):
    c, *_ = env
    for _ in range(api.VALUE_OPEN_MAX):
        ask(c, "code")
    assert code_of(ask, c, "code") == "conflict"


def test_bad_values_and_kinds(env):
    c, _, phone, _, secret = env
    assert code_of(ask, c, "pin") == "bad_request"
    assert code_of(ask, c, "code", site="no spaces") == "bad_request"
    for kind, bad in (("cvv", "12"), ("code", "x"), ("password", ""), ("email", "nope"), ("address", {"city": "x"})):
        r = ask(c, kind) if kind != "cvv" else None
        if r:
            assert code_of(post, c, phone, secret, r, value=bad) == "bad_request"
            assert own(c, "approval_get", {"id": r["id"]})["decision"] == "pending"  # a refused value spends nothing


def test_gate_off_or_unsupported(tmp_path):
    base = {"mode": "daemon", "platform": "win32", "pair_mode": "lan", "cert_fp": "ab"}
    for cfg, on in (({}, False), ({"platform": "linux"}, True), ({"mode": "inprocess"}, True)):
        c = Core(tmp_path / f"d{len(str(cfg))}{on}", {**base, **cfg}, clock=Clock())
        pair(c)
        if on:
            c.dispatch("phone_card_set", {"enabled": True}, "admin")
        assert code_of(ask, c) == "not_found"


def test_phone_card_accepted_on_windows(env):
    c, _, _, _, secret = env
    assert wcall(c, "phone_card_nonce", {"secret": secret})["nonce"]


def test_revoked_phone_value_not_released(env):  # F1
    c, _, phone, dev, secret = env
    r = ask(c)
    post(c, phone, secret, r)
    c.dispatch("revoke", {"device_id": dev}, "admin")
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"


def test_release_spends_the_yes(env):  # F1
    c, _, phone, _, secret = env
    r = ask(c)
    post(c, phone, secret, r)
    own(c, "value_release", {"id": r["id"]})
    assert c.st["approvals"][r["id"]]["used"] is True


def test_failed_profile_save_keeps_no_value(env, monkeypatch):  # F3
    c, _, phone, _, secret = env
    r = ask(c, "address")

    def boom(fields):
        raise OSError("disk")
    monkeypatch.setattr(c, "_profile_save", boom)
    with pytest.raises(OSError):
        post(c, phone, secret, r, value={"line1": "1 Main St"}, save=True)
    assert code_of(own, c, "value_release", {"id": r["id"]}) == "needs_approval"


def test_unanswered_asks_free_their_slot_at_expiry(env):  # F4
    c, clock, *_ = env
    rs = [ask(c, "code") for _ in range(api.VALUE_OPEN_MAX)]
    assert code_of(ask, c, "code") == "conflict"
    clock.t += rs[0]["expires_at"] - clock.t + 1
    ask(c, "code")


def test_stub_has_the_same_contract():
    from helper_stub import HelperStub
    h = HelperStub()
    h.pair_phone()
    r = h.call("value_ask", {"kind": "password", "site": SITE})
    assert code_of(h.call, "value_release", {"id": r["id"]}) == "needs_approval"
    h.phone_value(r["id"], MARK)
    assert h.call("value_release", {"id": r["id"]}) == {"kind": "password", "site": SITE, "value": MARK}
    assert code_of(h.call, "value_release", {"id": r["id"]}) == "needs_approval"
    assert code_of(h.call, "value_ask", {"kind": "cvv", "site": SITE}) == "needs_approval"
    r = h.call("value_ask", {"kind": "password", "site": SITE})  # F1/N3: a used yes can't be released
    h.phone_value(r["id"], MARK)
    h.approvals[r["id"]]["used"] = True
    assert code_of(h.call, "value_release", {"id": r["id"]}) == "needs_approval"
