"""Dev-only LiveKit access for the manual e2e_* / smoke_* scripts (not collected by pytest).

P6: the LiveKit key pair lives in the safety helper's data dir. In in-process mode (a dev home) that is
<home>/helper/, readable by you; with the installed helper (service/daemon) it is not, by design, so these
scripts only run against an in-process stack.
"""
import datetime
from pathlib import Path

from livekit import api

from relay.config import load_config
from relay.helper_api import ROOM, inprocess_data, read_mode

KEYS_FILE = "livekit.env"  # relay/helper/lk.py


def keys(home: Path) -> tuple[str, str]:
    if read_mode(home)["mode"] != "inprocess":
        raise SystemExit("the installed safety helper keeps the LiveKit secret to itself: run these scripts "
                         "against a dev home (BV_HOME) with no helper.json")
    kv = dict(line.split("=", 1) for line in (inprocess_data(home) / KEYS_FILE).read_text(encoding="utf-8")
              .splitlines() if "=" in line)
    return kv["LIVEKIT_API_KEY"], kv["LIVEKIT_API_SECRET"]


def url(cfg=None) -> str:
    cfg = cfg or load_config()
    return f"ws://127.0.0.1:{cfg.livekit_port}"


def token(identity: str, ttl_s: int = 3600, cfg=None) -> str:
    cfg = cfg or load_config()
    k, s = keys(cfg.home)
    return (api.AccessToken(k, s).with_identity(identity).with_ttl(datetime.timedelta(seconds=ttl_s))
            .with_grants(api.VideoGrants(room_join=True, room=ROOM, can_publish=True, can_subscribe=True,
                                         can_update_own_metadata=True)).to_jwt())


def phone_identity(cfg=None) -> str:
    """phone-<device_id> of the paired phone (P6: the relay listens to no other identity), from the running relay."""
    import json
    import urllib.request
    from relay.config import local_headers
    cfg = cfg or load_config()
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.speak_port}/setup/status", headers=local_headers(cfg.home))
    with urllib.request.urlopen(req, timeout=30) as r:
        devs = json.load(r).get("devices") or []
    if not devs:
        raise SystemExit("pair a phone first (`handby pair`): the relay only hears the paired phone")
    return f"phone-{devs[0]['id']}"
