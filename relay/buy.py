"""O-0144 buying things safely (docs/roadmap.md "Buying things safely"; docs/approvals.md "Buying").

The main path keeps the card in the shop's own account (Amazon's saved card): Handby only ever sees the last 4
digits the shop shows. Steps the agent runs, in order:
  1. handby buy item --title T --image SCREENSHOT [--url U]   picture on the phone, "do you mean this?" + a yes
  2. handby buy pay --total 22.50 --currency CAD --merchant Amazon --card 5705 --item T
                                        "Total CAD 22.50 on card ending 5705 at Amazon?" + Face ID (payment, floor 2)
  3. only on exit 0: place the order;  handby buy receipt FILE --payment ID   receipt on the phone + ledger
Caps per order / per day: optional, OFF by default, set only in the PC panel. Over a cap = refused, never asked.

ponytail: a cap is a Handby rule, not a bank limit; an agent with full access could click Buy without asking
(same limit as all of P4a). The card's own bank alerts are the backstop.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Awaitable, Callable

CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
SITE_RE = re.compile(r"^(?=.{4,100}$)([a-z0-9-]+\.)+[a-z]{2,}$")  # the shop's website, e.g. amazon.ca (O-0138 S2)


def _money(s, what: str) -> Decimal:
    try:
        d = Decimal(str(s).strip().lstrip("$"))
    except InvalidOperation:
        raise ValueError(f"{what}: want an amount like 22.50, got {s!r}") from None
    if not d.is_finite() or d <= 0 or d > Decimal("1000000"):
        raise ValueError(f"{what}: want an amount above 0, got {s!r}")
    return d.quantize(Decimal("0.01"))


def _plain(e: Exception) -> ValueError:
    from relay.approvals import helper_reason
    return ValueError(helper_reason(e))


class Buying:
    def __init__(self, home: Path, approvals, show: Callable[[Path, str], Awaitable[object]]):
        self.home, self.approvals, self.show = Path(home), approvals, show
        self.caps_path, self.ledger_path = self.home / "buy.json", self.home / "buys.json"
        # O-0138 final B1: payments approved with Face ID in THIS run, kept in memory: card fill trusts only these,
        # never buys.json (a file the agent could write)
        self.approved: dict[str, dict] = {}

    @property
    def helper(self):
        """P6: caps, ledger and the approved-payment record live in the safety helper."""
        return getattr(self.approvals, "helper", None)

    # --- caps (PC panel only) ---
    def caps(self) -> dict:
        if self.helper is not None:
            return self.helper.call("caps_get", {})
        try:
            d = json.loads(self.caps_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        return {k: d.get(k) if isinstance(d.get(k), str) else None for k in ("per_order", "per_day")}

    def set_caps(self, per_order=None, per_day=None, by: str = "pc-panel") -> dict:
        caps = {"per_order": None if per_order in (None, "") else str(_money(per_order, "per-order cap")),
                "per_day": None if per_day in (None, "") else str(_money(per_day, "per-day cap"))}
        if self.helper is not None:  # lowering: here; raising: only as the computer's admin (`handby admin caps`)
            try:
                return self.helper.call("caps_set", caps)
            except Exception as e:
                raise _plain(e) from None
        from relay.tls import write_private
        write_private(self.caps_path, (json.dumps(caps) + "\n").encode("utf-8"))
        self.approvals.audit.write("buy_caps", by=by, **caps)
        return caps

    # --- ledger: approved payments ---
    def ledger(self) -> list[dict]:
        if self.helper is not None:
            return list(self.helper.call("ledger", {}))
        try:
            d = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            return d if isinstance(d, list) else []
        except (OSError, ValueError):
            return []

    def _write_ledger(self, rows: list[dict]) -> None:
        from relay.tls import write_private
        write_private(self.ledger_path, (json.dumps(rows, indent=1) + "\n").encode("utf-8"))

    def spent_today(self, currency: str) -> Decimal:
        today = date.today().isoformat()
        return sum((Decimal(r["total"]) for r in self.ledger()
                    if r.get("day") == today and r.get("currency") == currency), Decimal(0))

    # --- the three steps ---
    async def item(self, title: str, image: str, url: str = "") -> dict:
        title = str(title).strip()[:200]
        pic = Path(image)
        if not title or not pic.is_file():
            raise ValueError("buy item needs --title and an --image file (a screenshot of the product)")
        await self.show(pic, f"Do you mean this? {title}")
        return await self.approvals.request("confirm_item", {"item": title, "url": str(url)[:500]},
                                            f"Is this the right item: {title}?")

    async def pay(self, total, currency: str, merchant: str, card: str, item: str, site: str = "") -> dict:
        """site: the shop's website. Needed (and signed) when the saved card will be typed: card fill only types
        into a browser on that site."""
        amount = _money(total, "total")
        currency, merchant, item = str(currency).strip().upper(), str(merchant).strip()[:80], str(item).strip()[:200]
        if not CURRENCY_RE.match(currency):
            raise ValueError("currency: a 3-letter code like CAD or USD")
        if not re.fullmatch(r"\d{4}", str(card)):
            raise ValueError("card: the last 4 digits the shop shows, e.g. 5705")
        if not merchant or not item:
            raise ValueError("pay needs --merchant and --item")
        site = str(site).strip().lower().removeprefix("www.")
        if site and not SITE_RE.match(site):
            raise ValueError("site: the shop's website, like amazon.ca")
        if self.helper is not None:  # the helper checks the caps against its own ledger and records the approval
            args = {"total": str(amount), "currency": currency, "merchant": merchant, "card": card, "item": item}
            if site:
                args["site"] = site
            r = await self.approvals.ask_helper(
                "pay_create", args, "payment", args, f"Total {currency} {amount} on card ending {card} at {merchant}: {item}")
            return {**r, "payment_id": r["id"]}
        caps = self.caps()
        why = ""
        if caps["per_order"] and amount > Decimal(caps["per_order"]):
            why = f"over the per-order cap of {caps['per_order']}"
        elif caps["per_day"] and self.spent_today(currency) + amount > Decimal(caps["per_day"]):
            why = f"over the per-day cap of {caps['per_day']} ({self.spent_today(currency)} spent today)"
        if why:  # refused without asking: raising a cap is done at the computer
            self.approvals.audit.write("buy_refused", total=str(amount), currency=currency, merchant=merchant,
                                       reason=why)
            return {"decision": "denied", "by": "cap", "reason": why + ": change the cap at the computer"}
        params = {"total": str(amount), "currency": currency, "merchant": merchant, "card": card, "item": item}
        if site:
            params["site"] = site
        r = await self.approvals.request(
            "payment", params, f"Total {currency} {amount} on card ending {card} at {merchant}: {item}")
        if r["decision"] == "approved":
            self.approved[r["id"]] = {**params, "payment_id": r["id"], "t": time.time()}
            self._write_ledger(self.ledger() + [{**params, "payment_id": r["id"], "t": int(time.time()),
                                                 "day": date.today().isoformat()}])
        return {**r, "payment_id": r["id"]}

    async def receipt(self, path: str, payment_id: str) -> dict:
        if self.helper is not None:
            row = next((r for r in self.ledger() if r.get("payment_id") == payment_id), None)
            if row is None or not Path(path).is_file():
                return {"ok": False, "reason": "want a receipt file and the payment id `buy pay` printed"}
            self.helper.call("receipt_attach", {"payment_id": payment_id, "path": str(path)})
            await self.show(Path(path), f"Receipt: {row['item']}, {row['currency']} {row['total']} at {row['merchant']}")
            return {"ok": True}
        rows = self.ledger()
        row = next((r for r in rows if r.get("payment_id") == payment_id), None)
        if row is None or not Path(path).is_file():
            return {"ok": False, "reason": "want a receipt file and the payment id `buy pay` printed"}
        row["receipt"] = str(path)
        self._write_ledger(rows)
        await self.show(Path(path), f"Receipt: {row['item']}, {row['currency']} {row['total']} at {row['merchant']}")
        self.approvals.audit.write("buy_receipt", payment_id=payment_id)
        return {"ok": True}


def cli(argv: list[str]) -> int:
    """handby buy item|pay|receipt ... (posts to the relay; blocks while the phone is asked)."""
    import argparse
    import sys
    import urllib.error
    import urllib.request
    ap = argparse.ArgumentParser(prog="handby buy", description=__doc__.split("Steps")[0].strip())
    sub = ap.add_subparsers(dest="step", required=True)
    i = sub.add_parser("item", help="show the product picture: 'do you mean this?'")
    i.add_argument("--title", required=True)
    i.add_argument("--image", required=True)
    i.add_argument("--url", default="")
    p = sub.add_parser("pay", help="'Total X on card ending NNNN?' + Face ID. Exit 0 = place the order")
    for f in ("total", "currency", "merchant", "card", "item"):
        p.add_argument(f"--{f}", required=True)
    p.add_argument("--site", default="", help="the shop's website (needed to type the saved card), e.g. amazon.ca")
    r = sub.add_parser("receipt", help="send the receipt to the phone")
    r.add_argument("file")
    r.add_argument("--payment", required=True)
    a = ap.parse_args(argv)
    body = vars(a).copy()
    step = body.pop("step")
    if step == "item":
        body["image"] = str(Path(body["image"]).resolve())
    if step == "receipt":
        body = {"path": str(Path(a.file).resolve()), "payment_id": a.payment}
    from relay.config import load_config
    req = urllib.request.Request(f"http://127.0.0.1:{load_config().speak_port}/buy/{step}", method="POST",
                                 data=json.dumps(body).encode(), headers=__import__("relay.config", fromlist=["x"]).local_headers(load_config().home))
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            out = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        print(e.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except OSError as e:
        print(json.dumps({"decision": "error", "reason": f"relay not reachable: {e}"}), file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0 if out.get("decision") == "approved" or out.get("ok") else 1
