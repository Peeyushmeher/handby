"""P6 helper core: all helper state and every rule of relay/helper_api.py §2. No I/O to the relay; the transport
(server.py / web.py / InProcess) calls Core.dispatch(method, args, role).

Ported from relay/approvals.py (tiers, FLOOR, policy, Audit, verify_chain, P256Verifier, signed_message),
relay/pairing.py (DeviceStore) and relay/buy.py (caps, ledger). Design rule (plan §0): every call may be the
hostile agent; nothing grants anything without a phone signature, a phone bearer secret, or an admin caller.

Files in the data dir (helper-only ACL): state.json (everything but cards and audit), cards.json, audit.log,
tls/{cert,key}.pem. ponytail: one state file rewritten per change; the call rate is a few per minute.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import re
import secrets
import shutil
import ssl
import sys
import threading
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from relay import helper_api as api
from relay.helper import jwt, store
from relay.helper.elevate import ADMIN_ACTIONS, CHECKS, Refused, approve_word
from relay.helper_api import ADMIN, OWNER, HelperError

log = logging.getLogger("relay.helper.core")

# ---------- tiers (moved here from approvals.py; approvals.py re-exports them) ----------

TIER_NAMES = {0: "auto", 1: "voice", 2: "phone", 3: "pc"}
UNKNOWN_TIER = 2
TIMEOUT_S = {1: 60, 2: 120}
MAX_TIMEOUT_S = 600
DEFAULT_ACTIONS = {
    "read_files": 0, "web_search": 0, "web_fetch": 0, "read_mail_agent_profile": 0, "open_app": 0,
    "draft_email": 0, "send_email": 0, "send_message": 0,
    "create_account": 1, "start_trial": 1, "cancel_subscription": 1,
    "confirm_item": 1, "phone_call": 1, "install_user_app": 1, "edit_outside_git": 1, "fill_form_no_submit": 1,
    "sign_in_existing_session": 1,
    "admin_install": 2, "admin_script": 2, "credential_fill": 2, "payment_under_cap": 2,
    "payment": 2, "bulk_delete": 2, "money_transfer": 2, "desktop_control_on": 2, "pair_new_device": 2,
    "desktop_consent": 2, "resume_agent": 2, "lower_approval_tiers": 2, "remove_phone": 2,
    "delete_outside_workspace": 2, "change_account_settings": 2, "otp_autofill": 2,
    "raise_caps": 3, "change_tiers": 3, "enable_admin_helper": 3, "enable_desktop_control": 3,
    "reset_primary_email": 3, "export_vault": 3, "crypto_or_wire_transfer": 3, "disable_audit_log": 3,
}
FLOOR = {k: 3 for k, v in DEFAULT_ACTIONS.items() if v == 3}
FLOOR.update({k: 2 for k in ("payment", "payment_under_cap", "credential_fill", "bulk_delete", "money_transfer",
                             "desktop_control_on", "pair_new_device", "desktop_consent", "resume_agent",
                             "lower_approval_tiers", "remove_phone",
                             "admin_script")})  # PLAN-REVIEW edit 15 (admin_script)
FLOOR.update({k: 1 for k in ("create_account", "start_trial", "cancel_subscription")})
HALT_OK = {"resume_agent", "remove_phone"}
# review S5: the Face ID reason / notification of a gate is the helper's text, never the caller's (the agent's)
GATE_SUMMARY = {"pair_new_device": "Pair a new phone with this computer? This phone will then be removed.",
                "remove_phone": "Remove this phone from this computer? Say no if you didn't ask for this.",
                "resume_agent": "Resume the agent after Stop?",
                "lower_approval_tiers": "Ask less often before some actions? (changed on this computer)",
                "desktop_control_on": "Let the agent control this computer's screen, mouse and keyboard?"}
ACTION_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
SITE_RE = re.compile(r"^(?=.{4,100}$)([a-z0-9-]+\.)+[a-z]{2,}$")
PAIR_TTL_S = 600
KEY_SLOT_S = 600
KEEP_DECIDED_S = 24 * 3600   # decided approvals are kept this long (proofs live 10 min, card fills 10 min)
EVENTS_KEEP = 500
CARD_ONCE_S = 1800  # O-0187: a card typed on the phone lives this long, in helper memory only
CARD_NONCE_S = 120
CARD_FIELDS_ALL = ("number", "expiry", "name", "cvc")


def default_policy() -> dict:
    return {"unknown_tier": UNKNOWN_TIER, "actions": dict(DEFAULT_ACTIONS)}


def tier_of(policy: dict, action: str) -> int:
    t = policy["actions"].get(action, policy["unknown_tier"])
    return max(t, FLOOR.get(action, 0))


def signed_message(payload: str, decision: str) -> bytes:
    """Exactly what the phone signs: the payload string it was sent, a newline, the decision word."""
    return f"{payload}\n{decision}".encode("utf-8")


class P256Verifier:
    """Secure Enclave keys: P-256, X9.63 uncompressed public key, DER ECDSA over SHA-256(message)."""

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        try:
            key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public_key)
            key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False


# ---------- audit log ----------

GENESIS = "0" * 64


class Audit:
    """Append-only JSON lines; "prev" = SHA-256 of the previous line's bytes. Only the helper can write the file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._prev, self.count = GENESIS, 0
        self._ok_at = None  # (size, mtime_ns) when the chain was last known intact
        if self.path.exists():
            lines = self.path.read_bytes().splitlines()
            self.count = len(lines)
            if lines:
                self._prev = hashlib.sha256(lines[-1]).hexdigest()

    def write(self, event: str, **fields) -> dict:
        rec = {"t": round(time.time(), 3), "event": event, **fields, "prev": self._prev}
        line = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        was_ok = self._ok_at is not None and self._ok_at == self._stat()
        with open(self.path, "ab") as f:
            f.write(line + b"\n")
        self._prev = hashlib.sha256(line).hexdigest()
        self.count += 1
        self._ok_at = self._stat() if was_ok else None  # our own append keeps an intact chain intact
        return rec

    def _stat(self):
        try:
            st = self.path.stat()
            return st.st_size, st.st_mtime_ns
        except OSError:
            return None

    def intact(self) -> bool:
        """al-fable-2 #5: status is polled; re-hash the whole file only when someone else changed it.
        ponytail: (size, mtime) as the change test; an edit that restores both is admin-only, as is the file."""
        at = self._stat()
        if at is not None and at == self._ok_at:
            return True
        ok = verify_chain(self.path) is None
        self._ok_at = at if ok else None
        return ok

    def tail(self, n: int = 20) -> list[dict]:
        if n <= 0:
            return []
        try:  # read back from the end only as far as n lines need (the log is never trimmed)
            with open(self.path, "rb") as f:
                end = pos = f.seek(0, 2)
                buf = b""
                while pos > 0 and buf.count(b"\n") <= n:
                    pos = max(0, pos - 65536)
                    f.seek(pos)
                    buf = f.read(end - pos)
            lines = buf.splitlines()[-n:]
        except OSError:
            return []
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out


def verify_chain(path: Path) -> int | None:
    """None = intact; else the 1-based number of the first line whose "prev" doesn't match."""
    prev = GENESIS
    try:
        lines = Path(path).read_bytes().splitlines()
    except OSError:
        return None
    for i, ln in enumerate(lines, 1):
        try:
            if json.loads(ln).get("prev") != prev:
                return i
        except ValueError:
            return i
        prev = hashlib.sha256(ln).hexdigest()
    return None


# ---------- helpers ----------

def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _money(s, what: str) -> Decimal:
    try:
        d = Decimal(str(s).strip().lstrip("$"))
    except InvalidOperation:
        raise HelperError("bad_request", f"{what}: want an amount like 22.50, got {s!r}") from None
    if not d.is_finite() or d <= 0 or d > Decimal("1000000"):
        raise HelperError("bad_request", f"{what}: want an amount above 0, got {s!r}")
    return d.quantize(Decimal("0.01"))


def _clean_params(params: dict, action: str = "") -> dict:  # an admin_script over its cap is refused by its check
    long = action == "admin_script"
    return {str(k)[:64]: str(v)[:4096 if long and k == "script" else 500] for k, v in list(params.items())[:20]}


def _valid_key(key_id, pub) -> bool:
    try:
        raw = base64.b64decode(pub, validate=True)
    except (ValueError, TypeError):
        return False
    return isinstance(key_id, str) and 0 < len(key_id) <= 64 and len(raw) == 65 and raw[0] == 4


def luhn(number: str) -> bool:
    if not (number.isascii() and number.isdigit()):  # SEC C4: Arabic-Indic / superscript digits are not card digits
        return False
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def cert_fp(cert_pem: str) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()


READ_ONLY = {"hello", "status", "events", "room_token", "kick", "policy_get", "caps_get", "ledger", "audit_tail",
             "audit_verify", "approval_get", "phone_token"}


def vault_key(data: Path, last4: str) -> str:
    """B2: the in-process helper's keyring account for a card: per data dir, and not relay/card.py's key
    (migrate_user clears those)."""
    return f"{last4}@{hashlib.sha256(str(Path(data).resolve()).encode()).hexdigest()[:12]}"


def forget_inprocess_cards(data: Path, keyring_store=None) -> tuple[int, int]:
    """hb-win-test B7: `uninstall --purge` in in-process mode: delete the helper's cards from the OS keyring.
    Returns (deleted, failed); "not there" counts as deleted."""
    try:
        cards = store.read_sealed_json(Path(data) / "cards.json", {}, Path(data) / "seal.key")
    except ValueError:  # L1: can't read the list, so we can't say the keyring is clean: report one failure
        return 0, 1
    except OSError:
        return 0, 0
    cards = cards if isinstance(cards, dict) else {}
    kr = keyring_store
    if kr is None:
        import keyring as kr
    deleted = failed = 0
    for last4 in cards:
        try:
            kr.delete_password(Core.VAULT_SERVICE, vault_key(data, last4))
            deleted += 1
        except Exception:  # not found (PasswordDeleteError), or a locked / refused keychain
            try:
                gone = kr.get_password(Core.VAULT_SERVICE, vault_key(data, last4)) is None
            except Exception:
                gone = False
            deleted, failed = (deleted + 1, failed) if gone else (deleted, failed + 1)
    return deleted, failed


class Core:
    """cfg keys: helper_api.CORE_CFG_KEYS. lk_api_key / lk_api_secret may be left out: the core then makes its own
    pair once and keeps it in state.json (livekit_keys() gives it to lk.py, in this process only)."""

    def __init__(self, data: Path, cfg: dict | None = None, verifier=None, clock: Callable[[], float] = time.time,
                 kicker: Callable[[str], None] | None = None):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.cfg = dict(cfg or {})
        self.verifier = verifier or P256Verifier()
        self.installer: Callable[[dict], dict] | None = None  # O-0170: the install service's client (host sets it)
        self.clock = clock
        self._kicker = kicker
        self.lock = threading.RLock()
        self._cond = threading.Condition(self.lock)
        self.events: list[dict] = []
        self.seq = 0
        self.once_cards: dict[str, dict] = {}   # O-0187: last4 -> phone card (never on disk)
        self.card_nonces: dict[str, tuple[str, float]] = {}  # nonce -> (device_id, expires)
        self.values: dict[str, dict] = {}       # PLAN-pay2: approval id -> phone-typed value (RAM only, never saved)
        self.boot = secrets.token_hex(8)  # al-fable-2 #9: lets the relay tell a restart from a quiet helper
        self.audit = Audit(self.data / "audit.log")
        self.state_path, self.cards_path = self.data / "state.json", self.data / "cards.json"
        # P2: AES-GCM key file for the Mac (Windows uses DPAPI, no key file). The installer should pass a path
        # outside the data dir (the root-owned code folder's run side); the data dir is the fallback.
        self.cards_error = ""  # M1: "unreadable" while status can't open cards.json
        self.seal_key = Path(self.cfg.get("seal_key_path") or self.data / "seal.key")
        try:
            st = store.read_json(self.state_path, None)
            if st is not None and not isinstance(st, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:
            # fail closed: keep the broken file for a person, start stopped with no phone (pair again)
            log.error("state.json unreadable (%s): starting stopped", e)
            shutil.copyfile(self.state_path, self.data / f"state.broken-{int(self.clock())}.json")
            st = {"stopped": True, "ever_paired": True}  # review R3: fail closed: pairing is admin-only after a broken state
            self.audit.write("state_broken", reason=str(e)[:200])
        self.st = self._fill(st or {"stopped": False})
        self._scrub_plaintext_cards()
        for read in (self._cards, self._profile):  # M2: an old plain file is sealed now, in every mode
            try:
                read()
            except (OSError, ValueError) as e:
                log.error("%s unreadable at start (%s)", read.__name__, e)
        if "lk" not in self.st and not self.cfg.get("lk_api_key"):
            self.st["lk"] = {"key": "API" + secrets.token_hex(6), "secret": secrets.token_urlsafe(32)}
            self._save()

    @staticmethod
    def _fill(st: dict) -> dict:
        st.setdefault("stopped", False)
        st.setdefault("desktop_enabled", False)
        st.setdefault("devices", {})
        st.setdefault("pending_code", None)
        st.setdefault("revoke_pending", {})
        st.setdefault("policy", default_policy())
        st.setdefault("caps", {"per_order": None, "per_day": None})
        st.setdefault("approvals", {})
        st.setdefault("ledger", [])
        st.setdefault("key_slot_until", 0)
        st.setdefault("phone_card", False)    # O-0187: admin switch (`handby admin phone-card on`)
        st.setdefault("tls_imported", False)  # the token-site cert came from the pre-P6 install
        st.setdefault("ever_paired", bool(st["devices"]))  # review M1: an empty list after a pairing is no first setup
        return st

    def _save(self) -> None:
        now = self.clock()
        self.st["approvals"] = {k: a for k, a in self.st["approvals"].items()
                                if a["decision"] == "pending" or now - a["decided_at"] < KEEP_DECIDED_S}
        store.write_json(self.state_path, self.st)

    def livekit_keys(self) -> tuple[str, str]:
        """(api key, api secret) for lk.py's livekit.yaml. Python-only: never a method on the wire."""
        if self.cfg.get("lk_api_key"):
            return self.cfg["lk_api_key"], self.cfg["lk_api_secret"]
        return self.st["lk"]["key"], self.st["lk"]["secret"]

    # ---------- entry point ----------
    def dispatch(self, method: str, args: dict, role: str) -> Any:
        args = api.check_args(method, args or {}, role)
        if method == "events":  # long-poll: waits on the Condition, which releases the lock
            return self.m_events(**args)
        with self.lock:
            self.role = role
            changed = self._tick()
            try:
                return getattr(self, "m_" + method)(**args)
            finally:
                if changed or method not in READ_ONLY:
                    self._save()

    def call(self, method: str, args: dict | None = None) -> Any:
        """The Helper protocol, as the owner (InProcess mode)."""
        return self.dispatch(method, args or {}, OWNER)

    # ---------- internals ----------
    def _event(self, kind: str, **fields) -> None:
        self.seq += 1
        self.events.append({"seq": self.seq, "kind": kind, "t": self.clock(), **fields})
        del self.events[:-EVENTS_KEEP]
        self._cond.notify_all()

    def _tick(self) -> bool:
        """Time-based changes: lost-phone removals that are due, pending approvals past their time."""
        now, changed = self.clock(), False
        for dev, d in list(self.st["devices"].items()):  # review T2: an unconfirmed pairing expires
            if d.get("confirmed") is False and now - d["added"] >= PAIR_TTL_S:
                self._do_revoke(dev, "not confirmed on the computer")
                changed = True
        # review M2: no lost-phone timer any more (it removed a keyed phone on the agent's word alone)
        if self.st["revoke_pending"]:
            self.st["revoke_pending"] = {}
            changed = True
        for a in self.st["approvals"].values():
            if a["decision"] == "pending" and now > a["expires_at"]:
                self._decide(a, "timeout", "")
                changed = True
        return changed

    def _kick(self, identity: str) -> None:
        try:
            if self._kicker:
                self._kicker(identity)
            elif self.cfg.get("lk_relay_url"):
                key, secret = self.livekit_keys()
                jwt.remove_participant(self.cfg["lk_relay_url"], key, secret, api.ROOM, identity)
        except Exception as e:  # not in the room, or livekit down: the token is useless once the device is gone
            log.info("kick %s: %s", identity, e)

    def _do_revoke(self, dev: str, why: str) -> None:
        self.st["revoke_pending"].pop(dev, None)
        if self.st["devices"].pop(dev, None) is not None:
            self.audit.write("device_revoked", device=dev, why=why)
            self._event("device_revoked", device_id=dev, why=why)
            self._kick(f"phone-{dev}")
        for a in self.st["approvals"].values():  # a removed phone's unused yes can't be spent after it's gone
            if a.get("verified") and not a.get("used") and str(a.get("by", "")).startswith(f"phone:{dev}:"):
                a["used"] = True

    def _proven(self, approval_id: str | None, action: str, params: dict | None = None) -> dict:
        """approved(action): signature-verified, tier >= 2, unused, < PROOF_MAX_AGE_S old, matching params. Used up."""
        a = self.st["approvals"].get(approval_id or "")
        if self.st["stopped"] and action not in HALT_OK:  # review S3: no proof counts during Stop
            self.audit.write("proof_refused", action=action, approval_id=str(approval_id)[:32], why="stopped")
            raise HelperError("stopped", f"stopped: resume first ({action})")
        ok = (a is not None and a["action"] == action and a["decision"] == "approved" and a["verified"]
              and a["tier"] >= 2 and not a["used"] and self.clock() - a["decided_at"] < api.PROOF_MAX_AGE_S
              and all(a["params"].get(k) == v for k, v in (params or {}).items()))
        if not ok:
            self.audit.write("proof_refused", action=action, approval_id=str(approval_id)[:32])
            raise HelperError("needs_approval", f"needs a Face ID approval for {action}")
        a["used"] = True
        return a

    @staticmethod
    def _signing_key(d: dict | None) -> dict | None:
        """The phone's Face ID key if it may sign. review R2: a key imported from the old install came from files /
        an OS store the agent could write before P6, so it signs nothing until the phone pairs again."""
        k = d.get("key") if d else None
        if d and d.get("confirmed") is False:  # review T1: an unconfirmed admin-pair device signs nothing
            return None
        return k if k and not k.get("migrated") else None

    def _phone(self, secret: str) -> str:
        h = _h(secret) if secret else ""
        for d in self.st["devices"].values():
            if h and hmac.compare_digest(h, d["secret_hash"]):
                if d.get("confirmed") is False:  # review T1: nothing until confirmed. 409, not 401: the app forgets on 401
                    raise HelperError("conflict", "waiting for the computer to confirm this phone")
                return d["device_id"]
        raise HelperError("forbidden", "unknown phone")

    def _spent_today(self, currency: str) -> Decimal:
        """review S4: every currency counts against the one cap (the currency is the agent's text). ponytail: no FX;
        stricter, never looser."""
        today = date.fromtimestamp(self.clock()).isoformat()
        return sum((Decimal(r["total"]) for r in self.st["ledger"] if r.get("day") == today), Decimal(0))

    def _over_cap(self, amount: Decimal, currency: str) -> str:
        caps = self.st["caps"]
        if caps["per_order"] and amount > Decimal(caps["per_order"]):
            return f"over the per-order cap of {caps['per_order']}"
        spent = self._spent_today(currency)
        if caps["per_day"] and spent + amount > Decimal(caps["per_day"]):
            return f"over the per-day cap of {caps['per_day']} ({spent} spent today)"
        return ""

    def _decide(self, a: dict, decision: str, by: str, verified: bool = False, reason: str = "") -> None:
        a.update(decision=decision, by=by, verified=verified, decided_at=self.clock())
        self.audit.write("decided", id=a["id"], action=a["action"], tier=a["tier"], params=a["params"],
                         decision=decision, by=by, verified=verified, reason=reason)
        if decision == "approved" and a["kind"] == "payment":
            self.st["ledger"].append({**a["params"], "payment_id": a["id"], "t": int(self.clock()),
                                      "day": date.fromtimestamp(self.clock()).isoformat()})

    # hb-win-test B2: in-process mode the data dir is a normal user file (no helper-only ACL), so the number, expiry
    # and name go to the OS keyring (Credential Manager / Keychain) as before P6; cards.json keeps last4 + expiry.
    # The service / daemon keeps them in its own ACL'd cards.json. ponytail: same-user keyring, see relay/card.py.
    VAULT_SERVICE = f"{api.APP_SLUG}-helper-card"

    def _vault(self):
        if self.cfg.get("mode") != "inprocess":
            return None
        if self.cfg.get("vault") is None:
            import keyring
            self.cfg["vault"] = keyring
        return self.cfg["vault"]

    def _vault_key(self, last4: str) -> str:
        return vault_key(self.data, last4)

    def _scrub_plaintext_cards(self) -> None:
        if self.cfg.get("mode") != "inprocess" or not self.cards_path.exists():
            return
        try:
            cards = self._cards()
        except ValueError as e:  # unreadable sealed file: leave it for a person, nothing to scrub
            log.error("cards.json unreadable (%s)", e)
            return
        if not any("number" in c for c in cards.values() if isinstance(c, dict)):
            return
        for last4, c in cards.items():
            if isinstance(c, dict) and "number" in c:
                try:  # move it to the keyring; if that fails the number is dropped all the same (add it again)
                    self._vault().set_password(self.VAULT_SERVICE, self._vault_key(last4), json.dumps(
                        {"number": c["number"], "exp": c.get("exp", ""), "name": c.get("name", "")}))
                except Exception as e:
                    log.error("card ending %s: keyring unavailable (%s): plaintext number wiped, add it again", last4, e)
                cards[last4] = {"exp": c.get("exp", "")}
        self._cards_save(cards)
        self.audit.write("card_plaintext_wiped", cards=len(cards))

    def _cards(self) -> dict:
        # PLAN-pay2 P2: sealed on disk. A broken / wrong-key file raises ValueError: never a silent empty list
        # (the next add would overwrite the real cards). status / add / remove surface it as a helper error.
        d = store.read_sealed_json(self.cards_path, {}, self.seal_key)
        if not isinstance(d, dict):
            raise ValueError("cards file is not an object")
        return d

    def _cards_or_empty(self) -> dict:
        """M1: status must stay up when cards.json is unreadable (the relay halts and pairing breaks otherwise).
        card add / remove / release still fail closed through _cards()."""
        self.cards_error = ""
        try:
            return self._cards()
        except (OSError, ValueError) as e:
            self.cards_error = "unreadable"
            log.error("cards.json unreadable (%s)", e)
            return {}

    def _cards_save(self, cards: dict) -> None:
        store.write_sealed_json(self.cards_path, cards, self.seal_key)

    def _cert_fp(self) -> str:
        if self.cfg.get("cert_fp"):
            return self.cfg["cert_fp"]
        try:
            return cert_fp((self.data / "tls" / "cert.pem").read_text(encoding="ascii"))
        except (OSError, ValueError):
            return ""

    # ---------- methods ----------
    def m_hello(self, api: int):  # noqa: A002 (the wire name)
        from relay.helper_api import API
        if api != API:
            raise HelperError("version", f"helper api {API}, client {api}")
        return {"api": API, "version": self.cfg.get("version", ""), "mode": self.cfg.get("mode", "inprocess"),
                "owner": self.cfg.get("owner", ""), "stopped": self.st["stopped"]}

    def m_status(self):
        now = self.clock()
        running = self.cfg.get("livekit_running")
        return {"stopped": self.st["stopped"], "desktop_enabled": self.st["desktop_enabled"],
                "devices": [{"device_id": d["device_id"], "name": d["name"], "added": d["added"],
                             "has_key": bool(self._signing_key(d)), "confirmed": d.get("confirmed") is not False, "key_migrated": bool((d.get("key") or {}).get("migrated")),
                             "key_fp": hashlib.sha256(base64.b64decode(d["key"]["pub"])).hexdigest()[:16]
                             if d.get("key") else "",
                             # O-0186 A1: the elevated step pins this into the install service's own dir
                             "key_sha256": hashlib.sha256(base64.b64decode(d["key"]["pub"])).hexdigest()
                             if d.get("key") else ""} for d in self.st["devices"].values()],
                "policy": self.m_policy_get(), "caps": dict(self.st["caps"]),
                "cards": [{"last4": k, "exp": c["exp"]} for k, c in sorted(self._cards_or_empty().items())]
                + [{"last4": k, "exp": c["exp"], "once": True, "until": int(c["until"])}
                   for k, c in sorted(self._once().items())],
                "phone_card": self.st["phone_card"],
                **({"cards_error": self.cards_error} if self.cards_error else {}),
                "pending": [{k: a[k] for k in ("id", "action", "tier", "summary", "params", "expires_at")}
                            for a in self.st["approvals"].values()
                            if a["decision"] == "pending" and a["expires_at"] >= now],
                "audit_ok": self.audit.intact(),
                "livekit_running": bool(running()) if callable(running) else False,
                "revoke_pending": [{"device_id": d, "since": s, "due": s + api.REVOKE_WAIT_S}
                                   for d, s in self.st["revoke_pending"].items()]}

    def m_events(self, after: int, timeout_s: float = 0):
        end = time.monotonic() + max(0.0, min(float(timeout_s), api.EVENTS_MAX_WAIT_S))
        with self._cond:
            if after > self.seq:  # the helper restarted: start over
                after = 0
            while self.seq <= after and (left := end - time.monotonic()) > 0:
                self._cond.wait(left)
            return {"seq": self.seq, "events": [e for e in self.events if e["seq"] > after], "boot": self.boot}

    def m_room_token(self):
        key, secret = self.livekit_keys()
        return {"url": self.cfg.get("lk_relay_url", ""),
                "token": jwt.join_token(key, secret, api.RELAY_IDENTITY, api.ROOM, api.RELAY_TOKEN_TTL_S)}

    def m_kick(self, identity: str):
        self._kick(identity[:80])
        return {}

    def m_pair_code(self, approval_id: str | None = None):
        if self.role != ADMIN:  # admin = at the computer (as for resume)
            if self.st["devices"]:
                if not any(self._signing_key(d) for d in self.st["devices"].values()):  # nobody can sign it
                    raise HelperError("forbidden", f"the paired phone has no Face ID key: pair at the computer "
                                                   f"with `{api.APP_SLUG} admin pair` (needs admin)")
                self._proven(approval_id, "pair_new_device")
            elif self.st["ever_paired"]:  # review M1: a removed phone is not a first setup
                raise HelperError("forbidden", f"a phone was paired here before: pair the new one at the computer "
                                               f"with `{api.APP_SLUG} admin pair` (needs admin)")
        code = secrets.token_urlsafe(16)
        # review T1: a code made by admin (`admin pair`) is shown on screen, so whoever redeems it first is only a
        # candidate until the person confirms it on the PC (pair_confirm). An owner code needed the phone's yes.
        self.st["pending_code"] = {"code_hash": _h(code), "expires": self.clock() + PAIR_TTL_S,
                                   "needs_confirm": self.role == ADMIN}
        self.audit.write("pair_code", by=self.role)
        out = {"url": self.cfg.get("pair_url", ""), "code": code, "fp": self._cert_fp(),
               "mode": self.cfg.get("pair_mode", "lan")}
        if self.role == ADMIN:  # SEC C1: only the elevated `admin pair` tool may tell the phone "cards ok here"
            out["card_ok"] = not self._card_place_refusal()
        return out

    def m_revoke(self, device_id: str, approval_id: str | None = None):
        d = self.st["devices"].get(device_id)
        if d is None:
            raise HelperError("not_found", "no such device")
        if self.role == ADMIN:  # at the computer: a lost phone, or one with no Face ID key
            self._do_revoke(device_id, "removed at the computer (admin)")
            return {"revoked": True}
        if not self._signing_key(d):  # review M1/R2: else revoke + pair = a takeover with no proof
            raise HelperError("forbidden", f"this phone has no Face ID key: remove it at the computer with "
                                           f"`{api.APP_SLUG} admin revoke {device_id}` (needs admin)")
        self._proven(approval_id, "remove_phone")  # review M2: the phone's yes, or admin; no timer
        self._do_revoke(device_id, "approved on the phone")
        return {"revoked": True}

    def m_pair_confirm(self, device_id: str):
        """Admin (`admin pair` on "yes"): the candidate becomes the phone, and the old phone goes (one per PC)."""
        d = self.st["devices"].get(device_id)
        if d is None:
            raise HelperError("not_found", "no such device (not confirmed in time?)")
        d["confirmed"] = True
        for old in [x for x in self.st["devices"] if x != device_id]:
            self._do_revoke(old, "replaced by a new pairing")
        self.audit.write("device_confirmed", device=device_id)
        self._event("device_paired", device_id=device_id, has_key=bool(d.get("key")), confirmed=True)
        return {"confirmed": True}

    def m_revoke_cancel(self, device_id: str):
        if self.st["revoke_pending"].pop(device_id, None) is not None:
            self.audit.write("device_kept", device=device_id)
            self._event("revoke_cancelled", device_id=device_id)
        return {}

    def _create(self, action: str, params: dict, summary: str, timeout_s, kind: str = "plain") -> dict:
        if not ACTION_RE.match(action):
            raise HelperError("bad_request", "action must match [a-z0-9_.-]{1,64}")
        params, summary = _clean_params(params, action), GATE_SUMMARY.get(action, str(summary)[:300])
        if action in ADMIN_ACTIONS:  # O-0170/O-0222: the card says exactly what runs; refused, never cut
            check, card, _ = CHECKS[action]
            try:
                summary = card(check(params))
            except Refused as e:
                raise HelperError("bad_request", f"{action}: {e}") from None
        tier = tier_of(self.st["policy"], action)
        rid = secrets.token_hex(8)
        a = {"id": rid, "action": action, "tier": tier, "params": params, "summary": summary, "kind": kind,
             "payload": "", "expires_at": 0, "decision": "pending", "by": "", "verified": False,
             "decided_at": 0.0, "used": False, "released": []}
        self.st["approvals"][rid] = a
        self.audit.write("requested", id=rid, action=action, tier=tier, params=params, summary=summary)
        if self.st["stopped"] and action not in HALT_OK:
            self._decide(a, "denied", "kill-switch", reason="stopped: resume first")
            return {"id": rid, "decision": "denied", "by": "kill-switch", "reason": "stopped: resume first"}
        if tier == 0:
            self._decide(a, "approved", "auto")
            return {"id": rid, "decision": "approved", "by": "auto"}
        if tier == 3:
            why = "only at the computer: do it there by hand"
            self._decide(a, "denied", "policy", reason=why)
            return {"id": rid, "decision": "denied", "by": "policy", "reason": why}
        timeout = min(float(timeout_s or TIMEOUT_S[tier]), MAX_TIMEOUT_S)
        a["expires_at"] = int(self.clock() + timeout)
        a["payload"] = api.canon({"v": 1, "id": rid, "nonce": secrets.token_hex(16), "action": action,
                                  "params": params, "summary": summary, "tier": tier,
                                  "expires_at": a["expires_at"], "pc": self.cfg.get("pc_name", "")})
        return {"id": rid, "tier": tier, "tier_name": TIER_NAMES[tier], "payload": a["payload"],
                "expires_at": a["expires_at"], "decision": "pending"}

    def m_approval_create(self, action: str, params: dict | None = None, summary: str = "", timeout_s=None):
        return self._create(action, params or {}, summary, timeout_s)

    def m_approval_respond(self, id: str, decision: str, device_id: str = "", via: str = "phone",  # noqa: A002
                           sig: str = "", key_id: str = ""):
        a = self.st["approvals"].get(id)
        if a is None:
            raise HelperError("not_found", "no such approval")
        if decision not in ("approve", "deny") or via not in ("phone", "phone-tap", "voice"):
            raise HelperError("bad_request", "decision approve|deny; via phone|phone-tap|voice")
        if a["decision"] != "pending":
            return {"id": id, "decision": a["decision"], "by": a["by"]}
        by = f"relay:{via}:{device_id}"[:100] if device_id else f"relay:{via}"
        if decision == "deny":  # refusing needs no proof: it only makes things safer
            self._decide(a, "denied", by)
            return {"id": id, "decision": "denied", "by": by}
        if self.clock() > a["expires_at"]:
            self._decide(a, "timeout", "")
            raise HelperError("expired", "too late")
        if a["tier"] == 1:  # relay-trusted (plan §0): never proof for a helper gate
            self._decide(a, "approved", by)
            return {"id": id, "decision": "approved", "by": by}
        d = self.st["devices"].get(device_id)
        if d and d.get("key") and d["key"].get("migrated"):
            self.audit.write("signature_refused", id=id, device=device_id[:32], reason="key from the old install")
            raise HelperError("forbidden", f"this phone's Face ID key came from the old install: pair it again "
                                           f"(`{api.APP_SLUG} admin pair`)")
        key = self._signing_key(d)
        try:
            ok = (bool(key) and via == "phone" and key_id == key["key_id"] and self.verifier.verify(
                base64.b64decode(key["pub"]), signed_message(a["payload"], approve_word(a["action"])),
                base64.b64decode(sig, validate=True)))
        except Exception:
            ok = False
        if not ok:
            self.audit.write("signature_refused", id=id, device=device_id[:32], key_id=str(key_id)[:64],
                             reason="no key for this phone" if not key else "bad signature")
            raise HelperError("denied", "no key for this phone" if not key else "bad signature")
        if a["kind"] == "payment":  # caps again at the yes: two payments asked at once can't both slip under
            why = self._over_cap(Decimal(a["params"]["total"]), a["params"]["currency"])
            if why:
                self._decide(a, "denied", "cap", reason=why)
                return {"id": id, "decision": "denied", "by": "cap"}
        by = f"phone:{device_id}:{key['key_id']}"
        if a["action"] in ADMIN_ACTIONS:  # the install service re-verifies this exact signature itself
            a.update(sig=sig, device=device_id)
        self._decide(a, "approved", by, verified=True)
        return {"id": id, "decision": "approved", "by": by}

    def m_approval_close(self, id: str, decision: str, by: str = ""):  # noqa: A002
        a = self.st["approvals"].get(id)
        if a is None:
            raise HelperError("not_found", "no such approval")
        if decision not in ("timeout", "denied"):
            raise HelperError("bad_request", "decision timeout|denied")
        if a["decision"] == "pending":
            self._decide(a, decision, str(by)[:100])
        return {}

    def m_approval_get(self, id: str):  # noqa: A002
        a = self.st["approvals"].get(id)
        if a is None:
            raise HelperError("not_found", "no such approval")
        return {k: v for k, v in a.items() if k not in ("kind", "released")}

    def m_stop(self, why: str = "stop"):
        self.st["stopped"] = True
        n = 0
        for a in self.st["approvals"].values():
            if a["decision"] == "pending" and a["action"] not in HALT_OK:
                self._decide(a, "denied", "kill-switch", reason=why[:100])
                n += 1
            elif a["decision"] == "approved" and a["action"] not in HALT_OK and a["kind"] != "payment":
                a["used"] = True  # review S3: a proof signed before Stop is void after it
        self.once_cards.clear()  # O-0187: Stop forgets every card typed on the phone
        self.card_nonces.clear()
        self.values.clear()      # and every value typed on it
        self.audit.write("kill_switch", on=True, why=why[:100], denied=n, by=self.role)
        self._event("stopped", why=why[:100])
        return {"stopped": True, "denied": n}

    def _resume(self, via: str) -> dict:
        if self.st["stopped"]:
            self.st["stopped"] = False
            self.audit.write("kill_switch", on=False, via=via)
            self._event("resumed", via=via)
        return {"stopped": False}

    def m_resume(self, approval_id: str | None = None):
        if self.role == ADMIN:
            return self._resume("admin")
        self._proven(approval_id, "resume_agent")
        return self._resume("phone")

    def m_policy_get(self):
        pol = self.st["policy"]
        return {"v": 1, "unknown_tier": pol["unknown_tier"],
                "actions": {k: tier_of(pol, k) for k in pol["actions"]}, "floor": dict(FLOOR), "tiers": TIER_NAMES}

    def m_policy_set(self, actions: dict, unknown_tier: int | None = None, approval_id: str | None = None):
        for k, v in actions.items():
            if not (isinstance(k, str) and ACTION_RE.match(k)) or isinstance(v, bool) or v not in TIER_NAMES:
                raise HelperError("bad_request", f"bad entry {k!r}: {v!r}")
        if unknown_tier is not None and unknown_tier not in TIER_NAMES:
            raise HelperError("bad_request", "unknown_tier 0-3")
        old = self.st["policy"]
        new = {"unknown_tier": old["unknown_tier"] if unknown_tier is None else unknown_tier,
               "actions": {k: max(int(v), FLOOR.get(k, 0)) for k, v in actions.items()}}
        names = set(old["actions"]) | set(new["actions"]) | set(FLOOR)
        if self.role != ADMIN:
            if new["unknown_tier"] < old["unknown_tier"]:
                raise HelperError("forbidden", "lowering the tier for unlisted actions is done as admin")
            if any(FLOOR.get(k) == 3 and tier_of(new, k) != tier_of(old, k) for k in names):
                raise HelperError("forbidden", "PC-only actions are changed as admin, at the computer")
            if any(tier_of(new, k) < tier_of(old, k) for k in names):
                self._proven(approval_id, "lower_approval_tiers",
                             {"diff_sha256": api.actions_sha256(actions, unknown_tier)})
        self.st["policy"] = new
        self.audit.write("policy_changed", by=self.role, actions=new["actions"], unknown_tier=new["unknown_tier"])
        self._event("policy_changed")
        return self.m_policy_get()

    def m_admin_install(self, package_id: str, name: str, publisher: str, url: str | None = None,
                        sha256: str | None = None, size: str | None = None, kind: str = "msi",
                        version: str | None = None, approval_id: str | None = None):
        """Spend the Face ID proof bound to exactly these params, then hand the SIGNED payload to the install service
        (which re-checks it all). Off the lock: a long install never blocks Stop."""
        if self.installer is None:
            raise HelperError("denied", "the install service is not set up on this PC")
        params = {k: v for k, v in (("package_id", package_id), ("url", url), ("sha256", sha256), ("kind", kind),
                                    ("name", name), ("publisher", publisher), ("size", size), ("version", version))
                  if v is not None}  # absent stays absent: the signed params must match exactly
        a = self._proven(approval_id, "admin_install", params)
        if a["params"] != params:
            raise HelperError("needs_approval", "the approval was for a different install")
        req = {"payload": a["payload"], "sig": a.get("sig", ""), "device_id": a.get("device", ""), "params": params}
        self.audit.write("admin_install_started", package_id=package_id, url=url, sha256=sha256, approval_id=a["id"])

        def go():
            try:
                r = {"ok": True, **self.installer(req)}
            except Exception as e:  # noqa: BLE001  (the service's refusal text, shown to the person)
                r = {"ok": False, "error": str(e)[:300]}
            r["package_id"], r["approval_id"] = package_id, a["id"]  # ours, not whatever the service echoed
            with self.lock:
                self.audit.write("admin_install_done", **r)
                self._event("admin_install_done", **r)
        threading.Thread(target=go, name="admin-install", daemon=True).start()
        return {"started": True, "package_id": package_id}

    def m_admin_script(self, purpose: str, script: str, sha256: str, approval_id: str | None = None):
        """O-0222: spend the Face ID proof bound to exactly this script text, then hand the SIGNED payload to the
        install service (which re-checks it all, and its own off switch). Off the lock, like m_admin_install. The
        output goes back to the agent in the event; the audit log keeps only its length."""
        if self.installer is None:
            raise HelperError("denied", "the install service is not set up on this PC")
        params = {"purpose": purpose, "script": script, "sha256": sha256}
        a = self._proven(approval_id, "admin_script", params)
        if a["params"] != params:
            raise HelperError("needs_approval", "the approval was for a different script")
        req = {"action": "admin_script", "payload": a["payload"], "sig": a.get("sig", ""),
               "device_id": a.get("device", ""), "params": params}
        self.audit.write("admin_script_started", sha256=sha256, purpose=purpose, approval_id=a["id"])

        def go():
            try:
                r = {"ok": True, **self.installer(req)}
            except Exception as e:  # noqa: BLE001  (the service's refusal text, shown to the person)
                r = {"ok": False, "error": str(e)[:300]}
            r["sha256"], r["approval_id"] = sha256, a["id"]  # ours, not whatever the service echoed
            with self.lock:
                self.audit.write("admin_script_done", **{k: (len(v) if k in ("stdout", "stderr") else v)
                                                         for k, v in r.items()})
                self._event("admin_script_done", **r)
        threading.Thread(target=go, name="admin-script", daemon=True).start()
        return {"started": True, "sha256": sha256}

    def m_desktop_set(self, enabled: bool, approval_id: str | None = None):
        if enabled and not self.st["desktop_enabled"]:
            self._proven(approval_id, "desktop_control_on")
        if enabled != self.st["desktop_enabled"]:
            self.st["desktop_enabled"] = enabled
            self.audit.write("desktop_control", on=enabled, by=self.role)
            self._event("desktop_changed", enabled=enabled)
        return {"enabled": self.st["desktop_enabled"]}

    def m_caps_get(self):
        return dict(self.st["caps"])

    def m_caps_set(self, **kw):
        old, new = self.st["caps"], dict(self.st["caps"])
        for k, v in kw.items():
            new[k] = None if v in (None, "") else str(_money(v, k.replace("_", "-") + " cap"))
        inf = Decimal("Infinity")
        raised = any((Decimal(new[k]) if new[k] else inf) > (Decimal(old[k]) if old[k] else inf) for k in new)
        if raised and self.role != ADMIN:
            raise HelperError("forbidden", "raising a cap is done at the computer, as admin")
        self.st["caps"] = new
        self.audit.write("buy_caps", by=self.role, **new)
        self._event("caps_changed", **new)
        return dict(new)

    def m_pay_create(self, total: str, currency: str, merchant: str, card: str, item: str, site: str = ""):
        amount = _money(total, "total")
        currency, merchant, item = currency.strip().upper(), merchant.strip()[:80], item.strip()[:200]
        if not CURRENCY_RE.match(currency):
            raise HelperError("bad_request", "currency: a 3-letter code like CAD or USD")
        if not re.fullmatch(r"\d{4}", card):
            raise HelperError("bad_request", "card: the last 4 digits the shop shows, e.g. 5705")
        if not merchant or not item:
            raise HelperError("bad_request", "pay needs merchant and item")
        site = site.strip().lower().removeprefix("www.")
        if site and not SITE_RE.match(site):
            raise HelperError("bad_request", "site: the shop's website, like amazon.ca")
        why = self._over_cap(amount, currency)
        if why:
            self.audit.write("buy_refused", total=str(amount), currency=currency, merchant=merchant, reason=why)
            return {"decision": "denied", "by": "cap", "reason": why + ": change the cap at the computer"}
        params = {"total": str(amount), "currency": currency, "merchant": merchant, "card": card, "item": item}
        if site:
            params["site"] = site
        where = f"{site} ({merchant})" if site else merchant  # review edit 2: the website is in the big line
        return self._create("payment", params,
                            f"Total {currency} {amount} on card ending {card} at {where}: {item}", None,
                            kind="payment")

    def m_ledger(self):
        return list(self.st["ledger"])

    def m_receipt_attach(self, payment_id: str, path: str):
        row = next((r for r in self.st["ledger"] if r.get("payment_id") == payment_id), None)
        if row is None:
            raise HelperError("not_found", "no such payment")
        row["receipt"] = path[:500]
        self.audit.write("buy_receipt", payment_id=payment_id)
        return {}

    def m_card_add(self, number: str, exp: str, name: str):
        num = re.sub(r"[ -]", "", number)
        if not (num.isdigit() and 13 <= len(num) <= 19 and luhn(num)):
            raise HelperError("bad_request", "that card number doesn't look right")
        m = re.fullmatch(r"(0[1-9]|1[0-2])/([0-9]{2})", exp.strip())
        name = name.strip()[:80]
        if not m or not name:
            raise HelperError("bad_request", "want the expiry as MM/YY and the name on the card")
        cards, row = self._cards(), {"number": num, "exp": m.group(0), "name": name}
        vault = self._vault()
        if vault is not None:
            try:
                vault.set_password(self.VAULT_SERVICE, self._vault_key(num[-4:]), json.dumps(row))
            except Exception as e:  # never fall back to a plaintext file
                raise HelperError("denied", f"no OS keychain to keep the card in ({str(e)[:100]}): "
                                            "install the safety helper, or use the shop's saved card") from None
            row = {"exp": m.group(0)}
        cards[num[-4:]] = row
        self._cards_save(cards)
        self.audit.write("card_added", last4=num[-4:], by=self.role)
        return {"last4": num[-4:], "exp": m.group(0)}

    def m_card_remove(self, last4: str):
        cards = self._cards()
        if cards.pop(last4, None) is None:
            raise HelperError("not_found", "no such card")
        self._vault_forget(last4)
        self._cards_save(cards)
        self.audit.write("card_removed", last4=last4, by=self.role)
        return {}

    def _vault_forget(self, last4: str) -> None:
        if self._vault() is not None:
            try:
                self._vault().delete_password(self.VAULT_SERVICE, self._vault_key(last4))
            except Exception:  # already gone
                pass

    def m_card_release(self, payment_id: str, field: str):
        if field not in api.RELEASE_FIELDS:
            raise HelperError("bad_request", "field number|expiry|name (the security code is never stored)")
        if self.st["stopped"]:
            raise HelperError("stopped", "stopped: resume first")
        a = self.st["approvals"].get(payment_id)
        if not (a and a["kind"] == "payment" and a["decision"] == "approved" and a["verified"] and a["tier"] >= 2):
            self.audit.write("card_release_refused", payment_id=payment_id[:32], field=field, reason="no proof")
            raise HelperError("needs_approval", "no Face ID-approved payment with that id: run `buy pay` first")
        if self.clock() - a["decided_at"] > api.CARD_WINDOW_S:
            raise HelperError("expired", "that payment's approval expired: run `buy pay` again")
        if not a["params"].get("site"):  # review edit 2: a card goes only into the website the payment named
            self.audit.write("card_release_refused", payment_id=payment_id[:32], field=field, reason="no site")
            raise HelperError("bad_request", "that payment named no shop website: run `buy pay ... --site <shop's "
                                             "website>` so the card can only be typed there")
        if field in a["released"]:
            raise HelperError("conflict", f"the {field} was already filled for this payment")
        last4 = a["params"]["card"]
        once = self._once().get(last4)
        if once is not None and a["decided_at"] < once["added"]:
            once = None  # SEC C5: approved before this card came from the phone: it was meant for another card
        if once is not None:  # O-0187: the phone's one-time card wins over a saved one with the same last 4
            if once["payment"] not in (None, payment_id):
                raise HelperError("conflict", f"the card ending {last4} from your phone was used for another "
                                              "payment: type it on the phone again")
            once["payment"] = payment_id
            c = once
        else:
            c = self._cards().get(last4)
            if c and self._vault() is not None:  # B2: in-process, the saved card's details are in the OS keyring
                try:
                    c = json.loads(self._vault().get_password(self.VAULT_SERVICE, self._vault_key(last4)) or "null")
                except Exception:
                    c = None
            if field == "cvc":
                raise HelperError("not_found", "the security code is never stored: it comes only with a card "
                                               "typed on your phone")
        if not c:
            raise HelperError("not_found", f"no saved card here ends in {last4}")
        a["released"].append(field)
        self.audit.write("card_release", field=field, card=last4, payment_id=payment_id, once=once is not None)
        value = {"number": c["number"], "expiry": c["exp"], "name": c["name"], "cvc": c.get("cvc", "")}[field]
        if once is not None and set(CARD_FIELDS_ALL) <= set(a["released"]):
            self.once_cards.pop(last4, None)  # every field is out: one use, gone
        return {"value": value, "card": last4, "site": a["params"]["site"]}

    def m_audit_write(self, event: str, fields: dict | None = None):
        if not ACTION_RE.match(event):
            raise HelperError("bad_request", "event must match [a-z0-9_.-]{1,64}")
        clean = {}
        for k, v in list((fields or {}).items())[:30]:
            k = str(k)[:64]
            if k in ("t", "event", "prev", "src"):
                k = "f_" + k
            clean[k] = v if isinstance(v, (int, float, bool)) or v is None else str(v)[:1000]
        self.audit.write(event, **clean, src="relay")
        return {"seq": self.audit.count}

    def m_audit_tail(self, n: int = 20):
        return self.audit.tail(min(max(n, 0), api.AUDIT_TAIL_MAX))

    def m_audit_verify(self):
        bad = verify_chain(self.audit.path)
        return {"ok": bad is None, "bad_line": bad}

    def m_import_keys(self, keys: dict):
        """review M4: removed. During its slot any owner caller (the agent) could register its own key. A migrated
        phone without a trusted key pairs again at the computer (`admin pair`)."""
        raise HelperError("forbidden", "keys come only from the phone (POST /pair); pair again to add Face ID")

    def m_admin_wipe(self, purge: bool = False):
        """Uninstall. purge: delete the card, keys, audit and cert. Without purge the data stays for a reinstall."""
        if purge:
            try:
                for last4 in list(self._cards()):
                    self._vault_forget(last4)
            except (OSError, ValueError) as e:  # L2: wipe the folder anyway
                log.error("purge: cards.json unreadable (%s): keyring cards may remain", e)
            for p in self.data.iterdir():
                shutil.rmtree(p) if p.is_dir() else p.unlink()
            self.st = self._fill({"stopped": False})
            self.audit = Audit(self.data / "audit.log")
            self.audit.write("wiped", by="admin")
        return {}

    def m_admin_import(self, bundle: dict):
        # al-fable-2 #10: dispatch saves even when a method raised; a failed import must leave nothing half-added
        before = copy.deepcopy(self.st)
        try:
            return self._admin_import(bundle)
        except BaseException:
            self.st = before
            raise

    def _admin_import(self, bundle: dict):
        rep = {"devices": 0, "keys": 0, "ledger": 0, "audit_lines": 0, "key_slot_open": False, "tls": False}
        keys = bundle.get("keys") or {}
        for line in bundle.get("audit_lines") or []:
            self.audit.write("imported_audit", line=str(line)[:4000])
            rep["audit_lines"] += 1
        for d in bundle.get("devices") or []:
            try:
                dev = str(d["device_id"])
                rec = {"device_id": dev, "name": str(d.get("device_name", ""))[:100],
                       "added": float(d.get("paired_at", 0)), "secret_hash": str(d["secret_hash"]), "key": None,
                       "migrated": True}  # review S1: the old relay (the owner's user) saw this bearer
            except (KeyError, TypeError, ValueError):
                raise HelperError("bad_request", "devices: want device_id, secret_hash") from None
            k = keys.get(dev)
            if isinstance(k, dict) and _valid_key(k.get("key_id"), k.get("pub")):
                rec["key"] = {"key_id": k["key_id"], "pub": k["pub"], "added": k.get("added", 0), "migrated": True}
                rep["keys"] += 1
            self.st["devices"][dev] = rec
            rep["devices"] += 1
        pol = bundle.get("policy")
        if isinstance(pol, dict) and isinstance(pol.get("actions"), dict):  # the stricter of both, per action
            cur = self.st["policy"]
            imp = {"unknown_tier": int(pol.get("unknown_tier", UNKNOWN_TIER)),
                   "actions": {k: int(v) for k, v in pol["actions"].items()
                               if ACTION_RE.match(str(k)) and v in TIER_NAMES}}
            names = set(cur["actions"]) | set(imp["actions"])
            self.st["policy"] = {"unknown_tier": max(cur["unknown_tier"], imp["unknown_tier"]),
                                 "actions": {k: max(tier_of(cur, k), tier_of(imp, k)) for k in names}}
        if bundle.get("stopped"):
            self.st["stopped"] = True
        if isinstance(bundle.get("caps"), dict):
            caps = bundle["caps"]
            self.st["caps"] = {k: None if caps.get(k) in (None, "") else str(_money(caps[k], k))
                               for k in ("per_order", "per_day")}
        for row in bundle.get("ledger") or []:
            if isinstance(row, dict) and row.get("payment_id") and not any(  # a re-run doesn't count it twice
                    r.get("payment_id") == row["payment_id"] for r in self.st["ledger"]):
                self.st["ledger"].append(row)
                rep["ledger"] += 1
        if "desktop_enabled" in bundle:
            self.st["desktop_enabled"] = bool(bundle["desktop_enabled"])
        tls = bundle.get("tls")
        if isinstance(tls, dict) and tls.get("key_pem") and tls.get("cert_pem"):
            cert_fp(tls["cert_pem"])  # a bad PEM raises ValueError -> internal: nothing half-written below
            store.write_bytes(self.data / "tls" / "key.pem", tls["key_pem"].encode("ascii"))
            store.write_bytes(self.data / "tls" / "cert.pem", tls["cert_pem"].encode("ascii"))
            rep["tls"] = True
            self.st["tls_imported"] = True  # review edit 8: the agent's user may have read this key before P6
        if rep["devices"]:
            self.st["ever_paired"] = True
        self.audit.write("imported", **{k: v for k, v in rep.items()})
        return rep

    # ---- phone-facing (role web) ----
    def m_phone_pair(self, code: str, device_name: str = "phone", key_id: str = "", pub: str = ""):
        p = self.st["pending_code"]
        if not p or not code:
            raise HelperError("forbidden", "Scan again")
        if self.clock() > p["expires"]:
            self.st["pending_code"] = None
            raise HelperError("forbidden", "Scan again")
        if not hmac.compare_digest(_h(code), p["code_hash"]):
            raise HelperError("forbidden", "Scan again")  # a wrong guess doesn't burn the code (rate-limited)
        if pub and not _valid_key(key_id, pub):
            raise HelperError("bad_request", "want key_id + base64 X9.63 P-256 public key")
        self.st["pending_code"] = None
        confirmed = not p.get("needs_confirm")
        if confirmed:
            for old in list(self.st["devices"]):  # one phone per PC
                self._do_revoke(old, "replaced by a new pairing")
        dev, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
        self.st["devices"][dev] = {"device_id": dev, "name": str(device_name)[:64], "added": self.clock(),
                                   "secret_hash": _h(secret), "confirmed": confirmed,
                                   "admin_paired": bool(p.get("needs_confirm")),  # SEC C1: `admin pair` code
                                   "key": {"key_id": key_id, "pub": pub, "added": int(self.clock())} if pub else None}
        self.audit.write("device_paired", device=dev, has_key=bool(pub),
                         fingerprint=hashlib.sha256(base64.b64decode(pub)).hexdigest()[:16] if pub else "")
        self.st["ever_paired"] = True
        self._event("device_paired", device_id=dev, has_key=bool(pub))
        return {"device_id": dev, "secret": secret, "pc_name": self.cfg.get("pc_name", ""),
                "identity": f"phone-{dev}"}

    def m_phone_token(self, secret: str):
        dev = self._phone(secret)
        url = self.cfg.get("lk_phone_url", "")
        ttl = api.LAN_PHONE_TOKEN_TTL_S if url.startswith("ws://") else api.PHONE_TOKEN_TTL_S
        key, sec = self.livekit_keys()
        return {"serverUrl": url, "participantToken": jwt.join_token(key, sec, f"phone-{dev}", api.ROOM, ttl),
                "phone_card": not self._phone_card_refusal(dev)}

    def _granting_phone(self, secret: str) -> str:
        """A bearer that may grant (resume, add a key): not one the pre-P6 relay could have seen (review S1)."""
        dev = self._phone(secret)
        if self.st["devices"][dev].get("migrated"):
            raise HelperError("forbidden", f"pair this phone again (`{api.APP_SLUG} admin pair`) to use this")
        return dev

    def m_phone_key(self, secret: str, key_id: str, pub: str):
        d = self.st["devices"][self._granting_phone(secret)]
        if not _valid_key(key_id, pub):
            raise HelperError("bad_request", "want key_id + base64 X9.63 P-256 public key")
        have = d.get("key")
        if have and have["pub"] != pub:
            self.audit.write("key_refused", device=d["device_id"], key_id=key_id)
            raise HelperError("conflict", "this phone already has a key: pair again to replace it")
        if not have:
            d["key"] = {"key_id": key_id, "pub": pub, "added": int(self.clock())}
            self.audit.write("key_added", device=d["device_id"], key_id=key_id,
                             fingerprint=hashlib.sha256(base64.b64decode(pub)).hexdigest()[:16])
            self._event("key_added", device_id=d["device_id"])
        return {"ok": True}

    def m_phone_stop(self, secret: str):
        self._phone(secret)
        return self.m_stop("phone")

    def m_phone_forget(self, secret: str):
        """The phone removes itself (Settings > Computers). No device_id: only the caller's own device can go.
        review S1: a secret the old relay saw can't remove the phone (and its Stop button). 403, not 401: the app
        reads 401 as "already gone" and wouldn't tell the user the computer still lists it."""
        dev = self._phone(secret)
        if self.st["devices"][dev].get("migrated"):
            raise HelperError("denied", f"pair this phone again (`{api.APP_SLUG} admin pair`) to remove it from here")
        self._do_revoke(dev, "removed on the phone")
        self.once_cards.clear()  # one phone per computer: its typed cards go with it
        self.card_nonces.clear()
        self.values.clear()
        return {"removed": True}

    def m_phone_resume(self, secret: str):
        self._granting_phone(secret)
        return self._resume("phone-bearer")

    # ---- O-0187: a card typed on the phone, one use, helper memory only ----
    def _once(self) -> dict:
        now = self.clock()
        for k in [k for k, c in self.once_cards.items() if now > c["until"]]:
            del self.once_cards[k]
        return self.once_cards

    def _phone_card_refusal(self, dev: str | None = None) -> str:
        """Why the phone may not send a card here now, or "" when it may (review edits 4, 7, 8; SEC C1)."""
        if not self.st["phone_card"]:
            return "card entry from the phone is off on this computer (`handby admin phone-card on`)"
        if dev is not None and not self.st["devices"].get(dev, {}).get("admin_paired"):
            return "card entry from the phone needs a pairing made at the computer with `handby admin pair`"
        return self._card_place_refusal()

    def _card_place_refusal(self) -> str:
        """The computer-side conditions (SEC C1: also what the admin pair QR's card=1 vouches for)."""
        if self.cfg.get("mode") not in ("service", "daemon"):
            return "card entry from the phone needs the safety helper installed"
        if self.cfg.get("platform", sys.platform) not in ("darwin", "win32"):
            return "card entry from the phone works with a Mac or Windows PC only for now"
        if self.cfg.get("pair_mode", "lan") != "lan" or not self.cfg.get("cert_fp") or self.st["tls_imported"]:
            return "card entry from the phone needs a same-Wi-Fi pairing made after the safety helper was installed"
        if self.st["stopped"]:
            return "stopped: resume first"
        return ""

    def m_phone_card_set(self, enabled: bool):
        self.st["phone_card"] = bool(enabled)
        if not enabled:
            self.once_cards.clear()
            self.card_nonces.clear()
            self.values.clear()
        self.audit.write("phone_card_set", enabled=bool(enabled), by=self.role)
        return {"enabled": bool(enabled)}

    def m_phone_card_nonce(self, secret: str):
        dev = self._granting_phone(secret)
        why = self._phone_card_refusal(dev)
        if why:
            raise HelperError("not_found", why)
        now = self.clock()
        self.card_nonces = {n: v for n, v in self.card_nonces.items() if now < v[1]}
        if sum(1 for v in self.card_nonces.values() if v[0] == dev) >= 5:
            raise HelperError("conflict", "too many card screens open: wait two minutes")
        nonce = secrets.token_urlsafe(24)
        self.card_nonces[nonce] = (dev, now + CARD_NONCE_S)
        return {"nonce": nonce, "expires_at": int(now + CARD_NONCE_S)}

    def m_phone_card(self, secret: str, nonce: str, number: str, exp: str, name: str, cvc: str):
        """Never repeats the number in an error, the audit or an event (last 4 only)."""
        dev = self._granting_phone(secret)
        why = self._phone_card_refusal(dev)
        if why:
            raise HelperError("not_found", why)
        n = self.card_nonces.pop(nonce, None)
        if not n or n[0] != dev or self.clock() > n[1]:
            self.audit.write("phone_card_refused", device=dev, reason="nonce")
            raise HelperError("bad_request", "that card screen expired: open it again")
        num = re.sub(r"[ -]", "", number)
        if not (num.isdigit() and 13 <= len(num) <= 19 and luhn(num)):
            raise HelperError("bad_request", "that card number doesn't look right")
        m = re.fullmatch(r"(0[1-9]|1[0-2])/([0-9]{2})", exp.strip())
        today = date.fromtimestamp(self.clock())
        if not m or (2000 + int(m.group(2)), int(m.group(1))) < (today.year, today.month):
            raise HelperError("bad_request", "want the expiry as MM/YY, not in the past")
        name = name.strip()[:80]
        if not name:
            raise HelperError("bad_request", "want the name on the card")
        if not re.fullmatch(r"[0-9]{3,4}", cvc.strip()):
            raise HelperError("bad_request", "want the 3 or 4 digit security code")
        last4 = num[-4:]
        until = self.clock() + CARD_ONCE_S
        old = self._once().get(last4)
        keep = old is not None and old["payment"] is not None  # SEC C3: a re-send doesn't free it from its payment
        self.once_cards[last4] = {"number": num, "exp": m.group(0), "name": name, "cvc": cvc.strip(),
                                  "until": until, "payment": old["payment"] if keep else None,
                                  "added": old["added"] if keep else self.clock(), "device": dev}
        self.audit.write("card_added", last4=last4, by="phone", device=dev, once=True)
        self._event("card_added", last4=last4, once=True)
        return {"last4": last4, "exp": m.group(0), "until": int(until)}

    # ---- PLAN-pay2: a value typed on the phone (cvv, password, code, address, email): RAM, one release ----
    def _profile(self) -> dict:
        return store.read_sealed_json(self.data / "profile.json", {}, self.seal_key)

    def _profile_save(self, fields: dict) -> None:
        # F2: an email sets email only; an address replaces every old address field (no stale line2) and keeps email
        old = self._profile()
        new = {**old, **fields} if set(fields) == {"email"} else {**{k: v for k, v in old.items() if k == "email"}, **fields}
        store.write_sealed_json(self.data / "profile.json", new, self.seal_key)

    def _open_values(self) -> dict:
        now = self.clock()
        for k in [k for k, v in self.values.items() if now > v["until"]]:
            del self.values[k]
        return self.values

    def _value_gate(self) -> str:
        """The one phone paired here, or raise not_found with the phone-card reason (same gate as a phone card)."""
        dev = next(iter(self.st["devices"]), None)
        why = "no phone is paired" if dev is None else self._phone_card_refusal(dev)
        if why:
            raise HelperError("not_found", why)
        return dev

    def m_value_ask(self, kind: str, site: str, payment_id: str = ""):
        if kind not in api.VALUE_KINDS:
            raise HelperError("bad_request", f"kind {'|'.join(api.VALUE_KINDS)}")
        site = site.strip().lower().removeprefix("www.")
        if not SITE_RE.match(site):
            raise HelperError("bad_request", "site: the website, like amazon.ca")
        dev = self._value_gate()
        params = {"kind": kind, "site": site}
        if kind == "cvv":  # the security code goes only to the site of a payment the phone just approved
            a = self.st["approvals"].get(payment_id)
            if not (a and a["kind"] == "payment" and a["decision"] == "approved" and a["verified"] and a["tier"] >= 2):
                raise HelperError("needs_approval", "the security code needs a Face ID-approved payment: "
                                                    "run `buy pay` first")
            if self.clock() - a["decided_at"] > api.CARD_WINDOW_S:
                raise HelperError("expired", "that payment's approval expired: run `buy pay` again")
            if a["params"].get("site") != site:
                raise HelperError("bad_request", "that payment was for another website")
            params["payment_id"] = payment_id
        if sum(1 for v in self._open_values().values() if v["dev"] == dev) >= api.VALUE_OPEN_MAX:
            raise HelperError("conflict", "too many requests open: wait two minutes")
        what = {"cvv": "your card's security code", "password": "your password", "code": "a one-time code",
                "address": "your address", "email": "your email"}[kind]
        r = self._create("credential_fill", params, f"Send {what} to {site}?", None)
        if r.get("decision") == "pending":
            self.values[r["id"]] = {"dev": dev, "kind": kind, "site": site, "value": None,
                                    "until": r["expires_at"]}  # unanswered: gone when the ask expires (F4)
        return r

    @staticmethod
    def _clean_value(kind: str, value):
        """The value for this kind, or HelperError(bad_request) that never repeats it."""
        bad = HelperError("bad_request", f"that {kind} doesn't look right")
        ok_chars = lambda t: isinstance(t, str) and t.isprintable()  # noqa: E731
        if kind == "cvv":
            if not (isinstance(value, str) and re.fullmatch(r"[0-9]{3,4}", value.strip())):
                raise bad
            return value.strip()
        if kind == "password":
            if not (ok_chars(value) and 1 <= len(value) <= 256):
                raise bad
            return value
        if kind == "code":
            if not (ok_chars(value) and re.fullmatch(r"[A-Za-z0-9 -]{4,12}", value.strip())):
                raise bad
            return value.strip()
        if kind == "email":
            e = value.get("email") if isinstance(value, dict) else value
            if not (ok_chars(e) and re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,255}", e.strip()) and len(e.strip()) <= 254):
                raise bad
            return {"email": e.strip()}
        keys = ("name", "line1", "line2", "city", "region", "postal", "country", "phone")  # address
        if not (isinstance(value, dict) and set(value) <= set(keys)
                and all(ok_chars(v) and len(v) <= 120 for v in value.values())):
            raise bad
        out = {k: v.strip() for k, v in value.items() if v.strip()}
        if not out.get("line1"):
            raise bad
        return out

    def m_phone_value(self, secret: str, id: str, key_id: str, sig: str, value, save: bool = False):  # noqa: A002
        """The phone's signed yes plus the value, in one post. A bad signature or a repeat stores nothing."""
        dev = self._granting_phone(secret)
        self._value_gate_for(dev)
        v, a = self._open_values().get(id), self.st["approvals"].get(id)
        if not (v and a and a["action"] == "credential_fill" and v["dev"] == dev):
            raise HelperError("not_found", "that request is gone: ask again")
        if v["value"] is not None or a["decision"] != "pending":
            self.audit.write("value_refused", id=id, device=dev, reason="repeat")
            raise HelperError("conflict", "that request was already answered")
        if self.clock() > a["expires_at"]:
            raise HelperError("bad_request", "that request expired: ask again")
        clean = self._clean_value(v["kind"], value)
        if save and v["kind"] not in ("address", "email"):
            raise HelperError("bad_request", "only an address or email can be saved")
        r = self.m_approval_respond(id, "approve", device_id=dev, via="phone", sig=sig, key_id=key_id)
        if r["decision"] != "approved":
            raise HelperError("denied", "not approved")
        if save:
            self._profile_save(clean)  # F3: a failed save raises before the value is kept
        v["value"], v["until"] = clean, self.clock() + api.VALUE_ONCE_S
        self._event("approval_decided", id=id, decision="approved", by=r.get("by", ""))  # no value: wakes the relay's ask
        self.audit.write("value_stored", id=id, kind=v["kind"], site=v["site"], device=dev, saved=bool(save))
        return {"ok": True}

    def m_value_release(self, id: str):  # noqa: A002
        if self.st["stopped"]:
            raise HelperError("stopped", "stopped: resume first")
        v, a = self._open_values().get(id), self.st["approvals"].get(id)
        if not (v and a and v["value"] is not None and a["action"] == "credential_fill" and a["decision"] == "approved"
                and a["verified"] and a["tier"] >= 2 and not a["used"]):  # F1: revoked/stopped yes is void
            self.audit.write("value_release_refused", id=str(id)[:32])
            raise HelperError("needs_approval", "nothing was approved and typed on the phone for that id")
        signed = json.loads(a["payload"])["params"]  # the site and kind the phone showed and Face ID signed
        if signed.get("site") != v["site"] or signed.get("kind") != v["kind"]:
            self.audit.write("value_release_refused", id=str(id)[:32], reason="payload")
            raise HelperError("needs_approval", "the approved request doesn't match")
        del self.values[id]  # one release
        a["used"] = True
        self.audit.write("value_release", id=id, kind=v["kind"], site=v["site"])
        return {"kind": v["kind"], "site": v["site"], "value": v["value"]}

    def m_phone_profile_get(self, secret: str):
        self._value_gate_for(self._granting_phone(secret))
        return {"profile": self._profile()}

    def _value_gate_for(self, dev: str) -> None:
        why = self._phone_card_refusal(dev)
        if why:
            raise HelperError("not_found", why)
