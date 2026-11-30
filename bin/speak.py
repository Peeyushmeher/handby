"""speak [--reply] "<text>"  -> queue text on the voice relay. Exit 2 if the relay is down."""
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

p = argparse.ArgumentParser(prog="speak")
p.add_argument("--reply", action="store_true", help="answer to the user's own question")
p.add_argument("text", nargs="+")
a = p.parse_args()
req = urllib.request.Request(
    "http://127.0.0.1:8787/speak",
    data=json.dumps({"text": " ".join(a.text), "reply": a.reply}).encode(),
    headers={"Content-Type": "application/json", "X-Handby-Token": _token()})
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        print(f"queued {json.load(r)['queued']}")
except urllib.error.HTTPError as e:
    print(f"relay error {e.code}: {e.read().decode(errors='replace')}", file=sys.stderr)
    sys.exit(1)
except urllib.error.URLError as e:
    if isinstance(e.reason, ConnectionRefusedError):
        print("voice relay not running", file=sys.stderr)
        sys.exit(2)
    raise
