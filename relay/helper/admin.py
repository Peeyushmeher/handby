"""`handby admin ...`, the part that runs elevated (review round 2, R1). It lives in the admin/root-only code dir and
runs with the helper's own interpreter, never the user's venv:

  Windows: "C:\\Program Files\\Handby\\helper\\python\\python.exe" -E -s -m relay.helper.admin <cmd> ...
  macOS:   /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 -E -s -m relay.helper.admin <cmd> ...
           (cwd = /Library/Application Support/Handby/helper)

The user's `handby admin` only launches this behind the OS prompt (UAC / the Mac password dialog). It talks to the
helper at the address in <code>/host.json (admin-only), and runs in its own window: it waits for Enter before closing.

Commands: pair | revoke DEVICE_ID | resume | caps [--per-order X] [--per-day Y] | tiers NAME=TIER ...
          | phone-card on|off   (O-0187: let the phone send a one-time card; Mac only)
"""
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CODE / "site"))  # the pinned deps (macOS -E -s; on Windows the ._pth lists it too)

import argparse  # noqa: E402
import base64  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import platform  # noqa: E402
import time  # noqa: E402

PAIR_WAIT_S = 600


def host_file() -> Path:
    """host.json next to this tool in the admin-only code dir: <code>/host.json, where this file is
    <code>/relay/helper/admin.py (Mac) or <code>/app/relay/helper/admin.py (Windows). Never from an environment
    variable or the user's home (review round 3, T3)."""
    from relay.helper_api import HOST_FILE
    code = CODE.parent if CODE.name == "app" else CODE
    if (code / HOST_FILE).is_file():
        return code / HOST_FILE
    raise SystemExit("the safety helper isn't installed here (no host.json): run the installer")


def install_data() -> str | None:
    """The install service's admin-only dir (host.json install_data), None when it isn't installed."""
    try:
        return json.loads(host_file().read_text(encoding="utf-8")).get("install_data")
    except SystemExit:
        return None


def connect(connect_wait: float = 10):
    from relay.helper.client import HelperClient
    host = json.loads(host_file().read_text(encoding="utf-8"))
    return HelperClient(host["addr"], host.get("server_sid"), connect_wait=connect_wait)


def key_fp(pub_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(pub_b64)).hexdigest()[:16] if pub_b64 else ""


def pair(h, ask=input, out=print, clock=time.time, sleep=time.sleep, wait_s: float = PAIR_WAIT_S,
         on_kept=None) -> int:
    """A fresh code as a QR; then the person confirms, on this PC, the phone that redeemed it (name + key
    fingerprint). Anything else that raced the scan (the code is on screen) is removed again (review R1).
    on_kept(dev): called with the confirmed device exactly as shown (its key_fp is the one the person saw)."""
    from relay.pairing import pair_link
    before = {d["device_id"] for d in h.call("status", {})["devices"]}
    d = h.call("pair_code", {})
    link = pair_link(d.get("mode") or "lan", d["url"], d["code"], d.get("fp") or "", platform.node(),
                     card=d.get("card_ok") is True)
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(link)
        qr.print_ascii(out=sys.stdout, invert=True)
    except ImportError:
        pass
    out(f"\nScan this with the iPhone app (one use, expires in 10 minutes):\n{link}\n\nWaiting for the phone...")
    end = clock() + wait_s
    while clock() < end:
        new = [x for x in h.call("status", {})["devices"] if x["device_id"] not in before]
        if new:
            dev = new[0]
            # review T1/T2: until pair_confirm the helper keeps it inert (no signature, no token, no resume) and the
            # old phone stays; anything but a typed "yes" (no, the window closed, Ctrl+C) removes it again.
            kept = False
            try:
                out(f"\nPaired: {dev.get('name') or 'phone'}  (Face ID key {dev.get('key_fp') or 'none'})")
                out("Your phone must show it just paired. If its scan failed or showed an error, someone else "
                    "used the code: answer no.")
                if ask("Is this your phone? Type yes to keep it: ").strip().lower() == "yes":
                    h.call("pair_confirm", {"device_id": dev["device_id"]})
                    kept = True
                    out("Kept. Your phone connects now.")
                    if on_kept:
                        on_kept(dev)
                    return 0
            finally:
                if not kept:
                    h.call("revoke", {"device_id": dev["device_id"]})
            out("Removed. Run this again to pair your phone.")
            return 1
        sleep(1)
    out("No phone paired in 10 minutes.")
    return 1


def run(argv, h=None, ask=input, out=print) -> int:
    p = argparse.ArgumentParser(prog="handby admin")
    p.add_argument("what", choices=["pair", "revoke", "resume", "caps", "tiers", "phone-card"])
    p.add_argument("--per-order")
    p.add_argument("--per-day")
    p.add_argument("set", nargs="*")
    a = p.parse_args(argv)
    from relay.helper_api import HelperError
    h = h or connect()
    try:
        inst = install_data() if a.what in ("pair", "revoke") else None
        if a.what == "pair":
            def pin(dev):  # hb-review-2 B1: elevated, so it adds THIS phone's key to the install service's pins
                from relay.helper.elevate import Refused, pin_phone
                try:
                    pin_phone(Path(inst), h.call("status", {})["devices"], dev["device_id"], dev.get("key_fp") or "")
                    out("The install service now trusts this phone for admin installs.")
                except Refused as e:
                    out(f"The install service does NOT trust this phone: {e}. Run this again.")
            return pair(h, ask, out, on_kept=pin if inst else None)
        if a.what == "revoke":
            if not a.set:
                out("want the phone's id (see `handby devices`)")
                return 1
            if inst:  # hb-review-2 r3 E1: unpin FIRST; the service's own trust never waits on the helper's answer
                from relay.helper.elevate import unpin_phone
                unpin_phone(Path(inst), a.set[0])
            h.call("revoke", {"device_id": a.set[0]})
            out(f"removed {a.set[0]}")
        elif a.what == "phone-card":
            if a.set not in (["on"], ["off"]):
                out("want: phone-card on | phone-card off")
                return 1
            on = h.call("phone_card_set", {"enabled": a.set[0] == "on"})["enabled"]
            out("card entry from the phone is " + ("on (one-time cards, Mac only)" if on else "off"))
        elif a.what == "resume":
            h.call("resume", {})
            out("resumed")
        elif a.what == "caps":
            caps = {k: (None if v.lower() in ("none", "off", "") else v) for k, v in
                    (("per_order", a.per_order), ("per_day", a.per_day)) if v is not None}
            out(json.dumps(h.call("caps_set", caps)))
        else:
            actions = h.call("policy_get", {})["actions"]
            for kv in a.set:
                k, _, v = kv.partition("=")
                actions[k.strip()] = int(v)
            out(json.dumps(h.call("policy_set", {"actions": actions})["actions"]))
    except HelperError as e:
        out(f"{e}" + (" (this must run as administrator / root)" if e.code == "forbidden" else ""))
        return 1
    except ValueError:
        out("want NAME=TIER (0-3)")
        return 1
    return 0


def main() -> int:
    rc = 1
    try:
        rc = run(sys.argv[1:])
    finally:
        if sys.stdin and sys.stdin.isatty():
            input("\nPress Enter to close.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
