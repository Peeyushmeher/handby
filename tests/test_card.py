"""O-0139 card fallback (shops with no saved card): the user's own card in the OS store (macOS Keychain / Windows
Credential Manager via keyring), typed into the checkout by the relay only after a Face ID payment for that card.
The number never comes back to the agent, and is never in a log or a Handby file. Fake card numbers only."""
import asyncio
import json
import os
import re
import time

import pytest

from relay import buy, card
from test_approvals import make
from test_desktop import Runner, answer, phone

TEST_CARD = "4242424242424242"  # a published test number (Luhn-valid)


def tail(r, value):
    """What the last fill typed: its chunks (8 characters per script) joined."""
    return "".join(x[-1] for x in r.calls[-len(card.chunks(value)):])


def typer(r, out=None):
    """Cards' typer on the Mac: the faked JS_GUARD card call (r.calls gets ["card", site, chunk]); `out` = a fixed
    answer instead. SEC C2: the value is never on argv."""
    def t(argv, script):
        assert TEST_CARD not in " ".join(argv) and "12/30" not in " ".join(argv)
        if out is not None:
            r.script = script
            r.calls.append(["card", json.loads(argv[-1])["site"],
                            json.loads(re.search(r'var CARD_TEXT = (".*?");\n', script).group(1))])
            return out
        return r.card_typer(argv, script)
    return t


class Store:
    """Stands in for keyring (the OS store)."""

    def __init__(self):
        self.items = {}

    def set_password(self, service, user, secret):
        self.items[(service, user)] = secret

    def get_password(self, service, user):
        return self.items.get((service, user))

    def delete_password(self, service, user):
        self.items.pop((service, user), None)


def setup(tmp_path, platform="darwin"):
    a, _, sent = make(tmp_path)

    async def show(path, caption):
        pass
    b = buy.Buying(tmp_path, a, show)
    s, r = Store(), Runner()
    c = card.Cards(tmp_path, a, b, store=s, runner=r, platform=platform, typer=typer(r),
                   front_url=lambda: ("Safari", "https://checkout.smallshop.example/pay"))  # O-0138 S2
    return c, a, b, s, r, sent


def test_add_validates_and_keeps_only_last4_in_handby_files(tmp_path):
    c, a, _, s, _, _ = setup(tmp_path)
    for bad in ({"number": "4242424242424241"}, {"number": "12"}, {"exp": "13/30"}, {"exp": "1230"}, {"name": ""}):
        with pytest.raises(ValueError):
            c.add(**{"number": TEST_CARD, "exp": "12/30", "name": "A Tester", **bad})
    out = c.add("4242 4242 4242 4242", "12/30", "A Tester")
    assert out == {"last4": "4242", "exp": "12/30"} and c.list() == [out]
    assert json.loads(next(iter(s.items.values())))["number"] == TEST_CARD
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert TEST_CARD not in f.read_text(encoding="utf-8", errors="ignore"), f  # not in our files or the audit
    c.remove("4242")
    assert c.list() == [] and s.items == {}


def test_fill_needs_a_face_id_payment_for_that_card_and_never_returns_the_number(tmp_path):
    async def run():
        c, a, b, _, r, sent = setup(tmp_path)
        c.add(TEST_CARD, "12/30", "A Tester")
        assert (await c.fill("number", "no-such-payment"))["ok"] is False and r.calls == []
        k = await phone(a)
        job = asyncio.create_task(b.pay("9.99", "CAD", "Small Shop", "4242", "Socks", site="smallshop.example"))
        await answer(a, sent, k)
        pid = (await job)["payment_id"]
        out = await c.fill("number", pid)
        assert out == {"ok": True, "field": "number", "card": "4242"} and TEST_CARD not in json.dumps(out)
        assert tail(r, TEST_CARD) == TEST_CARD  # typed into the page by the relay, not via the agent
        assert (await c.fill("number", pid))["ok"] is False  # once per field per payment
        assert (await c.fill("expiry", pid))["ok"] and tail(r, "12/30") == "12/30"
        assert (await c.fill("name", pid))["ok"] and tail(r, "A Tester") == "A Tester"
        with pytest.raises(ValueError):
            await c.fill("cvv", pid)  # the security code is never stored
        assert TEST_CARD not in (tmp_path / "audit.log").read_text(encoding="utf-8")
    asyncio.run(run())


def test_fill_refuses_another_card_old_payments_and_stop(tmp_path):
    async def run():
        c, a, b, _, r, sent = setup(tmp_path)
        c.add(TEST_CARD, "12/30", "A Tester")
        k = await phone(a)
        job = asyncio.create_task(b.pay("5", "CAD", "Shop", "1111", "Pen", site="smallshop.example"))  # another card
        await answer(a, sent, k)
        pid = (await job)["payment_id"]
        assert "1111" in (await c.fill("number", pid))["reason"]
        job = asyncio.create_task(b.pay("5", "CAD", "Shop", "4242", "Pen", site="smallshop.example"))
        await answer(a, sent, k)
        pid = (await job)["payment_id"]
        b.approved[pid]["t"] -= card.FILL_WINDOW_S + 1  # the approval is too old
        assert "expired" in (await c.fill("number", pid))["reason"]
        a.kill()
        assert (await c.fill("name", pid))["ok"] is False and r.calls == []
    asyncio.run(run())


def test_linux_stores_but_does_not_type(tmp_path):
    async def run():
        c, a, b, _, r, sent = setup(tmp_path, platform="linux")
        c.add(TEST_CARD, "12/30", "A Tester")
        assert "Mac or Windows" in (await c.fill("number", "x"))["reason"] and r.calls == []
    asyncio.run(run())


def test_http_card_routes_are_guarded_and_never_echo_the_number(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from relay import main
    from relay.config import Config, NetworkConfig
    from test_approvals import wiring

    async def run():
        w = wiring(tmp_path)

        async def show(path, caption):
            pass
        w.buying = buy.Buying(tmp_path, w.approvals, show)
        w.cards = card.Cards(tmp_path, w.approvals, w.buying, store=Store(), runner=Runner(), platform="darwin")
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            body = {"number": TEST_CARD, "exp": "12/30", "name": "A Tester"}
            assert (await c.post("/setup/card", json=body, headers={"Origin": "https://evil.example"})).status == 403
            r = await c.post("/setup/card", json={**body, "number": "4242424242424241"})
            assert r.status == 400 and TEST_CARD[:12] not in await r.text()
            r = await c.post("/setup/card", json=body)
            assert r.status == 200 and TEST_CARD not in await r.text() and (await r.json())["cards"][0]["last4"] == "4242"
            assert (await (await c.get("/setup/status")).text()).count(TEST_CARD) == 0
            r = await c.post("/card/fill", json={"field": "number", "payment_id": "x"})
            assert (await r.json())["ok"] is False
            assert (await c.post("/setup/card", json={"remove": "4242"})).status == 200 and w.cards.list() == []
        finally:
            await c.close()
    asyncio.run(run())


def test_s3_forget_all_deletes_every_saved_card_from_the_os_store(tmp_path):
    """O-0138 S3: uninstall --purge used to leave the number in Keychain / Credential Manager."""
    c, a, b, s, r, sent = setup(tmp_path)
    c.add(TEST_CARD, "12/30", "A Tester")
    c.add("5555555555554444", "01/29", "A Tester")
    assert len(s.items) == 2
    assert card.forget_all(tmp_path, store=s) == (2, 0)
    assert s.items == {} and card.Cards(tmp_path, a, b, store=s).list() == []


def test_s3_uninstall_purge_calls_it_before_deleting_the_home(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("cli_s3", Path(__file__).resolve().parents[1] / "bin" / "handby.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    src = Path(cli.__file__).read_text(encoding="utf-8")
    body = src[src.index("def cmd_uninstall"):src.index("def vendor_uninstall")]
    assert body.index("forget_all") < body.index("shutil.rmtree(cfg.home")


def test_s2_card_fill_only_types_into_the_shop_the_payment_named(tmp_path):
    """O-0138 S2: approve CAD 22.50 at a shop, then focus TextEdit / a terminal / an attacker's form: refused."""
    async def run():
        c, a, b, _, r, sent = setup(tmp_path)
        c.add(TEST_CARD, "12/30", "A Tester")
        k = await phone(a)
        job = asyncio.create_task(b.pay("22.50", "CAD", "Small Shop", "4242", "Socks", site="smallshop.example"))
        card_msg = await answer(a, sent, k)
        assert card_msg["params"]["site"] == "smallshop.example"  # shown on the Face ID card, and signed
        pid = (await job)["payment_id"]
        for front in (("TextEdit", ""), ("Terminal", ""), ("Safari", "https://evil.example/form"),
                      ("Safari", "https://smallshop.example.evil.example/x"), ("Google Chrome", "")):
            c.front_url = lambda f=front: f
            out = await c.fill("number", pid)
            assert out["ok"] is False and r.calls == [], front
        c.front_url = lambda: ("Google Chrome", "https://www.smallshop.example/checkout")
        assert (await c.fill("number", pid))["ok"]
        # a payment with no site can't be filled from the saved card
        job = asyncio.create_task(b.pay("3", "CAD", "Shop", "4242", "Pen"))
        await answer(a, sent, k)
        pid2 = (await job)["payment_id"]
        assert "site" in (await c.fill("number", pid2))["reason"]
        with pytest.raises(ValueError):
            await b.pay("3", "CAD", "Shop", "4242", "Pen", site="not a domain")
    asyncio.run(run())


def test_s2_front_browser_url_is_read_natively():
    calls = []
    def runner(argv):
        calls.append(argv)
        return "Safari\thttps://shop.example/x\n"
    assert card.front_browser_url(runner) == ("Safari", "https://shop.example/x")
    assert calls[0][0] == "osascript"


def test_b1_a_forged_ledger_row_types_nothing(tmp_path):
    """O-0138 final B1, probe2: write payment_id 'forged' with site attacker.example to buys.json -> card typed."""
    async def run():
        c, a, b, _, r, sent = setup(tmp_path)
        c.add(TEST_CARD, "12/30", "A Tester")
        (tmp_path / "buys.json").write_text(json.dumps([{"payment_id": "forged", "site": "attacker.example",
                                                         "card": "4242", "t": int(time.time()), "total": "1",
                                                         "currency": "CAD", "merchant": "x", "item": "x"}]),
                                           encoding="utf-8")
        c.front_url = lambda: ("Safari", "https://attacker.example/checkout")
        out = await c.fill("number", "forged")
        assert out["ok"] is False and r.calls == []
        # a real Face ID payment still works, and only through what the relay holds in memory
        k = await phone(a)
        job = asyncio.create_task(b.pay("5", "CAD", "Shop", "4242", "Pen", site="smallshop.example"))
        await answer(a, sent, k)
        pid = (await job)["payment_id"]
        c.front_url = lambda: ("Safari", "https://smallshop.example/pay")
        assert (await c.fill("number", pid))["ok"]
        from relay import approvals as ap
        assert "buys.json" in ap.WATCHED
    asyncio.run(run())


def test_b2_the_site_is_rechecked_in_the_same_script_that_types(tmp_path):
    """Final B2: the agent switches the front window between the URL check and the keystrokes."""
    async def run():
        c, a, b, _, r, sent = setup(tmp_path)
        c.add(TEST_CARD, "12/30", "A Tester")
        k = await phone(a)
        job = asyncio.create_task(b.pay("5", "CAD", "Shop", "4242", "Pen", site="smallshop.example"))
        await answer(a, sent, k)
        pid = (await job)["payment_id"]
        c.typer = typer(r, json.dumps({"offsite": "TextEdit"}))  # switched just before typing
        out = await c.fill("number", pid)
        assert out["ok"] is False and "TextEdit" in out["reason"]
        script, site, value = r.script, r.calls[-1][-2], r.calls[-1][-1]  # refused at the first chunk
        assert "keystroke" in script and "frontURL" in script and site == "smallshop.example" and value == TEST_CARD[:8]
        assert any(e["event"] == "card_fill_refused" for e in a.audit.tail(10))
    asyncio.run(run())


# ---------- P6 helper mode: the number is in the helper; one field, once, after a signed payment ----------

def test_p6_card_fill_releases_one_field_after_a_signed_payment_only(tmp_path):
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)

        async def show(path, caption):
            pass
        b = buy.Buying(tmp_path, a, show)
        front = ["Safari", "https://shop.example.com/checkout"]
        r = Runner()
        r.url = front[1]
        c = card.Cards(tmp_path, a, b, store=object(), runner=r, platform="darwin", front_url=lambda: tuple(front),
                       typer=typer(r))
        assert c.add(TEST_CARD, "12/30", "Sam Doe") == {"last4": "4242", "exp": "12/30"}
        assert c.list() == [{"last4": "4242", "exp": "12/30"}] and not (tmp_path / "cards.json").exists()
        t = asyncio.create_task(b.pay("9.99", "CAD", "Amazon", "4242", "Kleenex", site="shop.example.com"))
        await phone_answers(a, sent, dev)
        pid = (await t)["payment_id"]
        front[:] = ["Terminal", ""]
        out = await c.fill("number", pid)
        assert not out["ok"] and not any(m == "card_release" for m, _ in h.calls)  # checked before release
        front[:] = ["Safari", "https://shop.example.com/checkout"]
        out = await c.fill("number", pid)
        assert out == {"ok": True, "field": "number", "card": "4242"} and TEST_CARD not in json.dumps(out)
        assert tail(r, TEST_CARD) == TEST_CARD  # typed, never returned
        assert not (await c.fill("number", pid))["ok"]  # each field once (the helper's record)
        sent.clear()
        t = asyncio.create_task(a.request("confirm_item", {}, "x"))
        await until_card(sent)
        tap = next(m for m in sent if m["type"] == "approval_request")
        await a.on_phone_message(dev, json.dumps({"type": "approval_response", "id": tap["id"],
                                                  "decision": "approve"}).encode())
        assert (await t)["decision"] == "approved"
        assert not (await c.fill("number", tap["id"]))["ok"]  # a tier-1 tap is never card proof
        c.remove("4242")
        assert c.list() == []
    asyncio.run(run())


async def until_card(sent):
    from test_approvals import until
    await until(lambda: any(m["type"] == "approval_request" for m in sent))


# ---------- Windows (relay/wintype.py): every Win32 / PowerShell call faked, nothing is typed for real ----------

SHOP = {"hwnd": 7, "exe": "chrome.exe", "url": "https://checkout.smallshop.example/pay", "focus": False}


class FakeWin:
    """snapshot() returns the next queued snapshot (the last one repeats); type_text records what was typed."""

    def __init__(self, *snaps, typed_out="", prompts=(False,)):
        self.snaps, self.typed, self.typed_out = list(snaps) or [dict(SHOP)], [], typed_out
        self.prompts = list(prompts)  # O-0221: UAC / credential box up? (the last one repeats)

    def prompt_up(self):
        return self.prompts.pop(0) if len(self.prompts) > 1 else self.prompts[0]

    def snapshot(self):
        return self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]

    def type_text(self, hwnd, text):
        if isinstance(self.typed_out, Exception):
            raise self.typed_out
        self.typed.append((hwnd, text))
        return self.typed_out


def fresh(tmp_path):
    d = tmp_path / f"case{len(list(tmp_path.iterdir()))}"
    d.mkdir()
    return d


async def win_paid(tmp_path, win):
    c, a, b, s, r, sent = setup(tmp_path, platform="win32")
    c._win = win
    c.add(TEST_CARD, "12/30", "A Tester")
    k = await phone(a)
    job = asyncio.create_task(b.pay("9.99", "CAD", "Small Shop", "4242", "Socks", site="smallshop.example"))
    await answer(a, sent, k)
    return c, a, s, (await job)["payment_id"]


def test_win_refusal_decision():
    ok = dict(SHOP)
    assert card.win_refusal(ok, "smallshop.example") == ""
    assert card.win_refusal({**ok, "exe": "msedge.exe"}, "smallshop.example") == ""
    assert card.win_refusal({**ok, "exe": "brave.exe"}, "smallshop.example") == ""
    bad = [None, {**ok, "exe": "notepad.exe"}, {**ok, "exe": "firefox.exe"}, {**ok, "exe": ""},
           {**ok, "url": None},  # no single address bar (full screen, pop-up, page text box only)
           {**ok, "focus": True},  # being edited: an unsubmitted address can be anything
           {**ok, "url": "http://smallshop.example/pay"},
           {**ok, "url": "smallshop.example/pay"},  # Chrome hiding the scheme: cannot tell, refuse
           {**ok, "url": "https://evil.example/pay"},
           {**ok, "url": "https://smallshop.example.evil.example/pay"},
           {**ok, "url": "https://smallshop.example:x@evil.example/pay"},
           {**ok, "url": "https://evilsmallshop.example/"}]
    for snap in bad:
        assert card.win_refusal(snap, "smallshop.example"), snap
    assert "Always show full URLs" in card.win_refusal({**ok, "url": "smallshop.example/"}, "smallshop.example")


def test_win_address_comes_only_from_the_browsers_own_toolbar():
    from relay.wintype import pick_address
    bar = {"t": "Edit", "v": "https://shop.example/", "f": False}
    page_box = {"t": "Edit", "v": "https://smallshop.example/", "f": False}
    tree = lambda *kids: {"t": "Window", "k": list(kids)}  # noqa: E731
    page = lambda *kids: {"t": "Document", "k": list(kids)}  # noqa: E731
    tb = lambda *kids: {"t": "ToolBar", "k": [{"t": "Group", "k": list(kids)}]}  # noqa: E731
    assert pick_address(tree(page(page_box))) is None  # only a text box in the page: refused
    assert pick_address(tree({"t": "Pane", "k": [page_box]})) is None  # an Edit not in a toolbar
    assert pick_address(tree(tb(bar), page(page_box))) == bar  # toolbar wins, page ignored
    assert pick_address(tree(tb(page(page_box)))) is None  # a page inside the toolbar area is still the page
    assert pick_address(tree(tb(bar, dict(bar)))) is None  # two candidates: refuse, don't guess
    assert pick_address(tree(tb(bar), {"t": "Pane", "cut": True})) is None  # tree cut short: refuse
    assert pick_address({}) is None and pick_address([]) is None


def test_win_fill_types_only_after_the_check_and_never_returns_the_number(tmp_path):
    async def run():
        w = FakeWin()
        c, a, s, pid = await win_paid(tmp_path, w)
        out = await c.fill("number", pid)
        assert out == {"ok": True, "field": "number", "card": "4242"}
        assert w.typed == [(7, TEST_CARD)]  # typed in-process, nothing on a command line
        assert c.runner.calls == []
        assert (await c.fill("number", pid))["ok"] is False  # once per field
        assert TEST_CARD not in (tmp_path / "audit.log").read_text(encoding="utf-8")
    asyncio.run(run())


def test_win_refused_before_the_card_is_read(tmp_path):
    async def run():
        for snap in (None, {**SHOP, "exe": "notepad.exe"}, {**SHOP, "url": "https://evil.example/"},
                     {**SHOP, "url": None}, {**SHOP, "focus": True}):
            w = FakeWin(snap)
            c, a, s, pid = await win_paid(fresh(tmp_path), w)
            reads = []
            s.get_password = lambda *k: reads.append(k)
            out = await c.fill("number", pid)
            assert out["ok"] is False and w.typed == [] and reads == [], snap
            assert TEST_CARD not in json.dumps(out)
            assert any(e["event"] == "card_fill_refused" for e in a.audit.tail(5))
    asyncio.run(run())


def test_win_address_changed_between_check_and_typing_is_refused_and_spends_the_field(tmp_path):
    async def run():
        for later in ({**SHOP, "url": "https://evil.example/pay"}, {**SHOP, "hwnd": 8},
                      {**SHOP, "url": "https://www.smallshop.example/other"},  # same site, still a change
                      {**SHOP, "focus": True}, None):
            w = FakeWin(dict(SHOP), later)
            c, a, s, pid = await win_paid(fresh(tmp_path), w)
            out = await c.fill("number", pid)
            assert out["ok"] is False and w.typed == [] and "used up" in out["reason"], later
            assert TEST_CARD not in json.dumps(out)
    asyncio.run(run())


def test_win_typing_problems_are_reported_without_the_number(tmp_path):
    async def run():
        w = FakeWin(typed_out="refused:another window")  # the in-process hwnd check right before SendInput
        c, a, s, pid = await win_paid(tmp_path, w)
        out = await c.fill("number", pid)
        assert out["ok"] is False and "used up" in out["reason"]
        w = FakeWin(typed_out=OSError("SendInput typed 3 of 32 key events"))
        c, a, s, pid = await win_paid(fresh(tmp_path), w)
        out = await c.fill("number", pid)
        assert out["ok"] is False and "administrator" in out["reason"] and TEST_CARD not in json.dumps(out)
        assert (await c.fill("number", pid))["ok"] is False  # spent
    asyncio.run(run())


def test_win_sendinput_one_batch_and_short_count(monkeypatch):
    from relay import wintype
    assert wintype.key_events("4") == [(ord("4"), 4), (ord("4"), 6)]
    assert len(wintype.key_events("\U0001F600")) == 4  # a surrogate pair: two units, down + up each

    class U32:
        def __init__(self, front, sent=None):
            self.front, self.sent, self.calls = front, sent, []
            self.GetForegroundWindow = lambda: self.front

        def SendInput(self, n, arr, size):
            self.calls.append((n, [arr[i].u.ki.wScan for i in range(n)], size))
            return n if self.sent is None else self.sent
    ok = lambda: True  # noqa: E731  the input desktop is the normal one
    u = U32(front=9)
    assert wintype.type_text(7, TEST_CARD, user32=u, desktop_ok=ok) == "refused:another window" and u.calls == []
    u = U32(front=7)
    assert wintype.type_text(7, "12/30", user32=u, desktop_ok=ok) == ""
    assert len(u.calls) == 1 and u.calls[0][0] == 10  # one batch, 5 chars down + up
    assert u.calls[0][2] == __import__("ctypes").sizeof(wintype.INPUT)
    u = U32(front=7)
    assert wintype.type_text(7, TEST_CARD, user32=u, desktop_ok=ok) == ""
    assert [n for n, _, _ in u.calls] == [16, 16]  # O-0221: chunks of 8 characters, each its own batch
    u = U32(front=7, sent=3)
    with pytest.raises(OSError) as e:
        wintype.type_text(7, TEST_CARD, user32=u, desktop_ok=ok)
    assert TEST_CARD not in str(e.value)


def test_win_address_script_gets_only_the_window_handle_and_failures_refuse(monkeypatch):
    import base64
    from relay import wintype
    argv = wintype.address_argv(1234)
    script = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert "[long]1234" in script and "__HWND__" not in script
    # SEC-REVIEW W2: the absolute path, never a PATH search that a planted powershell.exe could win
    assert os.path.isabs(argv[0]) and argv[0].lower().replace("/", "\\").endswith("\\".join(["", "system32", "windowspowershell", "v1.0", "powershell.exe"]))
    assert "SendKeys" not in script and "SetValue" not in script  # the script only reads
    monkeypatch.setattr(wintype, "front", lambda: (7, "chrome.exe"))
    tree = {"t": "Window", "k": [{"t": "ToolBar", "k": [{"t": "Edit", "v": "https://shop.example/", "f": False}]}]}
    assert wintype.Win(lambda a: json.dumps(tree)).snapshot() == {"hwnd": 7, "exe": "chrome.exe",
                                                                  "url": "https://shop.example/", "focus": False}

    def boom(argv):
        raise RuntimeError("powershell failed")
    for runner in (boom, lambda a: "not json", lambda a: (_ for _ in ()).throw(
            __import__("subprocess").TimeoutExpired("powershell", 20))):
        assert wintype.Win(runner).snapshot() is None
    monkeypatch.setattr(wintype, "front", lambda: (7, "notepad.exe"))
    called = []
    assert wintype.Win(called.append).snapshot()["url"] is None and called == []  # not a browser: no script run


def test_p6_win_check_release_check_type(tmp_path):
    """PLAN-REVIEW edit 3, helper mode: check -> card_release -> check again -> type; refused after the release
    spends that field (the helper's record) and says so."""
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)

        async def show(path, caption):
            pass
        b = buy.Buying(tmp_path, a, show)
        w = FakeWin({**SHOP, "exe": "notepad.exe"})
        c = card.Cards(tmp_path, a, b, store=object(), runner=Runner(), platform="win32", win=w)
        c.add(TEST_CARD, "12/30", "Sam Doe")
        t = asyncio.create_task(b.pay("9.99", "CAD", "Shop", "4242", "Pen", site="smallshop.example"))
        await phone_answers(a, sent, dev)
        pid = (await t)["payment_id"]
        assert not (await c.fill("number", pid))["ok"] and not any(m == "card_release" for m, _ in h.calls)
        w.snaps = [dict(SHOP), {**SHOP, "url": "https://evil.example/"}]
        out = await c.fill("number", pid)
        assert not out["ok"] and "used up" in out["reason"] and w.typed == []
        assert any(m == "card_release" for m, _ in h.calls)
        assert not (await c.fill("number", pid))["ok"]  # spent
        w.snaps = [dict(SHOP)]
        assert (await c.fill("expiry", pid)) == {"ok": True, "field": "expiry", "card": "4242"}
        assert w.typed == [(7, "12/30")]
    asyncio.run(run())


@pytest.mark.parametrize("url", ["https://shop.example／evil.example/", "https://[shop.example/"])
def test_unparseable_addresses_refuse_instead_of_raising(url):
    """SEC-REVIEW W1: urlsplit raises ValueError on these (NFKC netloc / bad port / bracket); that must be a refusal."""
    assert card.on_site(url, "shop.example") is False
    snap = {"hwnd": 1, "exe": "chrome.exe", "url": url, "focus": False}
    assert card.win_refusal(snap, "shop.example") == "it is on another site"


def test_mac_typing_keeps_the_value_off_argv():
    """SEC C2: the chunk is only in the script (stdin); settings go as the argument; control characters are spaces."""
    argv, script = card.card_cmd("shop.example", TEST_CARD[:8])
    assert TEST_CARD[:8] not in " ".join(argv) and argv[:4] == ["osascript", "-l", "JavaScript", "-"]
    assert json.loads(argv[-1])["act"] == "card" and json.loads(argv[-1])["site"] == "shop.example"
    assert f'var CARD_TEXT = "{TEST_CARD[:8]}";' in script
    assert 'var CARD_TEXT = "a b";' in card.card_cmd("x.example", "a\rb")[1]
    assert card.Cards.__init__.__defaults__[-1] is card._run_stdin  # the default typer reads the script from stdin


# ---------- O-0221: a security / consent / password prompt up = refuse BEFORE the field is used up ----------

from test_desktop import CLEAR, TCC  # noqa: E402


async def mac_paid(tmp_path):
    c, a, b, s, r, sent = setup(tmp_path)
    c.add(TEST_CARD, "12/30", "A Tester")
    k = await phone(a)
    job = asyncio.create_task(b.pay("9.99", "CAD", "Small Shop", "4242", "Socks", site="smallshop.example"))
    await answer(a, sent, k)
    return c, a, s, r, (await job)["payment_id"]


@pytest.mark.parametrize("front", [TCC, {**CLEAR, "ax": False}, RuntimeError("osascript exited 1")])
def test_mac_prompt_or_no_accessibility_refuses_and_uses_nothing_up(tmp_path, front):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        r.fronts = [front]
        reads = []
        get = s.get_password
        s.get_password = lambda *k: reads.append(k) or get(*k)
        out = await c.fill("number", pid)
        assert out["ok"] is False and "nothing used up" in out["reason"] and r.calls == [] and reads == []
        r.fronts = [CLEAR]  # the box is gone: the same field still works
        assert (await c.fill("number", pid)) == {"ok": True, "field": "number", "card": "4242"}
        assert tail(r, TEST_CARD) == TEST_CARD
    asyncio.run(run())


def test_mac_prompt_up_while_typing_is_reported_not_as_typed(tmp_path):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        r.fronts = [CLEAR, CLEAR, TCC]  # before release, right before typing, after typing
        out = await c.fill("number", pid)
        assert out["ok"] is False and "may not have arrived" in out["reason"] and TEST_CARD not in json.dumps(out)
        assert any(e["event"] == "card_fill_unsure" for e in a.audit.tail(5))
    asyncio.run(run())


def test_p6_mac_prompt_up_refuses_before_the_helper_releases_anything(tmp_path):
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)

        async def show(path, caption):
            pass
        b = buy.Buying(tmp_path, a, show)
        r = Runner()
        r.url = "https://shop.example.com/checkout"
        c = card.Cards(tmp_path, a, b, store=object(), runner=r, platform="darwin", typer=typer(r),
                       front_url=lambda: ("Safari", "https://shop.example.com/checkout"))
        c.add(TEST_CARD, "12/30", "Sam Doe")
        t = asyncio.create_task(b.pay("9.99", "CAD", "Amazon", "4242", "Kleenex", site="shop.example.com"))
        await phone_answers(a, sent, dev)
        pid = (await t)["payment_id"]
        r.fronts = [TCC]
        out = await c.fill("number", pid)
        assert not out["ok"] and "nothing used up" in out["reason"]
        assert not any(m == "card_release" for m, _ in h.calls) and r.calls == []
        r.fronts = [CLEAR]
        assert (await c.fill("number", pid))["ok"]  # not used up by the refusal
    asyncio.run(run())


def test_win_uac_or_credential_box_up_refuses_before_the_card_is_read(tmp_path):
    async def run():
        w = FakeWin(prompts=(True,))
        c, a, s, pid = await win_paid(tmp_path, w)
        reads = []
        get = s.get_password
        s.get_password = lambda *k: reads.append(k) or get(*k)
        out = await c.fill("number", pid)
        assert out["ok"] is False and "nothing used up" in out["reason"] and w.typed == [] and reads == []
        w.prompts = [False, True, False]  # gone at the check, up again right before typing
        out = await c.fill("number", pid)
        assert out["ok"] is False and w.typed == []
        w = FakeWin(prompts=(False, False, True))  # came up while typing
        c, a, s, pid = await win_paid(fresh(tmp_path), w)
        out = await c.fill("number", pid)
        assert out["ok"] is False and "may not have arrived" in out["reason"]
    asyncio.run(run())


def test_p6_win_uac_up_refuses_before_the_helper_releases_anything(tmp_path):
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)

        async def show(path, caption):
            pass
        b = buy.Buying(tmp_path, a, show)
        w = FakeWin(prompts=(True,))
        c = card.Cards(tmp_path, a, b, store=object(), runner=Runner(), platform="win32", win=w)
        c.add(TEST_CARD, "12/30", "Sam Doe")
        t = asyncio.create_task(b.pay("9.99", "CAD", "Shop", "4242", "Pen", site="smallshop.example"))
        await phone_answers(a, sent, dev)
        pid = (await t)["payment_id"]
        assert not (await c.fill("number", pid))["ok"] and not any(m == "card_release" for m, _ in h.calls)
        w.prompts = [False]
        assert (await c.fill("number", pid)) == {"ok": True, "field": "number", "card": "4242"}
    asyncio.run(run())


def test_h1_win_checks_the_window_and_the_input_desktop_before_every_chunk():
    """SEC-REVIEW H1 mirror: a UAC prompt (secure desktop) or another window part way stops the typing there."""
    from relay import wintype

    class U32:
        def __init__(self, fronts):
            self.fronts, self.calls = list(fronts), []
            self.GetForegroundWindow = lambda: self.fronts.pop(0) if len(self.fronts) > 1 else self.fronts[0]

        def SendInput(self, n, arr, size):
            self.calls.append(n)
            return n
    u = U32([7, 9])
    assert wintype.type_text(7, TEST_CARD, user32=u, desktop_ok=lambda: True).startswith("unsure:")
    assert u.calls == [16]  # the first 8 only
    desk = [True, False]
    u = U32([7])
    out = wintype.type_text(7, TEST_CARD, user32=u, desktop_ok=lambda: desk.pop(0))
    assert out.startswith("unsure:") and u.calls == [16]
    u = U32([7])
    assert wintype.type_text(7, "12/30", user32=u, desktop_ok=lambda: False) == "refused:another window"
    assert u.calls == []


def test_mac_card_each_chunk_is_one_checked_call_without_process_lookups(tmp_path):
    """Each 8-character chunk is ONE JXA call: prompt check, focus in a page field, site, keystroke, exit."""
    assert "exists process" not in card.JS_GUARD and "promptUp" not in card.JS_GUARD

    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        reads_at = []
        t = c.typer
        c.typer = lambda argv, script: (reads_at.append(r.reads), t(argv, script))[1]
        assert (await c.fill("number", pid))["ok"]
        assert [x[-1] for x in r.calls[-2:]] == ["42424242", "42424242"] and tail(r, TEST_CARD) == TEST_CARD
        assert reads_at[1] > reads_at[0]  # the window check ran inside the first chunk's call
    asyncio.run(run())


def test_mac_card_leaving_the_site_between_chunks_stops_the_rest(tmp_path):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        t = c.typer

        def navigate_after_first(argv, script):
            out = t(argv, script)
            r.url = "https://evil.example/"
            return out
        c.typer = navigate_after_first
        out = await c.fill("number", pid)
        assert out["ok"] is False and "may not have arrived" in out["reason"]
        assert [x[-1] for x in r.calls] == ["42424242"]
    asyncio.run(run())


def test_mac_card_prompt_between_chunks_stops_the_rest(tmp_path):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        r.fronts = [CLEAR, CLEAR, TCC]  # before release, before chunk 1, before chunk 2: a box
        out = await c.fill("number", pid)
        assert out["ok"] is False and "may not have arrived" in out["reason"]
        assert [x[-1] for x in r.calls] == ["42424242"]  # the second half was never typed
    asyncio.run(run())


def test_mac_card_script_unsure_after_a_chunk_is_reported_not_as_typed(tmp_path):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        answers = [{"ok": True}, {"refused": {"owner": "SecurityAgent", "id": 1}}]  # a box at the second chunk
        c.typer = lambda argv, script: json.dumps(answers.pop(0))
        out = await c.fill("number", pid)
        assert out["ok"] is False and "may not have arrived" in out["reason"] and TEST_CARD not in json.dumps(out)
    asyncio.run(run())


# ---------- security review: the card never goes into the address bar (Cmd+L before the fill or between chunks) ----

from test_desktop import ADDRESS_BAR, PAGE_FIELD  # noqa: E402


@pytest.mark.parametrize("chain", [ADDRESS_BAR, ["AXWebArea", "AXScrollArea"], None])
def test_mac_card_refused_when_the_focus_is_not_a_page_field_and_nothing_is_used_up(tmp_path, chain):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        r.fchain = chain
        out = await c.fill("number", pid)
        assert out["ok"] is False and "address bar" in out["reason"] and "nothing used up" in out["reason"]
        assert r.calls == []
        r.fchain = list(PAGE_FIELD)  # clicked back into the card field: the same field still works
        assert (await c.fill("number", pid))["ok"] and tail(r, TEST_CARD) == TEST_CARD
    asyncio.run(run())


def test_mac_card_address_bar_between_chunks_stops_the_rest(tmp_path):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        t = c.typer

        def cmd_l_after_first(argv, script):
            out = t(argv, script)
            r.fchain = list(ADDRESS_BAR)  # the agent presses Cmd+L after the first 8 digits
            return out
        c.typer = cmd_l_after_first
        out = await c.fill("number", pid)
        assert out["ok"] is False and "may not have arrived" in out["reason"] and "used up" in out["reason"]
        assert [x[-1] for x in r.calls] == ["42424242"]  # the second half never reached the address bar
    asyncio.run(run())


def test_win_card_refused_while_chrome_or_edge_address_bar_has_the_focus(tmp_path):
    """Windows: the browser's own address bar (Chrome omnibox, Edge address bar) is read with UI Automation; while
    it has the keyboard focus the card is refused before the release, and again right before typing."""
    async def run():
        for exe in ("chrome.exe", "msedge.exe"):
            w = FakeWin({**SHOP, "exe": exe, "focus": True})
            c, a, s, pid = await win_paid(fresh(tmp_path), w)
            out = await c.fill("number", pid)
            assert out["ok"] is False and "address bar" in out["reason"] and w.typed == []
            w = FakeWin({**SHOP, "exe": exe}, {**SHOP, "exe": exe, "focus": True})  # Ctrl+L after the check
            c, a, s, pid = await win_paid(fresh(tmp_path), w)
            out = await c.fill("number", pid)
            assert out["ok"] is False and w.typed == []
    asyncio.run(run())


def test_focus_refusal_is_audited_as_focus_not_as_a_prompt(tmp_path):
    async def run():
        c, a, s, r, pid = await mac_paid(tmp_path)
        r.fchain = list(ADDRESS_BAR)
        assert not (await c.fill("number", pid))["ok"]
        e = [e for e in a.audit.tail(5) if e["event"] == "card_fill_refused"][-1]
        assert e["front"] == "focus not in a page field"
    asyncio.run(run())
