"""PLAN-pay2 P3: `handby secret fill` / `profile ask`. Fake helper, fake typer; nothing is typed for real.
Marker values only. Refused paths type nothing and release nothing; the front check runs BEFORE the release."""
import asyncio
import json
import logging

import pytest

from relay import buy, card, secret
from test_approvals import make_helper, phone_answers, until
from test_card import SHOP, FakeWin, typer
from test_desktop import Runner

PW, CODE, CVV = "Tr0ub4dor&3-marker", "482913", "737"
SITE = "smallshop.example"


async def rig(tmp_path, platform="win32", win=None, real=None):
    a, h, dev, _, sent = make_helper(tmp_path)
    if real:  # the REAL helper Core behind the same Approvals (F1: the stub hid how the phone really answers)
        a.helper, h, dev = real

    async def show(path, caption):
        pass
    b = buy.Buying(tmp_path, a, show)
    r = Runner()
    r.url = f"https://checkout.{SITE}/pay"
    c = card.Cards(tmp_path, a, b, store=object(), runner=r, platform=platform, win=win,
                   front_url=lambda: ("Safari", r.url), typer=typer(r))
    return secret.Secrets(c), c, a, h, dev, sent, b, r


async def phone(a, h, sent, dev, value, n=0):
    """The phone shows the n-th card, the user types `value` and Face ID signs it."""
    await until(lambda: len([m for m in sent if m["type"] == "approval_request"]) > n)
    card_ = [m for m in sent if m["type"] == "approval_request"][n]
    if card_["id"] in getattr(h, "values", {}):  # the stub only; the real phone POSTs /value (see the real-Core tests)
        h.values[card_["id"]]["value"] = value
    from helper_stub import fake_sig
    await a.on_phone_message(dev, json.dumps({"type": "approval_response", "id": card_["id"], "decision": "approve",
                                              "key_id": "k1", "sig": fake_sig(card_["payload"])}).encode())
    return card_


def releases(h):
    return [m for m, _ in h.calls if m == "value_release"]


def test_password_typed_on_windows_never_returned(tmp_path, caplog):
    async def run():
        w = FakeWin()
        s, c, a, h, dev, sent, *_ = await rig(tmp_path, win=w)
        caplog.set_level(logging.DEBUG)
        t = asyncio.create_task(s.fill("password", "www." + SITE))
        card_ = await phone(a, h, sent, dev, PW)
        out = await t
        assert out == {"ok": True, "kind": "password", "site": SITE}
        assert w.typed == [(7, PW)] and PW not in json.dumps(out)
        assert json.loads(card_["payload"])["params"] == {"kind": "password", "site": SITE}
        assert PW not in json.dumps(card_) and PW not in caplog.text
        assert PW not in json.dumps(a.audit.tail(50)) and PW not in json.dumps(h.audit_log if hasattr(h, "audit_log") else "")
        # asked once, typed once: a second fill asks the phone again (a new request), the old one is gone
        assert len(releases(h)) == 1
    asyncio.run(run())


def test_code_typed_on_mac(tmp_path):
    async def run():
        s, c, a, h, dev, sent, _, r = await rig(tmp_path, platform="darwin")
        t = asyncio.create_task(s.fill("code", SITE))
        await phone(a, h, sent, dev, CODE)
        out = await t
        assert out["ok"] and CODE not in json.dumps(out)
        assert "".join(x[-1] for x in r.calls[-len(card.chunks(CODE)):]) == CODE
    asyncio.run(run())


def test_front_check_runs_before_ask_and_release(tmp_path):
    async def run():
        w = FakeWin({**SHOP, "exe": "notepad.exe"})
        s, c, a, h, dev, sent, *_ = await rig(tmp_path, win=w)
        out = await s.fill("password", SITE)
        assert not out["ok"] and not sent and not releases(h) and w.typed == []
        assert not any(m == "value_ask" for m, _ in h.calls)  # the phone isn't even asked
        # the browser changes while Face ID is up: asked, but NOT released, nothing typed
        w.snaps = [dict(SHOP), {**SHOP, "url": "https://evil.example/"}]
        t = asyncio.create_task(s.fill("password", SITE))
        await phone(a, h, sent, dev, PW)
        out = await t
        assert not out["ok"] and not releases(h) and w.typed == [] and PW not in json.dumps(out)
    asyncio.run(run())


def test_prompt_up_types_nothing(tmp_path):
    async def run():
        w = FakeWin(prompts=(True,))
        s, c, a, h, dev, sent, *_ = await rig(tmp_path, win=w)
        out = await s.fill("code", SITE)
        assert not out["ok"] and "prompt" in out["reason"] and not sent and not releases(h)
    asyncio.run(run())


def test_denied_phone_releases_nothing(tmp_path):
    async def run():
        w = FakeWin()
        s, c, a, h, dev, sent, *_ = await rig(tmp_path, win=w)
        t = asyncio.create_task(s.fill("password", SITE))
        await until(lambda: any(m["type"] == "approval_request" for m in sent))
        cid = next(m for m in sent if m["type"] == "approval_request")["id"]
        await a.on_phone_message(dev, json.dumps({"type": "approval_response", "id": cid, "decision": "deny"}).encode())
        out = await t
        assert not out["ok"] and not releases(h) and w.typed == []
    asyncio.run(run())


def test_cvv_needs_a_payment_for_that_site(tmp_path):
    async def run():
        w = FakeWin()
        s, c, a, h, dev, sent, b, _ = await rig(tmp_path, win=w)
        assert not (await s.fill("cvv", SITE))["ok"]  # no --payment
        out = await s.fill("cvv", SITE, "nope")  # unknown payment: the helper refuses, nothing typed
        assert not out["ok"] and w.typed == [] and not releases(h)
        t = asyncio.create_task(b.pay("9.99", "CAD", "Shop", "4242", "Pen", site=SITE))
        await phone(a, h, sent, dev, None)
        pid = (await t)["payment_id"]
        out = await s.fill("cvv", "other.example", pid)  # another site's payment
        assert not out["ok"] and w.typed == []
        n = len([m for m in sent if m["type"] == "approval_request"])
        t = asyncio.create_task(s.fill("cvv", SITE, pid))
        await phone(a, h, sent, dev, CVV, n)
        assert (await t)["ok"] and w.typed == [(7, CVV)]
    asyncio.run(run())


@pytest.mark.parametrize("kind,val,key", [("email", {"email": "me@example.com"}, "email"),
                                          ("address", {"name": "A B", "line1": "1 Main St", "city": "Town"}, "address")])
def test_profile_ask_returns_text_and_types_nothing(tmp_path, kind, val, key):
    async def run():
        w = FakeWin()
        s, c, a, h, dev, sent, *_ = await rig(tmp_path, win=w)
        t = asyncio.create_task(s.ask(kind, SITE))
        await phone(a, h, sent, dev, val)
        want = val["email"] if kind == "email" else val  # the bare text, not {"email": {"email": ...}}
        assert await t == {"ok": True, "kind": kind, "site": SITE, key: want} and w.typed == []
    asyncio.run(run())


def test_no_helper_and_bad_kinds(tmp_path):
    async def run():
        from test_card import setup
        c, *_ = setup(tmp_path)  # no helper
        s = secret.Secrets(c)
        out = await s.fill("password", SITE)
        assert not out["ok"] and "helper" in out["reason"]
        for bad in (lambda: s.fill("number", SITE), lambda: s.ask("password", SITE)):
            with pytest.raises(ValueError):
                await bad()
        s.cards.platform = "linux"
        assert not (await s.ask("email", SITE))["ok"]
    asyncio.run(run())


def test_typing_failure_text_has_no_value(tmp_path):
    async def run():
        w = FakeWin(typed_out=RuntimeError(PW))
        s, c, a, h, dev, sent, *_ = await rig(tmp_path, win=w)
        t = asyncio.create_task(s.fill("password", SITE))
        await phone(a, h, sent, dev, PW)
        out = await t
        assert not out["ok"] and PW not in json.dumps(out)
    asyncio.run(run())


def test_cli_parses_and_routes():
    from bin import handby  # noqa: F401  (the commands exist)
    p = handby.parser()
    assert p.parse_args(["secret", "fill", "cvv", "--site", "a.com"]).rest == ["fill", "cvv", "--site", "a.com"]
    assert p.parse_args(["profile", "ask", "email", "--site", "a.com"]).cmd == "profile"


# ---- F1: the REAL helper Core. The phone answers with POST /value ONLY (no LiveKit approval_response) ----
def real_core(tmp_path):
    from test_helper_core import Clock, Phone, own, pair
    from relay.helper.core import Core
    c = Core(tmp_path / "data", {"pc_name": "pc", "mode": "daemon", "platform": "win32", "pair_mode": "lan",
                                 "cert_fp": "ab", "lk_phone_url": "ws://192.168.1.2:7880"}, clock=Clock())
    phone, dev, sec = pair(c)
    c.dispatch("phone_card_set", {"enabled": True}, "admin")

    class Helper:  # what relay.helper_api's client gives the relay: the owner role
        def call(self, m, a=None):
            return own(c, m, a or {})
    return c, phone, dev, sec, Helper()


async def pump(c, a, stop):
    """The relay's `events` long-poll: every helper event goes to Approvals.on_event."""
    seen = 0
    while not stop.is_set():
        for ev in [e for e in c.events if e["seq"] > seen]:
            seen = ev["seq"]
            a.on_event(ev)
        await asyncio.sleep(0.01)


def test_real_core_phone_answers_with_post_value_only(tmp_path):
    async def run():
        c, phone, dev, sec, hp = real_core(tmp_path)
        w = FakeWin()
        s, cd, a, _, _, sent, *_ = await rig(tmp_path, win=w, real=(hp, None, dev))
        stop = asyncio.Event()
        pt = asyncio.create_task(pump(c, a, stop))
        t = asyncio.create_task(s.fill("password", SITE))
        await until(lambda: any(m["type"] == "approval_request" for m in sent))
        m = next(m for m in sent if m["type"] == "approval_request")
        c.dispatch("phone_value", {"secret": sec, "id": m["id"], "key_id": phone.key_id, "sig": phone.sign(m["payload"]),
                                   "value": PW}, "web")
        out = await asyncio.wait_for(t, 5)
        stop.set()
        await pt
        assert out == {"ok": True, "kind": "password", "site": SITE} and w.typed == [(7, PW)]
        assert PW not in json.dumps(c.events) and PW not in json.dumps(out)
    asyncio.run(run())


def test_real_core_livekit_answer_first_is_fail_safe(tmp_path):
    """The old (wrong) order: approval_response over LiveKit before /value. Nothing typed; the value is lost, not leaked."""
    async def run():
        c, phone, dev, sec, hp = real_core(tmp_path)
        w = FakeWin()
        s, cd, a, _, _, sent, *_ = await rig(tmp_path, win=w, real=(hp, None, dev))
        t = asyncio.create_task(s.fill("password", SITE))
        await until(lambda: any(m["type"] == "approval_request" for m in sent))
        m = next(m for m in sent if m["type"] == "approval_request")
        await a.on_phone_message(dev, json.dumps({"type": "approval_response", "id": m["id"], "decision": "approve",
                                                  "key_id": phone.key_id, "sig": phone.sign(m["payload"])}).encode())
        out = await asyncio.wait_for(t, 5)
        assert not out["ok"] and w.typed == []
        with pytest.raises(Exception):  # the late /value is refused: already answered
            c.dispatch("phone_value", {"secret": sec, "id": m["id"], "key_id": phone.key_id,
                                       "sig": phone.sign(m["payload"]), "value": PW}, "web")
    asyncio.run(run())


def test_each_command_takes_only_its_own_verb():
    for argv, group in ((["ask", "email", "--site", "x.example"], "secret"),
                        (["fill", "password", "--site", "x.example"], "profile")):
        with pytest.raises(SystemExit):
            secret.cli(argv, group)
