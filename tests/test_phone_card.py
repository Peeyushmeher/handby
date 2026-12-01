"""O-0187: a one-time card typed on the iPhone goes straight to the safety helper (helper memory only), and is
released field by field only for a Face ID-signed payment that names a website. Attack tests: the agent is the
owner role and tries every way to get it."""
import json
import logging
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_helper_core import Clock, Phone, code_of, own, pair, signed_yes  # noqa: E402

from relay.helper import web  # noqa: E402
from relay.helper.core import CARD_NONCE_S, CARD_ONCE_S, Core  # noqa: E402

NUM, CVC = "4242424242424242", "737"
CARD = {"number": "4242 4242 4242 4242", "exp": "12/30", "name": "Test Person", "cvc": CVC}


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    c = Core(tmp_path / "data", {"pc_name": "pc", "mode": "daemon", "platform": "darwin", "pair_mode": "lan",
                                 "cert_fp": "ab", "lk_phone_url": "ws://192.168.1.2:7880"}, clock=clock)
    phone, dev, secret = pair(c)
    c.dispatch("phone_card_set", {"enabled": True}, "admin")
    return c, clock, phone, dev, secret


def wcall(c, m, a):
    return c.dispatch(m, a, "web")


def send_card(c, secret, **over):
    nonce = wcall(c, "phone_card_nonce", {"secret": secret})["nonce"]
    return wcall(c, "phone_card", {"secret": secret, "nonce": nonce, **CARD, **over})


def paid(c, phone, dev, site="shop.example", card="4242"):
    args = {"total": "5", "currency": "CAD", "merchant": "Shop", "card": card, "item": "socks"}
    if site:
        args["site"] = site
    p = own(c, "pay_create", args)
    assert signed_yes(c, phone, dev, p["id"])["decision"] == "approved"
    return p["id"]


def test_off_by_default_and_admin_only(tmp_path):
    c = Core(tmp_path / "d", {"mode": "daemon", "platform": "darwin", "cert_fp": "ab"}, clock=Clock())
    _, _, secret = pair(c)
    assert own(c, "status")["phone_card"] is False
    assert code_of(wcall, c, "phone_card_nonce", {"secret": secret}) == "not_found"
    assert wcall(c, "phone_token", {"secret": secret})["phone_card"] is False
    # the agent (owner) can't switch it on
    assert code_of(own, c, "phone_card_set", {"enabled": True}) == "forbidden"
    c.dispatch("phone_card_set", {"enabled": True}, "admin")
    assert wcall(c, "phone_token", {"secret": secret})["phone_card"] is True


@pytest.mark.parametrize("cfg", [{"platform": "win32"}, {"mode": "inprocess"}, {"pair_mode": "tailscale"},
                                 {"cert_fp": ""}])
def test_refused_off_mac_inprocess_or_unpinned(tmp_path, cfg):
    base = {"mode": "daemon", "platform": "darwin", "pair_mode": "lan", "cert_fp": "ab"}
    c = Core(tmp_path / "d", {**base, **cfg}, clock=Clock())
    _, _, secret = pair(c)
    c.dispatch("phone_card_set", {"enabled": True}, "admin")
    assert code_of(wcall, c, "phone_card_nonce", {"secret": secret}) == "not_found"
    assert wcall(c, "phone_token", {"secret": secret})["phone_card"] is False


def test_refused_with_an_imported_cert(env):
    c, *_, secret = env
    c.st["tls_imported"] = True  # admin_import moved the pre-P6 cert in (review edit 8)
    assert code_of(wcall, c, "phone_card_nonce", {"secret": secret}) == "not_found"


def test_one_time_card_full_flow(env):
    c, clock, phone, dev, secret = env
    r = send_card(c, secret)
    assert r == {"last4": "4242", "exp": "12/30", "until": int(clock.t + CARD_ONCE_S)}
    assert {"last4": "4242", "exp": "12/30", "once": True, "until": r["until"]} in own(c, "status")["cards"]
    assert not (c.data / "cards.json").exists()  # never on disk
    pid = paid(c, phone, dev)
    got = {f: own(c, "card_release", {"payment_id": pid, "field": f})["value"]
           for f in ("number", "expiry", "name", "cvc")}
    assert got == {"number": NUM, "expiry": "12/30", "name": "Test Person", "cvc": CVC}
    assert not [x for x in own(c, "status")["cards"] if x.get("once")]  # all out: gone
    assert code_of(own, c, "card_release", {"payment_id": pid, "field": "number"}) == "conflict"


def test_bound_to_one_payment(env):
    c, _, phone, dev, secret = env
    send_card(c, secret)
    a, b = paid(c, phone, dev), paid(c, phone, dev)
    own(c, "card_release", {"payment_id": a, "field": "number"})
    assert code_of(own, c, "card_release", {"payment_id": b, "field": "number"}) == "conflict"


def test_no_site_no_release(env):
    c, _, phone, dev, secret = env
    send_card(c, secret)
    pid = paid(c, phone, dev, site="")
    assert code_of(own, c, "card_release", {"payment_id": pid, "field": "number"}) == "bad_request"


def test_site_in_the_signed_summary(env):
    c, _, phone, dev, _ = env
    p = own(c, "pay_create", {"total": "5", "currency": "CAD", "merchant": "Amazon", "card": "4242",
                              "item": "socks", "site": "evil.example.com"})
    assert "at evil.example.com (Amazon)" in json.loads(p["payload"])["summary"]


def test_agent_cannot_release_without_face_id(env):
    c, _, phone, dev, secret = env
    send_card(c, secret)
    p = own(c, "pay_create", {"total": "5", "currency": "CAD", "merchant": "S", "card": "4242", "item": "i",
                              "site": "shop.example"})
    assert code_of(own, c, "card_release", {"payment_id": p["id"], "field": "number"}) == "needs_approval"
    # a forged signature doesn't approve it
    assert code_of(own, c, "approval_respond", {"id": p["id"], "decision": "approve", "device_id": dev,
                                                "via": "phone", "key_id": phone.key_id,
                                                "sig": Phone().sign(p["payload"])}) == "denied"
    assert code_of(own, c, "card_release", {"payment_id": p["id"], "field": "number"}) == "needs_approval"


def test_agent_cannot_use_the_phone_routes(env):
    c, *_, secret = env
    assert code_of(own, c, "phone_card_nonce", {"secret": secret}) == "forbidden"
    assert code_of(own, c, "phone_card", {"secret": secret, "nonce": "x", **CARD}) == "forbidden"


def test_nonce_one_use_per_device_and_expires(env):
    c, clock, _, _, secret = env
    n = wcall(c, "phone_card_nonce", {"secret": secret})["nonce"]
    wcall(c, "phone_card", {"secret": secret, "nonce": n, **CARD})
    assert code_of(wcall, c, "phone_card", {"secret": secret, "nonce": n, **CARD}) == "bad_request"  # replay
    n = wcall(c, "phone_card_nonce", {"secret": secret})["nonce"]
    clock.t += CARD_NONCE_S + 1
    assert code_of(wcall, c, "phone_card", {"secret": secret, "nonce": n, **CARD}) == "bad_request"
    # another phone's nonce can't be used with this bearer: only one phone per PC, so fake a nonce for another dev
    c.card_nonces["other"] = ("someone-else", clock.t + 60)
    assert code_of(wcall, c, "phone_card", {"secret": secret, "nonce": "other", **CARD}) == "bad_request"
    assert code_of(wcall, c, "phone_card_nonce", {"secret": "wrong"}) == "forbidden"


def test_expiry_stop_and_switch_off_forget_it(env):
    c, clock, _, _, secret = env
    send_card(c, secret)
    clock.t += CARD_ONCE_S + 1
    assert not [x for x in own(c, "status")["cards"] if x.get("once")]
    send_card(c, secret)
    own(c, "stop", {})
    assert not c.once_cards
    c.dispatch("resume", {}, "admin")
    send_card(c, secret)
    c.dispatch("phone_card_set", {"enabled": False}, "admin")
    assert not c.once_cards


def test_bad_input_never_echoes_the_number(env):
    c, *_, secret = env
    for over in ({"number": "4242424242424241"}, {"exp": "13/30"}, {"exp": "01/20"}, {"name": " "},
                 {"cvc": "12"}):
        with pytest.raises(Exception) as e:
            send_card(c, secret, **over)
        assert "424242424242" not in str(e.value)


def test_saved_card_has_no_cvc(env):
    c, _, phone, dev, _ = env
    own(c, "card_add", {"number": "5555555555554444", "exp": "12/30", "name": "P"})
    pid = paid(c, phone, dev, card="4444")
    assert own(c, "card_release", {"payment_id": pid, "field": "number"})["value"] == "5555555555554444"
    assert code_of(own, c, "card_release", {"payment_id": pid, "field": "cvc"}) == "not_found"


def test_no_leak_in_audit_state_events_logs(env, caplog):
    c, _, phone, dev, secret = env
    caplog.set_level(logging.DEBUG)
    send_card(c, secret)
    pid = paid(c, phone, dev)
    own(c, "card_release", {"payment_id": pid, "field": "number"})
    own(c, "stop", {})
    blob = "".join(p.read_text(encoding="utf-8", errors="replace") for p in c.data.rglob("*") if p.is_file())
    blob += json.dumps(own(c, "status")) + json.dumps(own(c, "events", {"after": 0})) + caplog.text
    assert NUM not in blob and "4242 4242" not in blob and '"737"' not in blob


def test_web_routes(env):
    c, *_, secret = env
    f = web.Fails()
    st, out = web.respond(c, f, "1.2.3.4", "POST", "/card_nonce", f"Bearer {secret}", b"")
    assert st == 200 and out["nonce"]
    body = json.dumps({"nonce": out["nonce"], **CARD}).encode()
    st, out = web.respond(c, f, "1.2.3.4", "POST", "/card", f"Bearer {secret}", body)
    assert st == 200 and out["last4"] == "4242"
    st, out = web.respond(c, f, "1.2.3.4", "POST", "/card", f"Bearer {secret}", body)
    assert st == 400 and "4242" not in json.dumps(out)
    assert web.respond(c, f, "1.2.3.4", "GET", "/card", f"Bearer {secret}", b"")[0] == 404


def test_admin_command_switches_it_without_a_restart(tmp_path):
    from relay.helper import admin
    c = Core(tmp_path / "d", {"mode": "daemon", "platform": "darwin", "cert_fp": "ab"}, clock=Clock())

    class AsAdmin:
        def call(self, m, a=None):
            return c.dispatch(m, a or {}, "admin")

    class AsOwner:
        def call(self, m, a=None):
            return c.dispatch(m, a or {}, "owner")

    out = []
    assert admin.run(["phone-card", "on"], h=AsAdmin(), out=out.append) == 0 and c.st["phone_card"] is True
    assert admin.run(["phone-card"], h=AsAdmin(), out=out.append) == 1
    assert admin.run(["phone-card", "off"], h=AsOwner(), out=out.append) == 1 and c.st["phone_card"] is True
    assert "administrator" in out[-1]
    assert admin.run(["phone-card", "off"], h=AsAdmin(), out=out.append) == 0 and c.st["phone_card"] is False


def test_e2e_relay_types_the_phone_card_only_on_the_site(env):
    """The relay's real fill path (relay/card.py) against the real helper core, with a fake typer and browser."""
    import asyncio
    from types import SimpleNamespace

    from relay.card import chunks, Cards
    c, _, phone, dev, secret = env
    send_card(c, secret)
    pid = paid(c, phone, dev)
    owner = SimpleNamespace(call=lambda m, a=None: c.dispatch(m, a or {}, "owner"))
    audit = SimpleNamespace(write=lambda *a, **k: None)
    approvals = SimpleNamespace(helper=owner, halted=False, audit=audit)
    buying = SimpleNamespace(ledger=lambda: owner.call("ledger"))
    typed, front = [], ["Safari", "https://www.shop.example/checkout"]

    def typer(argv, script):  # SEC C2: the value is in the stdin script, never a process argument
        assert not any(v in a for v in (NUM, CVC, "Test Person") for a in argv)
        typed.append(json.loads(re.search(r'var CARD_TEXT = (".*?");\n', script).group(1)))
        return json.dumps({"ok": True})
    from test_desktop import Runner  # O-0221: the faked window list (no prompt up)
    cards = Cards(c.data.parent / "home", approvals, buying, platform="darwin", front_url=lambda: tuple(front),
                  typer=typer, runner=Runner())
    front[1] = "http://shop.example/checkout"  # not https: refused, nothing used up
    assert asyncio.run(cards.fill("number", pid))["ok"] is False and not typed
    front[1] = "https://shop.example/checkout"
    for f in ("number", "expiry", "name", "cvc"):
        assert asyncio.run(cards.fill(f, pid))["ok"] is True
    assert typed == [c for v in (NUM, "12/30", "Test Person", CVC) for c in chunks(v)]  # 8 characters per script
    assert [x for x in cards.list() if x.get("once")] == []


# ---------- SEC-REVIEW.md (hb-review-2) fixes ----------

def test_c1_only_the_admin_pair_qr_says_card_ok(env, tmp_path):
    c, *_ = env
    assert c.dispatch("pair_code", {}, "admin")["card_ok"] is True
    c.st["tls_imported"] = True
    assert c.dispatch("pair_code", {}, "admin")["card_ok"] is False
    from relay.pairing import pair_link
    assert "card=1" in pair_link("lan", "https://h.test:1", "c", "ab" * 32, "pc", card=True)
    assert "card=" not in pair_link("lan", "https://h.test:1", "c", "ab" * 32, "pc")


def test_c1_admin_pair_tool_puts_card_in_the_qr(tmp_path):
    from relay.helper import admin
    c = Core(tmp_path / "d", {"mode": "daemon", "platform": "darwin", "pair_mode": "lan", "cert_fp": "ab"},
             clock=Clock())
    out = []

    class AsAdmin:
        def call(self, m, a=None):
            return c.dispatch(m, a or {}, "admin")
    admin.pair(AsAdmin(), ask=lambda q: "no", out=out.append, clock=iter([0, 999]).__next__, sleep=lambda s: None,
               wait_s=1)
    assert any("card=1" in line for line in out)


def test_c1_a_phone_paired_by_an_agent_made_code_gets_no_card(tmp_path):
    c = Core(tmp_path / "d", {"mode": "daemon", "platform": "darwin", "pair_mode": "lan", "cert_fp": "ab"},
             clock=Clock())
    code = c.dispatch("pair_code", {}, "owner")["code"]  # the very first pairing: open to the owner (the agent)
    assert "card_ok" not in c.dispatch("status", {}, "owner")
    r = c.dispatch("phone_pair", {"code": code, "device_name": "x", "key_id": Phone().key_id, "pub": Phone().pub},
                   "web")
    c.dispatch("phone_card_set", {"enabled": True}, "admin")
    assert code_of(wcall, c, "phone_card_nonce", {"secret": r["secret"]}) == "not_found"
    assert wcall(c, "phone_token", {"secret": r["secret"]})["phone_card"] is False


def test_c2_card_values_never_on_argv(env):
    """number, cvc etc. go to osascript on stdin (the script), never as a process argument."""
    from relay import card as cardmod
    argv, script = cardmod.card_cmd("shop.example", NUM[:8])
    assert NUM[:8] not in " ".join(argv) and '"site": "shop.example"' in argv[-1] and NUM[:8] in script
    assert "keystroke" in script and "https" in script
    argv, script = cardmod.card_cmd("shop.example", 'A "B" \\ C\nD')
    assert r'var CARD_TEXT = "A \"B\" \\ C D";' in script  # a JSON string in the script, no line break


def test_c3_resending_the_same_card_keeps_its_payment(env):
    c, _, phone, dev, secret = env
    send_card(c, secret)
    a, b = paid(c, phone, dev), paid(c, phone, dev, site="evil.example")
    own(c, "card_release", {"payment_id": a, "field": "number"})
    send_card(c, secret)  # the phone sends it again
    assert code_of(own, c, "card_release", {"payment_id": b, "field": "cvc"}) == "conflict"
    assert own(c, "card_release", {"payment_id": a, "field": "cvc"})["value"] == CVC


@pytest.mark.parametrize("over", [{"number": "٤٢٤٢٤٢٤٢٤٢٤٢٤٢٤٢"}, {"number": "424242424242424²"},
                                  {"cvc": "٧٣٧"}, {"exp": "١٢/٣٠"}])
def test_c4_only_ascii_digits(env, over):
    c, *_, secret = env
    with pytest.raises(Exception) as e:
        send_card(c, secret, **over)
    assert getattr(e.value, "code", "") == "bad_request"


def test_c4_card_add_only_ascii_digits(env):
    c, *_ = env
    assert code_of(own, c, "card_add", {"number": "٤٢٤٢٤٢٤٢٤٢٤٢٤٢٤٢", "exp": "12/30", "name": "P"}) == "bad_request"
    assert code_of(own, c, "card_add", {"number": "424242424242424²", "exp": "12/30", "name": "P"}) == "bad_request"


def test_c5_a_payment_approved_before_the_card_came_cannot_take_it(env):
    c, clock, phone, dev, secret = env
    old = paid(c, phone, dev, site="evil.example")
    clock.t += 300
    send_card(c, secret)
    assert code_of(own, c, "card_release", {"payment_id": old, "field": "cvc"}) == "not_found"
    assert code_of(own, c, "card_release", {"payment_id": old, "field": "number"}) == "not_found"  # no saved card
    new = paid(c, phone, dev)
    assert own(c, "card_release", {"payment_id": new, "field": "number"})["value"] == NUM


def test_c6_a_wrong_bearer_counts_as_a_failure(env):
    c, *_ = env
    f = web.Fails()
    for _ in range(web.FAILS_PER_MIN):
        assert web.respond(c, f, "9.9.9.9", "POST", "/card_nonce", "Bearer nope", b"")[0] == 401
    assert web.respond(c, f, "9.9.9.9", "POST", "/card_nonce", "Bearer nope", b"")[0] == 429
