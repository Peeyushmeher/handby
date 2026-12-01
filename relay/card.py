"""O-0139 card fallback, for shops with no saved card (the main path is the shop's own saved card: relay/buy.py).

The user adds their own normal card once, in the PC panel. The number, expiry and name go into the OS store
(macOS Keychain / Windows Credential Manager, through keyring), not into any Handby file: Handby's own files hold
only the last 4 digits and the expiry. The security code (CVV) is never stored.

`handby card fill number|expiry|name --payment ID`: after a Face ID-approved `buy pay` for that card (same last 4,
within FILL_WINDOW_S), the relay (the helper) reads the store and types the value into the field the agent
clicked: System Events on the Mac, SendInput on Windows (relay/wintype.py, Chrome / Edge / Brave, address bar
read with UI Automation; weaker than the Mac's real page address, see docs/approvals.md). The value never comes back to the agent and is never logged. Each field once
per payment.

ponytail / limit (flagged to the owner): until the P6 helper runs as another OS user, this keeps the number out of
the agent's input, output and logs, but it can't stop a hostile agent. Same OS user: keyring items are readable by
the same Python, Windows Credential Manager has no per-app lock, and a typed number is visible in the page. That
is why the shop's saved card is the default.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from relay.desktop import _run, box, prompt_words, read_front
from relay.naming import APP_SLUG

SERVICE = f"{APP_SLUG}-card"
FILL_WINDOW_S = 600
FIELDS = ("number", "expiry", "name", "cvc")  # cvc: only a card typed on the phone has one (O-0187)


def luhn(number: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


BROWSER_URL = """tell application "System Events" to set a to name of first application process whose frontmost is true
set u to ""
try
if a is "Safari" or a is "Safari Technology Preview" then
tell application a to set u to URL of front document
else if a is in {"Google Chrome", "Arc", "Microsoft Edge", "Brave Browser", "Chromium"} then
tell application a to set u to «class URL » of «class acTa» of front window
end if
end try
return a & tab & u"""


TYPE_ON_SITE = """on run argv
set site to item 1 of argv
set v to item 2 of argv
tell application "System Events" to set a to name of first application process whose frontmost is true
set u to ""
try
if a is "Safari" or a is "Safari Technology Preview" then
tell application a to set u to URL of front document
else if a is in {"Google Chrome", "Arc", "Microsoft Edge", "Brave Browser", "Chromium"} then
tell application a to set u to «class URL » of «class acTa» of front window
end if
end try
if u does not start with "https://" then return "refused:" & a
set AppleScript's text item delimiters to "/"
set h to text item 3 of u
if h contains "@" then return "refused:" & a
set AppleScript's text item delimiters to ":"
set h to text item 1 of h
set AppleScript's text item delimiters to ""
if not (h is site or h ends with ("." & site)) then return "refused:" & a
set k to 1
repeat while k is less than or equal to (length of v)
if my promptUp() then
if k is 1 then return "refused:a security prompt"
return "unsure:a security prompt came up"
end if
tell application "System Events" to set b to name of first application process whose frontmost is true
if b is not a then return "unsure:" & b
set e to k + 7
if e > (length of v) then set e to length of v
tell application "System Events" to keystroke (text k thru e of v)
set k to e + 1
end repeat
return ""
end run

on promptUp()
tell application "System Events"
repeat with n in {__PROCS__}
if exists process (n as text) then
if (count of windows of process (n as text)) > 0 then return true
end if
end repeat
end tell
return false
end promptUp"""
# O-0221 SEC-REVIEW H1: the prompt check is in the same script as the keystrokes, before every 8 characters. By
# process name only (AppleScript has no window layers): the owners of relay.desktop.RULES.
PROMPT_PROCS = ("UserNotificationCenter", "SecurityAgent", "CoreServicesUIAgent", "coreautha",
                "LocalAuthenticationRemoteService", "universalAccessAuthWarn", "System Settings", "System Preferences")
TYPE_ON_SITE = TYPE_ON_SITE.replace("__PROCS__", ", ".join(f'"{n}"' for n in PROMPT_PROCS))


def _as_text(v: str) -> str:
    """An AppleScript string literal; control characters (line breaks) become spaces."""
    v = "".join(" " if ord(ch) < 32 else ch for ch in v)
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def type_on_site_cmd(site: str, value: str) -> tuple[list[str], str]:
    """O-0138 final B2: one AppleScript re-checks the front browser's https URL against the shop's site and types
    in the same run, so there is no gap between check and keystrokes for the agent to switch windows.
    SEC C2: (argv, script). The value is inside the script, which osascript reads from stdin (`-`), so it is never a
    process argument (ps, EDR and process accounting see argv).
    The "@" line (https://shop.example:x@evil.example/ read as shop.example) is UNTESTED ON MAC."""
    return ["osascript", "-", site], TYPE_ON_SITE.replace("set v to item 2 of argv", f"set v to {_as_text(value)}")


def _run_stdin(argv: list[str], stdin: str) -> str:
    r = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=20)
    if r.returncode != 0:  # never the script (it holds the value) in the error
        raise RuntimeError(f"{argv[0]} exited {r.returncode}")
    return r.stdout


def front_browser_url(runner: Callable[[list[str]], str] = _run) -> tuple[str, str]:
    """(front app, its page URL or ""). Mac: Safari / Chromium-family browsers via AppleScript (Firefox: no URL)."""
    app, _, url = runner(["osascript", "-e", BROWSER_URL]).rstrip("\n").partition("\t")
    return app, url


def on_site(url: str, site: str) -> bool:
    from urllib.parse import urlsplit
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
    except ValueError:  # SEC-REVIEW W1: e.g. a fullwidth slash (NFKC netloc) or a stray "[": not the site
        return False
    return p.scheme == "https" and bool(site) and (host == site or host.endswith("." + site))


def win_refusal(snap: dict | None, site: str) -> str:
    """Windows: "" = the front window is Chrome / Edge / Brave whose own address bar (not focused) visibly shows
    https:// on the site. Else why not (never anything from the card)."""
    from relay.wintype import BROWSERS
    if not snap:
        return "couldn't tell what is in front"
    if snap.get("exe") not in BROWSERS:
        return f"in front now: {snap.get('exe') or 'nothing'}"
    url = snap.get("url")
    if url is None:
        return "couldn't find the browser's address bar (not full screen or a pop-up, please)"
    if snap.get("focus"):
        return "the address bar is being edited: click into the card field"
    if not url.lower().startswith("https://"):
        return ("the address bar doesn't show https:// (Chrome / Brave: right-click the address bar > "
                "Always show full URLs)")
    if not on_site(url, site):
        return "it is on another site"
    return ""


USED_UP = " (that field is used up for this payment: run `buy pay` again)"


class Cards:
    def __init__(self, home: Path, approvals, buying, store=None, runner: Callable[[list[str]], str] = _run,
                 platform: str = sys.platform, front_url=None, win=None,
                 typer: Callable[[list[str], str], str] = _run_stdin):
        self.home, self.approvals, self.buying, self.runner, self.platform = Path(home), approvals, buying, runner, platform
        self.typer = typer  # (argv, stdin script) -> output: types a card value (SEC C2)
        self.front_url = front_url or (lambda: front_browser_url(self.runner))
        self._win = win  # relay.wintype.Win (made on first use); tests pass a fake
        self.meta_path = self.home / "cards.json"
        self.store = store
        self._filled: set[tuple[str, str]] = set()

    @property
    def helper(self):
        """P6: the card number lives in the safety helper; the relay gets one field only via card_release."""
        return getattr(self.approvals, "helper", None)

    @property
    def win(self):
        if self._win is None:
            from relay.wintype import Win
            self._win = Win(self.runner)
        return self._win

    async def _prompt_why(self, before_typing: bool = True) -> str:
        """O-0221: "" = no OS security / consent / password box is up and typing can reach the page. Checked
        BEFORE a field is released, so a fill that can't type uses nothing up."""
        if self.platform == "win32":
            up = await asyncio.to_thread(self.win.prompt_up)
            return "an admin or Windows Security prompt is up on the PC: it needs someone there" if up else ""
        try:
            r = await asyncio.to_thread(read_front, self.runner)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return "couldn't check for a macOS security prompt (Screen Recording / Accessibility for Python?)"
        if p := box(r.get("prompt")):
            return prompt_words(p) + ": it needs someone at the computer"
        if before_typing and r["front"].get("ax") is False:
            return "macOS hasn't given Python Accessibility, so it can't type (System Settings > Privacy & Security)"
        return ""

    async def _front(self, site: str) -> tuple[str, str, dict | None]:
        """(refusal or "", what is in front for the audit, the Windows snapshot to compare before typing)."""
        if why := await self._prompt_why():
            return f"not typed, nothing used up: {why}", "security prompt", None
        if self.platform == "win32":
            snap = await asyncio.to_thread(self.win.snapshot)
            why = win_refusal(snap, site)
            return (why and f"the card is typed only into Chrome, Edge or Brave on {site} (https): {why}",
                    str((snap or {}).get("exe") or ""), snap)
        app, url = await asyncio.to_thread(self.front_url)
        if on_site(url, site):
            return "", app, None
        return f"the card is typed only into a browser on {site} (https); in front now: {app or 'nothing'}", app, None

    async def _type(self, site: str, value: str, snap: dict | None) -> str:
        """"" = typed, "refused:<what>" = the front window changed or a prompt came up, "unsure:<what>" = a prompt
        came up while typing (keys may not have arrived). Raises on a typing failure."""
        out = await self._type_once(site, value, snap)
        if not out and (why := await self._prompt_why(before_typing=False)):
            return "unsure:" + why
        return out

    async def _type_once(self, site: str, value: str, snap: dict | None) -> str:
        if why := await self._prompt_why(before_typing=False):  # O-0221: never type into / behind a prompt
            return "refused:" + why
        if self.platform != "win32":
            return (await asyncio.to_thread(self.typer, *type_on_site_cmd(site, value)) or "").strip()  # SEC C2/W3: stdin
        again = await asyncio.to_thread(self.win.snapshot)  # PLAN-REVIEW edit 3: re-read right before typing
        keys = ("hwnd", "exe", "url", "focus")
        if win_refusal(again, site) or any((again or {}).get(k) != (snap or {}).get(k) for k in keys):
            return "refused:" + (str((again or {}).get("exe") or "") or "another window")
        return (await asyncio.to_thread(self.win.type_text, again["hwnd"], value) or "").strip()

    def _not_typed(self, out: str, field: str, payment_id: str) -> dict | None:
        """The answer for a refused / unsure type, None if it was typed."""
        if out.startswith("unsure:"):
            self.approvals.audit.write("card_fill_unsure", field=field, payment_id=payment_id)
            return {"ok": False, "reason": f"keys may not have arrived: {out[7:]}" + USED_UP}
        if out.startswith("refused:"):  # the front window changed between the first check and typing
            self.approvals.audit.write("card_fill_refused", field=field, payment_id=payment_id, front=out[8:68])
            what = out[8:] or "another window"
            came = "" if "prompt" in what or what.startswith("couldn't") else " came to the front"
            return {"ok": False, "reason": f"not typed: {what}{came}" + USED_UP}
        return None

    def _typing_failed(self) -> str:
        return ("typing failed (macOS may need Accessibility for Python)" if self.platform == "darwin" else
                "typing failed (Windows blocks typing into an app run as administrator)") + USED_UP

    def _keyring(self):
        if self.store is None:
            import keyring  # the OS store; only the relay reads it
            self.store = keyring
        return self.store

    def list(self) -> list[dict]:
        if self.helper is not None:
            return list(self.helper.call("status", {}).get("cards", []))
        try:
            d = json.loads(self.meta_path.read_text(encoding="utf-8"))
            return d if isinstance(d, list) else []
        except (OSError, ValueError):
            return []

    def _write_meta(self, rows: list[dict]) -> None:
        from relay.tls import write_private
        write_private(self.meta_path, (json.dumps(rows) + "\n").encode("utf-8"))

    def add(self, number: str, exp: str, name: str, by: str = "pc-panel") -> dict:
        """PC panel only. ValueError on a bad card (the error never repeats the number)."""
        num = re.sub(r"[ -]", "", str(number))
        if not (num.isascii() and num.isdigit() and 13 <= len(num) <= 19 and luhn(num)):
            raise ValueError("that card number doesn't look right")
        m = re.fullmatch(r"(0[1-9]|1[0-2])/([0-9]{2})", str(exp).strip())
        name = str(name).strip()[:80]
        if not m or not name:
            raise ValueError("want the expiry as MM/YY and the name on the card")
        last4 = num[-4:]
        if self.helper is not None:
            from relay.approvals import helper_reason
            try:
                return self.helper.call("card_add", {"number": num, "exp": m.group(0), "name": name})
            except Exception as e:
                raise ValueError(helper_reason(e)) from None
        self._keyring().set_password(SERVICE, f"card-{last4}", json.dumps({"number": num, "exp": m.group(0),
                                                                            "name": name}))
        rows = [r for r in self.list() if r.get("last4") != last4] + [{"last4": last4, "exp": m.group(0)}]
        self._write_meta(rows)
        self.approvals.audit.write("card_added", last4=last4, by=by)
        return {"last4": last4, "exp": m.group(0)}

    def remove(self, last4: str, by: str = "pc-panel") -> None:
        if self.helper is not None:
            self.helper.call("card_remove", {"last4": str(last4)})
            return
        try:
            self._keyring().delete_password(SERVICE, f"card-{last4}")
        except Exception:  # keyring raises PasswordDeleteError when it is already gone
            pass
        self._write_meta([r for r in self.list() if r.get("last4") != last4])
        self.approvals.audit.write("card_removed", last4=last4, by=by)

    async def fill(self, field: str, payment_id: str) -> dict:
        if field not in FIELDS:
            raise ValueError(f"fill one of {', '.join(FIELDS)}")
        if self.platform not in ("darwin", "win32"):
            return {"ok": False, "reason": "typing a saved card works on a Mac or Windows only for now"}
        if self.approvals.halted:
            return {"ok": False, "reason": "stopped: resume first"}
        if self.helper is not None:
            return await self._fill_helper(field, payment_id)
        if field == "cvc":
            return {"ok": False, "reason": "the security code is never stored: it comes only with a card typed on "
                                           "your phone (needs the safety helper)"}
        row = self.buying.approved.get(payment_id)  # O-0138 final B1: in memory, from the approval itself
        if row is None:
            return {"ok": False, "reason": "no Face ID-approved payment with that id: run `buy pay` first"}
        if time.time() - row.get("t", 0) > FILL_WINDOW_S:
            return {"ok": False, "reason": "that payment's approval expired: run `buy pay` again"}
        if not row.get("site"):  # O-0138 S2: the card goes only into the shop the payment named
            return {"ok": False, "reason": "that payment named no shop website: run `buy pay ... --site <shop's "
                                           "website>` so the card can only be typed there"}
        why, app, snap = await self._front(row["site"])
        if why:
            self.approvals.audit.write("card_fill_refused", field=field, payment_id=payment_id, front=app[:60])
            return {"ok": False, "reason": why}
        if (payment_id, field) in self._filled:
            return {"ok": False, "reason": f"the {field} was already filled for this payment"}
        secret = self._keyring().get_password(SERVICE, f"card-{row['card']}")
        if not secret:
            return {"ok": False, "reason": f"the payment was approved for the card ending {row['card']}, "
                                           "and no saved card here ends in those digits"}
        c = json.loads(secret)
        value = {"number": c["number"], "expiry": c["exp"], "name": c["name"]}[field]
        self._filled.add((payment_id, field))
        self.approvals.audit.write("card_fill", field=field, card=row["card"], payment_id=payment_id)
        try:
            out = await self._type(row["site"], value, snap)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return {"ok": False, "reason": self._typing_failed()}
        return self._not_typed(out, field, payment_id) or {"ok": True, "field": field, "card": row["card"]}


    async def _fill_helper(self, field: str, payment_id: str) -> dict:
        """P6: the helper releases one field once, only for a Face ID-signed payment for that card < 10 min old.
        The front browser is checked BEFORE the release (a refused check uses up nothing) and again while typing."""
        from relay.approvals import helper_reason
        row = next((r for r in await asyncio.to_thread(self.buying.ledger) if r.get("payment_id") == payment_id), None)
        if row is None:
            return {"ok": False, "reason": "no Face ID-approved payment with that id: run `buy pay` first"}
        site = row.get("site") or ""
        if not site:
            return {"ok": False, "reason": "that payment named no shop website: run `buy pay ... --site <shop's "
                                           "website>` so the card can only be typed there"}
        why, app, snap = await self._front(site)
        if why:
            self.approvals.audit.write("card_fill_refused", field=field, payment_id=payment_id, front=app[:60])
            return {"ok": False, "reason": why}
        try:
            rel = await asyncio.to_thread(self.helper.call, "card_release", {"payment_id": payment_id, "field": field})
        except Exception as e:
            return {"ok": False, "reason": f"the card wasn't released: {helper_reason(e)}"}
        site = rel.get("site") or site  # the helper's record wins
        try:
            out = await self._type(site, rel["value"], snap)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return {"ok": False, "reason": self._typing_failed()}
        return self._not_typed(out, field, payment_id) or {"ok": True, "field": field,
                                                           "card": rel.get("card", row.get("card", ""))}


def cli(argv: list[str]) -> int:
    import argparse
    import urllib.error
    import urllib.request
    ap = argparse.ArgumentParser(prog="handby card", description="type the saved card into the field you clicked")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="the cards here: last 4 + expiry (once = typed on the phone, one use)")
    f = sub.add_parser("fill", help="after a Face ID `buy pay` for this card")
    f.add_argument("field", choices=FIELDS)
    f.add_argument("--payment", required=True)
    a = ap.parse_args(argv)
    from relay.config import load_config
    body = {"list": True} if a.cmd == "list" else {"field": a.field, "payment_id": a.payment}
    req = urllib.request.Request(f"http://127.0.0.1:{load_config().speak_port}/card/fill", method="POST",
                                 data=json.dumps(body).encode(),
                                 headers=__import__("relay.config", fromlist=["x"]).local_headers(load_config().home))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(e.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except OSError as e:
        print(json.dumps({"ok": False, "reason": f"relay not reachable: {e}"}), file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


def forget_all(home: Path, store=None) -> tuple[int, int]:
    """O-0138 S3 + re-test F7: delete every saved card from the OS store (uninstall --purge). Returns (deleted,
    failed). Only "not there" counts as deleted; a locked keychain or a Deny is a failure, and then cards.json (the
    only record of what to delete) is kept."""
    try:
        rows = json.loads((Path(home) / "cards.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0
    if store is None:
        import keyring as store
    from keyring.errors import PasswordDeleteError
    deleted = failed = 0
    for r in rows if isinstance(rows, list) else []:
        try:
            store.delete_password(SERVICE, f"card-{r.get('last4')}")
            deleted += 1
        except PasswordDeleteError:  # "not found" on Windows; on macOS ANY error (Deny, locked): check it's gone
            try:
                gone = store.get_password(SERVICE, f"card-{r.get('last4')}") is None
            except Exception:
                gone = False
            deleted, failed = (deleted + 1, failed) if gone else (deleted, failed + 1)
        except Exception:
            failed += 1
    if not failed:
        (Path(home) / "cards.json").unlink(missing_ok=True)
    return deleted, failed
