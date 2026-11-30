"""show <path> [caption...]  -> queue a file for the phone. Exit 1 rejected, 2 relay down."""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def _token() -> str:
    """O-0138 final A2: the install's local token (BV_HOME, else ~/.handby)."""
    from pathlib import Path as _P
    home = _P(os.environ["BV_HOME"]) if os.environ.get("BV_HOME") else _P.home() / ".handby"
    try:
        return (home / ".local-token").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
from pathlib import Path

p = argparse.ArgumentParser(prog="show")
p.add_argument("path")
p.add_argument("caption", nargs="*")
a = p.parse_args()
url = os.environ.get("BV_RELAY_URL", "http://127.0.0.1:8787") + "/show"
req = urllib.request.Request(
    url, data=json.dumps({"path": str(Path(a.path).resolve()), "caption": " ".join(a.caption)}).encode(),
    headers={"Content-Type": "application/json", "X-Handby-Token": _token()})
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        out = json.load(r)
    phone = "phone connected" if out.get("phone") else "phone away, sends on next connect"
    print(f"queued {out['queued']} ({phone})")
except urllib.error.HTTPError as e:
    print(f"show rejected: {e.read().decode(errors='replace')}", file=sys.stderr)
    sys.exit(1)
except urllib.error.URLError as e:
    if isinstance(e.reason, ConnectionRefusedError):
        print("voice relay not running", file=sys.stderr)
        sys.exit(2)
    raise
