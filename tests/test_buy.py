"""O-0144 buying safely: 'do you mean this?' (picture + yes), 'Total $X on card ending NNNN?' (Face ID), optional
per-order / per-day caps (off by default, panel only), a ledger, the receipt on the phone."""
import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from relay import buy
from relay import main
from relay.config import Config, NetworkConfig
from test_approvals import make, until, wiring
from test_desktop import answer, phone


def buying(tmp_path):
    a, spoken, sent = make(tmp_path)
    shown = []

    async def show(path, caption):
        shown.append((str(path), caption))
    return buy.Buying(tmp_path, a, show), a, spoken, sent, shown


def test_pay_validates_before_asking(tmp_path):
    async def run():
        b, a, _, sent, _ = buying(tmp_path)
        for bad in ({"total": "-1"}, {"total": "abc"}, {"total": "0"}, {"card": "57"}, {"card": "57o5"},
                    {"merchant": ""}, {"currency": "dollars"}):
            args = {"total": "22.50", "currency": "CAD", "merchant": "Amazon", "card": "5705", "item": "Kleenex", **bad}
            with pytest.raises(ValueError):
                await b.pay(**args)
        assert sent == []
    asyncio.run(run())


def test_pay_needs_face_id_and_is_logged(tmp_path):
    async def run():
        b, a, _, sent, _ = buying(tmp_path)
        k = await phone(a)
        job = asyncio.create_task(b.pay("22.50", "CAD", "Amazon", "5705", "Kleenex, 6 boxes"))
        card = await answer(a, sent, k)
        assert card["action"] == "payment" and card["tier"] == 2
        assert card["summary"] == "Total CAD 22.50 on card ending 5705 at Amazon: Kleenex, 6 boxes"
        assert card["params"] == {"total": "22.50", "currency": "CAD", "merchant": "Amazon", "card": "5705",
                                  "item": "Kleenex, 6 boxes"}
        r = await job
        assert r["decision"] == "approved" and r["payment_id"] == card["id"]
        assert [e["total"] for e in b.ledger()] == ["22.50"]
        job = asyncio.create_task(b.pay("5", "CAD", "Amazon", "5705", "Pens"))
        await answer(a, sent, k, approve=False)
        assert (await job)["decision"] == "denied" and len(b.ledger()) == 1  # a no is not spent
    asyncio.run(run())


def test_caps_are_off_by_default_and_refuse_without_asking(tmp_path):
    async def run():
        b, a, _, sent, _ = buying(tmp_path)
        assert b.caps() == {"per_order": None, "per_day": None}
        b.set_caps(per_order="20", per_day="30")
        assert b.caps() == {"per_order": "20.00", "per_day": "30.00"}
        r = await b.pay("22.50", "CAD", "Amazon", "5705", "Kleenex")
        assert r["decision"] == "denied" and "per-order" in r["reason"] and sent == []  # never asked
        k = await phone(a)
        job = asyncio.create_task(b.pay("20", "CAD", "Amazon", "5705", "Tea"))
        await answer(a, sent, k)
        assert (await job)["decision"] == "approved"
        r = await b.pay("15", "CAD", "Amazon", "5705", "Mugs")
        assert r["decision"] == "denied" and "per-day" in r["reason"]  # 20 + 15 > 30 today
        b.set_caps(per_order=None, per_day=None)
        assert b.caps() == {"per_order": None, "per_day": None}
        for bad in ({"per_order": "-5"}, {"per_day": "lots"}):
            with pytest.raises(ValueError):
                b.set_caps(**{"per_order": None, "per_day": None, **bad})
    asyncio.run(run())


def test_item_shows_the_picture_and_needs_a_yes(tmp_path):
    async def run():
        b, a, spoken, _, shown = buying(tmp_path)
        pic = tmp_path / "item.png"
        pic.write_bytes(b"\x89PNG fake")
        job = asyncio.create_task(b.item("Kleenex Ultra Soft, 6 boxes", str(pic), "https://shop.example/dp/X"))
        await until(lambda: spoken)
        assert shown == [(str(pic), "Do you mean this? Kleenex Ultra Soft, 6 boxes")]
        word = spoken[-1].split("say: yes ")[1].split(",")[0]
        assert await a.on_voice(f"yes {word}")
        assert (await job)["decision"] == "approved"
        with pytest.raises(ValueError):
            await b.item("x", str(tmp_path / "missing.png"), "")
    asyncio.run(run())


def test_receipt_goes_to_the_phone_and_the_ledger(tmp_path):
    async def run():
        b, a, _, sent, shown = buying(tmp_path)
        k = await phone(a)
        job = asyncio.create_task(b.pay("3.99", "CAD", "Amazon", "5705", "Pen"))
        await answer(a, sent, k)
        pid = (await job)["payment_id"]
        rc = tmp_path / "receipt.png"
        rc.write_bytes(b"x")
        out = await b.receipt(str(rc), pid)
        assert out["ok"] and shown[-1] == (str(rc), "Receipt: Pen, CAD 3.99 at Amazon")
        assert b.ledger()[-1]["receipt"] == str(rc)
        assert (await b.receipt(str(rc), "nope"))["ok"] is False
    asyncio.run(run())


def test_http_routes_are_guarded_and_caps_are_panel_only(tmp_path):
    async def run():
        w = wiring(tmp_path)
        shown = []

        async def show(path, caption):
            shown.append(caption)
        w.buying = buy.Buying(tmp_path, w.approvals, show)
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            body = {"total": "9", "currency": "CAD", "merchant": "Amazon", "card": "5705", "item": "Pen"}
            assert (await c.post("/buy/pay", json=body, headers={"Origin": "https://evil.example"})).status == 403
            assert (await c.post("/buy/pay", json={**body, "card": "12"})).status == 400
            r = await c.post("/setup/buy", json={"per_order": "5", "per_day": None})
            assert r.status == 200 and (await r.json())["per_order"] == "5.00"
            out = await (await c.post("/buy/pay", json=body)).json()
            assert out["decision"] == "denied" and "per-order" in out["reason"]
        finally:
            await c.close()
    asyncio.run(run())


# ---------- P6 helper mode: caps, ledger and the approval record are the helper's ----------

def test_p6_pay_goes_through_the_helper_and_caps_are_raised_only_as_admin(tmp_path):
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)
        shown = []

        async def show(path, caption):
            shown.append(caption)
        b = buy.Buying(tmp_path, a, show)
        args = dict(total="22.50", currency="cad", merchant="Amazon", card="5705", item="Kleenex", site="amazon.ca")
        t = asyncio.create_task(b.pay(**args))
        card = await phone_answers(a, sent, dev)
        r = await t
        assert r["decision"] == "approved" and r["payment_id"] == card["id"]
        assert ("pay_create", {"total": "22.50", "currency": "CAD", "merchant": "Amazon", "card": "5705",
                               "item": "Kleenex", "site": "amazon.ca"}) in h.calls
        assert b.ledger()[0]["payment_id"] == r["id"] and not (tmp_path / "buys.json").exists()
        rec = tmp_path / "r.pdf"
        rec.write_bytes(b"%PDF")
        assert (await b.receipt(str(rec), r["id"]))["ok"] and shown
        assert b.set_caps(per_order="20")["per_order"] == "20.00"  # lowering (none -> 20): fine
        with pytest.raises(ValueError):
            b.set_caps(per_order="500")  # raising: only `handby admin caps`
        sent.clear()
        out = await b.pay(**args)
        assert out["decision"] == "denied" and out["by"] == "cap" and not sent  # refused without asking
        with pytest.raises(ValueError):
            await b.pay(**{**args, "card": "57"})  # local checks still first
    asyncio.run(run())
