"""Phone pairing: one-time QR code -> device secret. Only SHA-256 hashes are stored (devices.json)."""
import hashlib
import hmac
import json
import secrets
import urllib.parse
from pathlib import Path

from relay.naming import APP_SLUG
from relay.tls import write_private

PAIR_TTL_S = 600


def pair_link(mode: str, url: str, code: str, fp: str, pc_name: str, card: bool = False) -> str:
    """<slug>://pair?... : what the QR holds (the CLI's `pair` and the setup page alike). card=1 (O-0187, SEC C1):
    only the elevated `admin pair` tool sets it, when the helper made this cert; the phone then may send cards."""
    q = [("v", "1"), ("m", mode), ("u", url), ("c", code), ("n", pc_name)] + ([("fp", fp)] if fp else [])
    q += [("card", "1")] if card and fp else []
    return f"{APP_SLUG}://pair?" + urllib.parse.urlencode(q)


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class DeviceStore:
    # ponytail: one phone per PC (Q4) - redeem revokes the rest; Task 32 makes it multi-phone.
    def __init__(self, path):
        self.path = Path(path)
        try:
            self._d = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._d = {"pending": None, "devices": []}

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_private(self.path, json.dumps(self._d, indent=2).encode())

    def new_pair_code(self, now: float) -> str:
        code = secrets.token_urlsafe(16)  # 128-bit
        self._d["pending"] = {"code_hash": _h(code), "expires": now + PAIR_TTL_S}
        self._save()
        return code

    def redeem(self, code: str, device_name: str, now: float) -> tuple[str, str] | None:
        p = self._d.get("pending")
        if not p or not code:
            return None
        if now > p["expires"]:
            self._d["pending"] = None
            self._save()
            return None
        if not hmac.compare_digest(_h(code), p["code_hash"]):
            return None  # a wrong guess doesn't burn the real code (128-bit; /pair is rate-limited)
        device_id, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
        self._d["pending"] = None
        self._d["devices"] = [{"device_id": device_id, "device_name": str(device_name)[:100],
                               "paired_at": now, "secret_hash": _h(secret)}]
        self._save()
        return device_id, secret

    def authenticate(self, secret: str) -> str | None:
        if not secret:
            return None
        h = _h(secret)
        for d in self._d["devices"]:
            if hmac.compare_digest(h, d["secret_hash"]):
                return d["device_id"]
        return None

    def revoke(self, device_id: str) -> bool:
        keep = [d for d in self._d["devices"] if d["device_id"] != device_id]
        if len(keep) == len(self._d["devices"]):
            return False
        self._d["devices"] = keep
        self._save()
        return True

    def devices(self) -> list[dict]:
        return [{k: v for k, v in d.items() if k != "secret_hash"} for d in self._d["devices"]]

    def is_phone(self, identity: str) -> bool:
        return any(identity == f"phone-{d['device_id']}" for d in self._d["devices"])
