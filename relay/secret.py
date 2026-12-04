"""PLAN-pay2 P3: a password, one-time code or card security code typed on the PHONE goes into the page by the
relay (never back to the agent); an address or email typed/confirmed on the phone comes back as text (D2).
Flow: front check (kinds that type) -> value_ask (Face ID on the phone) -> front check again -> value_release ->
type. A refused check types and releases nothing. The value is never in a return, audit line or exception text."""
import asyncio
import json
import sys

TYPED = ("cvv", "password", "code")
PROFILE = ("address", "email")
KIND_WORDS = {"cvv": "the security code", "password": "the password", "code": "the one-time code"}
TYPE_FAIL = ("typing failed (macOS may need Accessibility for Python)" if sys.platform == "darwin" else
             "typing failed (Windows blocks typing into an app run as administrator)")


class Secrets:
    def __init__(self, cards):
        self.cards = cards  # relay.card.Cards: _front / _type / platform / approvals

    def _audit(self, event: str, **f) -> None:
        self.cards.approvals.audit.write(event, **f)

    async def _ask(self, kind: str, site: str, payment_id: str) -> tuple[dict | None, str]:
        """(approved request, "") or (None, why)."""
        ap = self.cards.approvals
        if ap.helper is None:
            return None, "needs the safety helper and a paired phone (run the installer, then `handby admin pair`)"
        args = {"kind": kind, "site": site, **({"payment_id": payment_id} if payment_id else {})}
        r = await ap.ask_helper("value_ask", args, "credential_fill", {"kind": kind, "site": site},
                                f"Send {kind} to {site}?")
        if r.get("decision") != "approved":
            return None, r.get("reason") or f"the phone said {r.get('decision', 'no')}"
        return r, ""

    async def _release(self, rid: str) -> tuple[dict | None, str]:
        from relay.approvals import helper_reason
        try:
            return await asyncio.to_thread(self.cards.approvals.helper.call, "value_release", {"id": rid}), ""
        except Exception as e:
            return None, f"the value wasn't released: {helper_reason(e)}"

    async def _go(self, kind: str, site: str, payment_id: str) -> tuple[dict | None, str, dict | None]:
        """(release, why, front snapshot). Typing kinds check the front browser before the phone is asked and
        again before the release, so a refused check releases nothing."""
        c = self.cards
        site = (site or "").strip().lower().removeprefix("www.")
        if not site:
            return None, "say which website: --site amazon.ca", None
        if c.platform not in ("darwin", "win32"):
            return None, "typing works on a Mac or Windows only for now", None
        if c.approvals.halted:
            return None, "stopped: resume first", None
        snap = None
        if kind in TYPED:
            why, app, snap = await c._front(site)
            if why:
                self._audit("secret_fill_refused", kind=kind, site=site, front=app[:60])
                return None, why, None
        r, why = await self._ask(kind, site, payment_id)
        if not r:
            return None, why, None
        if kind in TYPED:
            why, app, snap = await c._front(site)  # the front window may have changed while Face ID was up
            if why:
                self._audit("secret_fill_refused", kind=kind, site=site, front=app[:60])
                return None, why, None
        rel, why = await self._release(r["id"])
        return rel, why, snap

    async def fill(self, kind: str, site: str, payment_id: str = "") -> dict:
        if kind not in TYPED:
            raise ValueError(f"fill one of {', '.join(TYPED)}")
        if kind == "cvv" and not payment_id:
            return {"ok": False, "reason": "the security code needs --payment ID of a Face ID-approved payment"}
        rel, why, snap = await self._go(kind, site, payment_id)
        if not rel:
            return {"ok": False, "reason": why}
        site = rel.get("site") or site
        try:
            out = await self.cards._type(site, rel["value"], snap)
        except Exception:  # never let a typer's text (it may hold the value) reach the agent
            return {"ok": False, "reason": TYPE_FAIL + " (asked for once: ask again)"}
        finally:
            rel["value"] = ""
        if out.startswith(("unsure:", "refused:")):
            self._audit("secret_fill_refused", kind=kind, site=site, front=out.split(":", 1)[1][:60])
            return {"ok": False, "reason": ("keys may not have arrived: " if out[0] == "u" else "not typed: ")
                    + out[7:] + " (asked for once: ask again)"}
        self._audit("secret_fill", kind=kind, site=site)
        return {"ok": True, "kind": kind, "site": site}

    async def ask(self, kind: str, site: str) -> dict:
        """address | email: the phone's answer comes back as text for the agent to type itself."""
        if kind not in PROFILE:
            raise ValueError(f"ask for one of {', '.join(PROFILE)}")
        rel, why, _ = await self._go(kind, site, "")
        if not rel:
            return {"ok": False, "reason": why}
        return {"ok": True, "kind": kind, "site": rel.get("site") or site, kind_value(kind): _plain(kind, rel["value"])}


def _plain(kind: str, v):
    """The helper returns {"email": ...}; the agent gets the bare text (an address stays its fields)."""
    return v.get(kind, v) if kind == "email" and isinstance(v, dict) else v


def kind_value(kind: str) -> str:
    return "address" if kind == "address" else "email"


def cli(argv: list[str], group: str = "") -> int:
    """handby secret fill cvv|password|code --site S [--payment ID]  /  handby profile ask address|email --site S"""
    import argparse
    import urllib.error
    import urllib.request
    ap = argparse.ArgumentParser(prog="handby secret|profile", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fill", help="type a value you enter on the phone (Face ID) into the page")
    f.add_argument("kind", choices=TYPED)
    f.add_argument("--payment", default="", help="cvv: the Face ID-approved `buy pay` id")
    k = sub.add_parser("ask", help="ask the phone for your address or email; it comes back as text")
    k.add_argument("kind", choices=PROFILE)
    for p in (f, k):
        p.add_argument("--site", required=True, help="the website, like amazon.ca")
    a = ap.parse_args(argv)
    want = {"secret": "fill", "profile": "ask"}.get(group, a.cmd)
    if a.cmd != want:
        ap.error(f"`handby {group}` takes `{want}`, not `{a.cmd}`")
    from relay.config import load_config, local_headers
    cfg = load_config()
    path, body = ("/secret/fill", {"kind": a.kind, "site": a.site, "payment_id": a.payment}) if a.cmd == "fill" \
        else ("/profile/ask", {"kind": a.kind, "site": a.site})
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.speak_port}{path}", method="POST",
                                 data=json.dumps(body).encode(), headers=local_headers(cfg.home))
    try:
        with urllib.request.urlopen(req, timeout=300) as r:  # blocks while the phone is asked
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(e.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except OSError as e:
        print(json.dumps({"ok": False, "reason": f"relay not reachable: {e}"}), file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0 if out.get("ok") else 1
