"""P4a approval core (O-0083): every powerful action the agent wants goes through here first.

Tiers (by what the action does, al-researcher-1-part2 §C):
  0 auto   - allowed, logged
  1 voice  - the relay asks out loud; the user says the exact phrase "yes <word>" (a fresh word each time)
  2 phone  - a card on the phone; Face ID; the Secure Enclave key signs the exact request; verified here
  3 pc     - never by phone or voice: refused; the user does it by hand at the computer

The policy is <home>/approvals.json (edit on the PC: by hand or the control panel). No phone or voice path
writes it. Every change is logged and announced on the phone, so a silent change is visible.
Audit: <home>/audit.log, JSON lines, each carrying the SHA-256 of the line before (tampering breaks the chain).

ponytail: the relay runs as the agent's own user, so a hostile agent could edit approvals.json or the key file
directly. Detection (audit + spoken notice) is what P4a gives; prevention needs the verifier and policy in a
helper running as another user (P6, part 1 §6). The Verifier interface is the seam for that move.

P6 helper mode (`Approvals(..., helper=...)`, relay/helper_api.py): tiers, Stop, keys, signature checks, pending
records and the audit log live in the safety helper (another OS user). This class then only speaks the voice word,
sends the card, waits, and forwards answers; the helper decides. Tier-1 answers (voice word, Yes tap) are
relay-trusted and are never proof for a helper gate (docs/approvals.md). Without a helper: the P4a code below.

CLI for the agent (blocks until decided):
  python -m relay.approvals ask send_email --summary "Send the invoice to Sam" --param to=sam@x.com
  exit 0 = approved, 1 = denied or timed out, 2 = relay not reachable.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Protocol

log = logging.getLogger("relay.approvals")

TIER_NAMES = {0: "auto", 1: "voice", 2: "phone", 3: "pc"}
UNKNOWN_TIER = 2  # an action nobody listed needs a signed yes
TIMEOUT_S = {1: 60, 2: 120}
MAX_TIMEOUT_S = 600
TOPIC = "approval"  # LiveKit data topic, both directions
# Owner-editable defaults (owner principle 7).
DEFAULT_ACTIONS = {
    "read_files": 0, "web_search": 0, "web_fetch": 0, "read_mail_agent_profile": 0, "open_app": 0,
    # Owner (O-0139): Face ID only for payments and big stuff; emails and messages don't ask unless you raise them.
    "draft_email": 0, "send_email": 0, "send_message": 0,
    "create_account": 1, "start_trial": 1, "cancel_subscription": 1,  # t7y/O-0149: a Yes-tap, site + email shown
    "confirm_item": 1, "phone_call": 1, "install_user_app": 1, "edit_outside_git": 1, "fill_form_no_submit": 1, "sign_in_existing_session": 1,
    "admin_install": 2, "admin_script": 2, "credential_fill": 2, "payment_under_cap": 2,
    "payment": 2, "bulk_delete": 2, "money_transfer": 2, "desktop_control_on": 2, "pair_new_device": 2,
    "desktop_consent": 2, "resume_agent": 2, "lower_approval_tiers": 2, "remove_phone": 2,
    "delete_outside_workspace": 2, "change_account_settings": 2, "otp_autofill": 2,
    "raise_caps": 3, "change_tiers": 3, "enable_admin_helper": 3, "enable_desktop_control": 3,
    "reset_primary_email": 3, "export_vault": 3, "crypto_or_wire_transfer": 3, "disable_audit_log": 3,
}
# Never lower than this, whatever the file says.
FLOOR = {k: 3 for k, v in DEFAULT_ACTIONS.items() if v == 3}
# O-0139: Face ID on every payment (no under-limit skip), password fills, deleting lots, sending money, and once
# when computer control is turned on. Everyday browser and app use stays tier 0.
FLOOR.update({k: 2 for k in ("payment", "payment_under_cap", "credential_fill", "bulk_delete", "money_transfer",
                             "desktop_control_on", "pair_new_device",  # O-0138 M1: no silent phone swap
                             "desktop_consent",  # O-0221: one click on a macOS security prompt
                             "resume_agent", "lower_approval_tiers",  # M2: the agent can't undo its own gates
                             "remove_phone",  # re-test F1: no revoke-then-pair
                             "admin_script")})  # PLAN-REVIEW edit 15 (admin_script)
FLOOR.update({k: 1 for k in ("create_account", "start_trial", "cancel_subscription")})  # never silent
# M2: files that change what is allowed; an edit the relay didn't make is announced on the phone.
WATCHED = {"devices.json": "the paired phone", "approval_keys.json": "the phone's approval key",
           "desktop.json": "computer control", "buy.json": "the spending caps", "cards.json": "the saved cards",
           "stopped": "Stop", "buys.json": "the purchase log"}
HALT_OK = {"resume_agent", "remove_phone"}  # asked while stopped: the way out, and a lost phone
ACTION_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
# Short, distinct, easy for STT. ponytail: 48 words = ~5.6 bits; the word stops echo and stale replays, not guessing.
WORDS = ("apple banana candle dolphin eagle forest guitar harbor island jacket kettle lemon marble needle "
         "orange pepper rabbit saddle tiger umbrella violin walnut yellow zebra anchor bottle copper desert "
         "engine falcon garden hammer igloo jungle kitten ladder magnet napkin oyster pillow quiver rocket "
         "silver tunnel velvet window yogurt zipper").split()


# ---------- policy ----------

def default_policy() -> dict:
    return {"v": 1, "unknown_tier": UNKNOWN_TIER, "actions": dict(DEFAULT_ACTIONS)}


def load_policy(path: Path) -> dict:
    """The file, or the defaults if it's missing. A broken file fails closed (every action tier 3)."""
    if not path.exists():
        return default_policy()
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        acts = {k: int(v) for k, v in d["actions"].items() if ACTION_RE.match(k) and int(v) in TIER_NAMES}
        unk = int(d.get("unknown_tier", UNKNOWN_TIER))
        return {"v": 1, "unknown_tier": unk if unk in TIER_NAMES else UNKNOWN_TIER, "actions": acts}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.error("approvals.json unreadable (%s): every action needs the PC", e)
        return {"v": 1, "unknown_tier": 3, "actions": {}, "broken": str(e)}


def tier_of(policy: dict, action: str) -> int:
    t = policy["actions"].get(action, policy["unknown_tier"])
    return max(t, FLOOR.get(action, 0))


def save_policy(path: Path, actions: dict) -> dict:
    """Validate and write. Raises ValueError on a bad name or tier."""
    clean = {}
    for k, v in actions.items():
        if not (isinstance(k, str) and ACTION_RE.match(k)) or not isinstance(v, int) or v not in TIER_NAMES:
            raise ValueError(f"bad entry {k!r}: {v!r}")
        clean[k] = max(v, FLOOR.get(k, 0))
    pol = {**load_policy(path), "actions": clean}
    pol.pop("broken", None)
    from relay.tls import write_private
    write_private(path, (json.dumps(pol, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return pol


def _file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


# ---------- audit log ----------

GENESIS = "0" * 64


class Audit:
    """Append-only JSON lines; "prev" = SHA-256 of the previous line's bytes."""

    def __init__(self, path: Path):
        self.path = path
        self._prev = GENESIS
        if path.exists():
            lines = path.read_bytes().splitlines()
            if lines:
                self._prev = hashlib.sha256(lines[-1]).hexdigest()

    def write(self, event: str, **fields) -> dict:
        rec = {"t": round(time.time(), 3), "event": event, **fields, "prev": self._prev}
        line = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab") as f:
            f.write(line + b"\n")
        self._prev = hashlib.sha256(line).hexdigest()
        return rec

    def tail(self, n: int = 20) -> list[dict]:
        """ponytail: reads the last 64 KB, plenty for 20 lines."""
        try:
            with open(self.path, "rb") as f:
                f.seek(max(0, f.seek(0, 2) - 65536))
                lines = f.read().splitlines()[-n:]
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
        lines = path.read_bytes().splitlines()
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


class HelperAudit:
    """P6: the audit log is in the helper; same write/tail calls as Audit (stored there with src "relay")."""

    def __init__(self, helper):
        self.helper = helper
        self.path = None

    def write(self, event: str, **fields) -> dict:
        try:
            self.helper.call("audit_write", {"event": event, "fields": json.loads(json.dumps(fields, default=str))})
        except Exception as e:  # never break the action over a log line; the helper logs its own decisions
            log.warning("audit_write failed: %s", e)
        return {"event": event, **fields}

    def tail(self, n: int = 20) -> list[dict]:
        try:
            return list(self.helper.call("audit_tail", {"n": int(n)}))
        except Exception:
            return []

    def ok(self) -> bool:
        try:
            return bool(self.helper.call("audit_verify", {}).get("ok"))
        except Exception:
            return False


def helper_reason(e: Exception) -> str:
    """A helper refusal in plain words (no secrets in helper messages)."""
    code = getattr(e, "code", "internal")
    return {"needs_approval": "needs Face ID on the phone", "stopped": "stopped: resume first",
            "forbidden": "only at the computer, as its administrator",
            "version": "update the safety helper (run the installer)"}.get(code, getattr(e, "msg", "") or code)


# ---------- signatures ----------

class Verifier(Protocol):
    """Checks a phone signature. P4a: in the relay. P6: the same call, made by the helper (another user)."""

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool: ...


class P256Verifier:
    """Secure Enclave keys: P-256; public key = X9.63 uncompressed point (65 bytes, SecKeyCopyExternalRepresentation);
    signature = DER ECDSA over SHA-256(message) (SecKeyAlgorithm .ecdsaSignatureMessageX962SHA256)."""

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


def signed_message(payload: str, decision: str) -> bytes:
    """Exactly what the phone signs: the payload string it was sent, a newline, the decision word."""
    return f"{payload}\n{decision}".encode("utf-8")


# ---------- re-test 3 G1 stopgap: the watch baseline and the Stop flag live in the OS store ----------

class StateStore:
    """macOS Keychain / Windows Credential Manager (keyring), one entry per Handby home, so the agent can't simply edit
    or delete a file in ~/.handby to undo Stop or hide changed keys across a restart. ponytail / limit: the agent runs
    as the same OS user and can still reach this store (on Windows with no prompt); only the P6 helper (another
    user) closes that. No usable OS store (a Linux box without a keyring): falls back to a file, said in the log."""
    backend = None  # tests put a fake here; else `keyring`

    def __init__(self, home: Path):
        self.home = Path(home)
        self.user = hashlib.sha256(str(self.home.resolve()).encode()).hexdigest()[:16]
        from relay.naming import APP_SLUG
        self.service = f"{APP_SLUG}-state"

    def _kr(self):
        if StateStore.backend is not None:
            return StateStore.backend
        import keyring
        return keyring

    def _fallback(self) -> Path:
        return self.home / "state.json"

    def get(self, key: str) -> str | None:
        try:
            return self._kr().get_password(self.service, f"{self.user}:{key}")
        except Exception as e:
            log.warning("OS store unavailable (%s): using %s", e.__class__.__name__, self._fallback())
            try:
                return json.loads(self._fallback().read_text(encoding="utf-8")).get(key)
            except (OSError, ValueError, AttributeError):
                return None

    def set(self, key: str, value: str) -> None:
        try:
            self._kr().set_password(self.service, f"{self.user}:{key}", value)
        except Exception:
            from relay.tls import write_private
            try:
                d = json.loads(self._fallback().read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d = {}
            d[key] = value
            write_private(self._fallback(), json.dumps(d).encode("utf-8"))

    def delete(self, key: str) -> None:
        try:
            self._kr().delete_password(self.service, f"{self.user}:{key}")
        except Exception:
            pass
        try:
            d = json.loads(self._fallback().read_text(encoding="utf-8"))
            if key in d:
                del d[key]
                from relay.tls import write_private
                write_private(self._fallback(), json.dumps(d).encode("utf-8"))
        except (OSError, ValueError):
            pass

    def clear(self) -> None:
        for key in ("baseline", "stopped", "keys", "policy", "desktop_enabled"):
            self.delete(key)


# ---------- the engine ----------

@dataclass
class Pending:
    id: str
    action: str
    params: dict
    summary: str
    tier: int
    expires_at: int
    word: str = ""          # tier 1: the confirm word (spoken only; never returned to the agent)
    payload: str = ""       # tier 2: the canonical string the phone signs
    future: asyncio.Future = field(default=None, repr=False)


def _norm(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]", " ", text.lower())  # [voice], [image: ...] tags
    return " ".join(re.sub(r"[^a-z ]", " ", text).split())


def _clean_params(params: dict, action: str = "") -> dict:
    """str -> str only, capped, so the card and the log show exactly what was asked (an admin_script's script: 4096,
    so one over its 4000 cap is refused by the helper's check, never cut to fit)."""
    long = action == "admin_script"
    return {str(k)[:64]: str(v)[:4096 if long and k == "script" else 500] for k, v in list(params.items())[:20]}


class Approvals:
    def __init__(self, home: Path, speak: Callable[[str], Awaitable[object]],
                 send: Callable[[dict], Awaitable[bool]], verifier: Verifier | None = None,
                 pc_name: str = "", helper=None):
        self.home = Path(home)
        self.policy_path = self.home / "approvals.json"
        self.keys_path = self.home / "approval_keys.json"
        self.speak, self.send = speak, send
        self.pc_name = pc_name
        self.pending: dict[str, Pending] = {}
        self.halted = False   # kill switch: everything denied until resume (helper mode: a cache of its flag)
        self.speaking = False  # Wiring.play sets this: the echo guard
        from relay.naming import APP_NAME
        self.app_name = APP_NAME
        self.helper = helper
        if helper is not None:  # P6: no StateStore, key file, baseline or verifier in the relay
            self.audit = HelperAudit(helper)
            self.state_store = None
            self.state_missing = self.keys_untrusted = False
            try:
                self.halted = bool(helper.call("status", {}).get("stopped"))
            except Exception as e:  # can't ask: fail closed
                log.warning("safety helper status: %s", e)
                self.halted = True
            return
        self.audit = Audit(self.home / "audit.log")
        self.verifier = verifier or P256Verifier()
        self._trusted: dict | None = None  # re-test F2: the phone keys, in memory
        self.state_store = StateStore(self.home)
        try:  # O-0138 final B4: phones paired before this start (no key-on-trust for them if keys are untrusted)
            self._devices_at_start = {d.get("device_id") for d in
                                      json.loads((self.home / "devices.json").read_text(encoding="utf-8"))["devices"]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._devices_at_start = set()
        self.state_missing = False  # re-test 3 G1: phone paired but no saved state: fail closed
        self.keys_untrusted = False  # re-test 3 G2: the file was changed outside the relay: fail closed
        self._policy_hash = _file_hash(self.policy_path)
        self.trusted_keys()  # re-test F2: decided at start, before anything refreshes the saved baseline

    # --- policy ---
    def _saved_policy(self) -> dict:
        """O-0138 final B3: the tiers as last saved through the relay (panel), kept in the OS store."""
        try:
            d = json.loads(self.state_store.get("policy") or "null")
        except ValueError:
            d = None
        if not isinstance(d, dict) or not isinstance(d.get("actions"), dict):
            d = load_policy(self.policy_path)  # first run / before this fix: the file as it is now
            d.pop("broken", None)
            self.state_store.set("policy", json.dumps(d, sort_keys=True))
        return d

    def effective_policy(self) -> dict:
        """The stricter of the saved tiers and the file: an outside edit can raise a tier, never lower one."""
        saved, file = self._saved_policy(), load_policy(self.policy_path)
        names = set(saved.get("actions", {})) | set(file["actions"])
        out = {"v": 1, "unknown_tier": max(int(saved.get("unknown_tier", UNKNOWN_TIER)), file["unknown_tier"]),
               "actions": {a: max(tier_of({"unknown_tier": saved.get("unknown_tier", UNKNOWN_TIER),
                                            "actions": saved.get("actions", {})}, a), tier_of(file, a))
                           for a in names}}
        if file.get("broken"):
            out["broken"] = file["broken"]
        return out

    async def policy(self) -> dict:
        """The effective tiers; if the file changed since last seen, log it and tell the phone."""
        if self.helper is not None:
            return await asyncio.to_thread(self.helper.call, "policy_get", {})
        h = _file_hash(self.policy_path)
        if h != self._policy_hash:
            self._policy_hash = h
            pol = self.effective_policy()
            self.audit.write("policy_changed", by="file", actions=load_policy(self.policy_path)["actions"], sha256=h)
            await self.speak("Heads up: the approval rules on the computer were changed. Rules can only get "
                             "stricter this way; ask less often in the setup page.")
            return pol
        return self.effective_policy()

    async def save(self, actions: dict, by: str = "pc-panel") -> dict:
        if self.helper is not None:  # raising: at once; lowering: Face ID over exactly these tiers (diff_sha256)
            from relay.helper_api import actions_sha256
            for k, v in actions.items():
                if not (isinstance(k, str) and ACTION_RE.match(k)) or not isinstance(v, int) or v not in TIER_NAMES:
                    raise ValueError(f"bad entry {k!r}: {v!r}")
            pol = await self.gated("policy_set", {"actions": dict(actions)}, "lower_approval_tiers",
                                   {"diff_sha256": actions_sha256(actions)}, "Ask less often before some actions?")
            await self.speak("Heads up: the approval rules on the computer were changed.")
            return pol
        pol = save_policy(self.policy_path, actions)
        self.state_store.set("policy", json.dumps({k: v for k, v in pol.items() if k != "broken"}, sort_keys=True))
        self._policy_hash = _file_hash(self.policy_path)
        self.audit.write("policy_changed", by=by, actions=pol["actions"], sha256=self._policy_hash)
        await self.speak("Heads up: the approval rules on the computer were changed.")
        return pol

    # --- O-0138 M2 + re-test F2/F3: state files changed outside the relay, also while it was down ---
    BASELINE = "state_hashes.json"  # what the files were when the relay last wrote or checked them

    def _saved_baseline(self) -> dict | None:
        """Re-test 3 G1: from the OS store, not a file in ~/.handby the agent can rewrite or delete."""
        try:
            d = json.loads(self.state_store.get("baseline") or "null")
            return d if isinstance(d, dict) else None
        except ValueError:
            return None

    def _save_baseline(self) -> None:
        self.state_store.set("baseline", json.dumps(self._state, sort_keys=True))

    def _on_own_write(self, path) -> None:
        name = Path(path).name
        if Path(path).parent.resolve() == self.home.resolve() and name in WATCHED and hasattr(self, "_state"):
            self._state[name] = _file_hash(Path(path))
            self._save_baseline()

    def watch_state(self) -> None:
        """Start from the baseline saved by the last run, so edits made while the relay was down are announced."""
        if self.helper is not None:  # P6: the moved files aren't in ~/.handby; the helper announces via events
            return
        from relay.tls import ON_WRITE
        saved = self._saved_baseline()
        self._state = saved if saved is not None else {name: _file_hash(self.home / name) for name in WATCHED}
        if saved is None:
            self._save_baseline()
        if self._on_own_write not in ON_WRITE:
            ON_WRITE.append(self._on_own_write)

    async def check_state(self) -> list[str]:
        """Announce (once) and log any watched file whose content changed and isn't the relay's own last write."""
        if self.helper is not None:
            return []
        from relay.tls import OWN_WRITES
        if not hasattr(self, "_state"):
            self.watch_state()
        changed = []
        for name, what in WATCHED.items():
            p = self.home / name
            h = _file_hash(p)
            if h == self._state.get(name):
                continue
            self._state[name] = h
            if h and OWN_WRITES.get(str(p.resolve())) == h:
                continue
            changed.append(what)
            self.audit.write("state_changed", file=name, what=what, sha256=h)
        self._save_baseline()
        if self.keys_untrusted and not getattr(self, "_told_keys", False):  # O-0138 final B4: said at once
            self._told_keys = True
            changed.append("the phone's approval keys (pair the phone again)")
        if self.state_missing and not getattr(self, "_told_missing", False):
            self._told_missing = True
            changed.append("the saved state")
            self.audit.write("state_changed", file="(OS store)", what="the saved state")
        if changed:
            await self.speak(f"Heads up: {', '.join(changed)} on the computer changed outside {self.app_name}. "
                             "If you didn't do this, press Stop.")
        return changed

    def has_phone_key(self, device_ids) -> bool:
        """True = the gates must ask Face ID. Re-test 3 G2: an untrusted key file is NOT "no key": while a phone is
        paired, the gates still ask, and the card can only be approved once the phone registers its key again."""
        # O-0138 final B5: any paired phone gates, key or not. A phone without a key (no Face ID set up, or not
        # connected since pairing) can only refuse the card, so the answer is no until it has one.
        return bool(list(device_ids))

    # --- requests from the agent ---
    async def request(self, action: str, params: dict | None = None, summary: str = "",
                      timeout_s: float | None = None) -> dict:
        if not (isinstance(action, str) and ACTION_RE.match(action)):
            raise ValueError("action must match [a-z0-9_.-]{1,64}")
        params = _clean_params(params or {}, action)
        summary = str(summary)[:300]
        if self.helper is not None:
            args = {"action": action, "params": params, "summary": summary}
            if timeout_s:
                args["timeout_s"] = float(timeout_s)
            return await self.ask_helper("approval_create", args, action, params, summary)
        tier = tier_of(await self.policy(), action)
        rid = secrets.token_hex(8)
        base = {"id": rid, "action": action, "tier": tier, "params": params, "summary": summary}
        self.audit.write("requested", **base)
        if self.halted and action not in HALT_OK:
            return self._close(base, "denied", "kill-switch", "stopped: resume first")
        if tier == 0:
            return self._close(base, "approved", "auto")
        if tier == 3:
            return self._close(base, "denied", "policy", "only at the computer: do it there by hand")
        timeout = min(float(timeout_s or TIMEOUT_S[tier]), MAX_TIMEOUT_S)
        p = Pending(rid, action, params, summary, tier, int(time.time() + timeout),
                    future=asyncio.get_running_loop().create_future())
        self.pending[rid] = p
        # Both tiers get a phone card. Tier 1: a plain Yes tap (or the voice yes). Tier 2: Face ID signs the payload.
        p.payload = json.dumps({"v": 1, "id": rid, "nonce": secrets.token_hex(16), "action": action,
                                "params": params, "summary": summary, "tier": tier,
                                "expires_at": p.expires_at, "pc": self.pc_name},
                               sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if tier == 1:
            p.word = secrets.choice(WORDS)
            await self.speak(f"Approval needed: {summary or action.replace('_', ' ')}. "
                             f"To allow it, say: yes {p.word}, or tap Yes on your phone. To refuse, say no.")
        await self._send_card(p)
        try:
            decision, by, reason = await asyncio.wait_for(p.future, timeout)
        except asyncio.TimeoutError:
            decision, by, reason = "timeout", "", "no answer in time"
        finally:
            self.pending.pop(rid, None)
        await self._safe_send({"type": "approval_done", "v": 1, "id": rid, "decision": decision})
        return self._close(base, decision, by, reason)

    async def ask_helper(self, method: str, args: dict, action: str, params: dict, summary: str) -> dict:
        """P6: the helper creates the record (tier, Stop, caps, payload); the relay asks and waits."""
        try:
            r = await asyncio.to_thread(self.helper.call, method, args)
        except Exception as e:
            log.warning("%s refused: %s", method, e)
            return {"id": "", "action": action, "tier": -1, "tier_name": "", "decision": "denied", "by": "helper",
                    "reason": helper_reason(e)}
        rid, tier = str(r.get("id", "")), int(r.get("tier", -1))
        out = {"id": rid, "action": action, "tier": tier, "tier_name": TIER_NAMES.get(tier, "")}
        if r.get("decision") != "pending":
            return {**out, "decision": r.get("decision", "denied"), "by": r.get("by", ""),
                    "reason": r.get("reason", "")}
        p = Pending(rid, action, params, summary, tier, int(r["expires_at"]), payload=r["payload"],
                    future=asyncio.get_running_loop().create_future())
        self.pending[rid] = p
        if tier == 1:
            p.word = secrets.choice(WORDS)
            await self.speak(f"Approval needed: {summary or action.replace('_', ' ')}. "
                             f"To allow it, say: yes {p.word}, or tap Yes on your phone. To refuse, say no.")
        await self._send_card(p)
        try:
            decision, by, reason = await asyncio.wait_for(p.future, max(1.0, p.expires_at - time.time()))
        except asyncio.TimeoutError:
            decision, by, reason = "timeout", "", "no answer in time"
            await self._close_helper(rid, "timeout", "")
        finally:
            self.pending.pop(rid, None)
        await self._safe_send({"type": "approval_done", "v": 1, "id": rid, "decision": decision})
        return {**out, "decision": decision, "by": by, "reason": reason}

    async def _close_helper(self, rid: str, decision: str, by: str) -> None:
        try:
            await asyncio.to_thread(self.helper.call, "approval_close", {"id": rid, "decision": decision, "by": by})
        except Exception as e:
            log.warning("approval_close: %s", e)

    async def _respond(self, p: Pending, decision: str, via: str, device_id: str = "", sig: str = "",
                       key_id: str = "") -> bool:
        """P6: the helper decides (tier 2 = its own signature check). True = decided."""
        args = {"id": p.id, "decision": decision, "via": via}
        for k, v in (("device_id", device_id), ("sig", sig), ("key_id", key_id)):
            if v:
                args[k] = v
        try:
            r = await asyncio.to_thread(self.helper.call, "approval_respond", args)
        except Exception as e:  # a bad signature, expired, etc.: the card stays waiting (as without a helper)
            log.info("approval %s answer refused by the helper: %s", p.id, e)
            return False
        return self._decide(p.id, r.get("decision", "denied"), r.get("by", via))

    async def gated(self, method: str, args: dict, action: str, params: dict, summary: str):
        """P6: call a helper gate; if it needs approved(action), ask the phone, then call again with that id.
        ValueError (plain words) when refused."""
        from relay.helper_api import HelperError
        try:
            return await asyncio.to_thread(self.helper.call, method, args)
        except HelperError as e:
            if e.code != "needs_approval":
                raise ValueError(helper_reason(e)) from None
        r = await self.request(action, params, summary)
        if r["decision"] != "approved":
            raise ValueError(f"needs Face ID on the phone: {r['decision']}")
        try:
            return await asyncio.to_thread(self.helper.call, method, {**args, "approval_id": r["id"]})
        except HelperError as e:
            raise ValueError(helper_reason(e)) from None

    def _close(self, base: dict, decision: str, by: str, reason: str = "") -> dict:
        self.audit.write("decided", **base, decision=decision, by=by, reason=reason)
        log.info("approval %s %s (tier %d) -> %s by %s", base["id"], base["action"], base["tier"], decision, by or "-")
        return {"id": base["id"], "action": base["action"], "tier": base["tier"],
                "tier_name": TIER_NAMES[base["tier"]], "decision": decision, "by": by, "reason": reason}

    def _decide(self, rid: str, decision: str, by: str, reason: str = "") -> bool:
        p = self.pending.get(rid)
        if not p or p.future.done():
            return False
        p.future.set_result((decision, by, reason))
        return True

    # --- voice (tier 1) ---
    def hearing(self) -> bool:
        """Echo guard: while a voice approval waits, transcripts heard during TTS are dropped (the phone's
        speaker can feed our own "say yes <word>" back into the mic)."""
        return not (self.speaking and any(p.tier == 1 for p in self.pending.values()))

    async def on_voice(self, text: str) -> bool:
        """An utterance. True = it was an approval answer (don't send it to the agent)."""
        voice = [p for p in self.pending.values() if p.tier == 1 and not p.future.done()]
        if not voice:
            return False
        said = _norm(text)
        for p in voice:
            if said == f"yes {p.word}":
                if self.helper is not None:
                    await self._respond(p, "approve", "voice")
                else:
                    self._decide(p.id, "approved", "voice")
                return True
        if said in {"no", "deny", "cancel", "refuse"} or any(said == f"no {p.word}" for p in voice):
            for p in voice:
                self._refuse(p, "voice")
            return True
        if said == "yes":  # no word at all: a reminder, not a guess
            await self.speak("Say yes and the word I said, or no.")
            return True
        if said.startswith("yes "):  # O-0138 S6: a wrong word denies (no walking the word list)
            for p in voice:
                self._refuse(p, "voice", "wrong word")
            await self.speak("That wasn't the word, so I said no. Ask again if you meant yes.")
            return True
        return False

    def _refuse(self, p: Pending, by: str, reason: str = "") -> bool:
        """Refusing needs no proof: it can only make things safer. Helper mode: recorded there too."""
        if self.helper is not None:
            via, _, dev = by.partition(":")
            try:
                if via in ("phone", "voice"):
                    self.helper.call("approval_respond", {"id": p.id, "decision": "deny", "via": via,
                                                          **({"device_id": dev} if dev else {})})
                else:  # the PC panel etc.
                    self.helper.call("approval_close", {"id": p.id, "decision": "denied", "by": by})
            except Exception as e:
                log.warning("approval_respond deny: %s", e)
        return self._decide(p.id, "denied", by, reason)

    # --- phone (tier 2) ---
    async def _send_card(self, p: Pending) -> None:
        await self._safe_send({"type": "approval_request", "v": 1, "id": p.id, "payload": p.payload,
                               "expires_at": p.expires_at})

    async def _safe_send(self, msg: dict) -> bool:
        try:
            return bool(await self.send(msg))
        except Exception as e:  # a dropped phone must not break the request; resend() on rejoin
            log.warning("approval message not sent: %s", e)
            return False

    async def resend(self) -> None:
        """The phone (re)joined: show it every card still waiting."""
        for p in list(self.pending.values()):
            if not p.future.done():
                await self._send_card(p)

    def trusted_keys(self) -> dict:
        """Re-test F2: the keys this relay trusts, held in memory. Edits to approval_keys.json while it runs are
        ignored; at start the file is trusted only if it matches the saved baseline (else the phone registers again,
        and the change is announced by check_state). ponytail: the agent's user can still read the LiveKit secret
        and act as the phone; preventing that is the P6 helper."""
        if self._trusted is None:
            # O-0138 final B4: the keys themselves live in the OS store; the file is only a copy for people
            stored = self.state_store.get("keys")
            try:
                keys = json.loads(stored) if stored is not None else None
            except ValueError:
                keys = None
            paired = (self.home / "devices.json").exists() or self.keys_path.exists()
            if self._saved_baseline() is None and paired:  # the saved state is gone: stay stopped (G1)
                self.state_missing = True
                self.audit.write("state_missing", reason="no saved state for a paired phone")
            if isinstance(keys, dict):
                self._trusted = keys
                return self._trusted
            try:
                keys = json.loads(self.keys_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                keys = {}
            base = self._saved_baseline()
            paired = (self.home / "devices.json").exists() or self.keys_path.exists()
            if not paired:
                keys = {}
            elif base is not None and base.get("approval_keys.json") == _file_hash(self.keys_path) and keys:
                self.state_store.set("keys", json.dumps(keys))  # from before this fix: the file was intact
            elif base is None and paired:  # the saved state was removed (or never saved): don't trust, stay stopped
                self.state_missing = self.keys_untrusted = True
                self.audit.write("keys_untrusted", reason="no saved state for a paired phone")
                keys = {}
            else:
                self.audit.write("keys_untrusted", reason="the phone keys were removed or changed outside the relay")
                keys = {}
                self.keys_untrusted = True
            self._trusted = keys if isinstance(keys, dict) else {}
        return self._trusted

    def _keys(self) -> dict:
        return self.trusted_keys()

    async def on_phone_message(self, device_id: str, data: bytes) -> None:
        """Topic `approval` from a paired phone (the caller checked the identity)."""
        try:
            m = json.loads(data)
            kind = m["type"]
        except (ValueError, KeyError, TypeError):
            return
        if kind == "approval_key":
            if self.helper is None:  # P6: the key goes to the helper over HTTPS (/pair, /key); the relay's copy
                await self._register_key(device_id, m)  # could be swapped, so it is ignored
        elif kind == "approval_response":
            if self.helper is not None:
                await self._on_response_helper(device_id, m)
            else:
                self._on_response(device_id, m)

    async def _on_response_helper(self, device_id: str, m: dict) -> None:
        p = self.pending.get(m.get("id"))
        decision = m.get("decision")
        if not p or p.future.done() or decision not in ("approve", "deny"):
            return
        if decision == "deny":
            self._refuse(p, f"phone:{device_id}")
        elif p.tier == 1:
            await self._respond(p, "approve", "phone-tap", device_id)
        else:
            await self._respond(p, "approve", "phone", device_id, str(m.get("sig") or ""), str(m.get("key_id") or ""))

    async def _register_key(self, device_id: str, m: dict) -> None:
        """Trust on first use per paired phone. A different key for the same phone is refused: re-pair to change it
        (a new pairing is a new device_id)."""
        key_id, pub = m.get("key_id"), m.get("pub")
        try:
            raw = base64.b64decode(pub, validate=True)
            assert isinstance(key_id, str) and 0 < len(key_id) <= 64 and len(raw) == 65 and raw[0] == 4
        except Exception:
            await self._safe_send({"type": "approval_key_ack", "v": 1, "key_id": key_id, "ok": False,
                                   "reason": "want key_id + base64 X9.63 P-256 public key"})
            return
        keys = self._keys()
        have = keys.get(device_id)
        if not have and self.keys_untrusted and device_id in self._devices_at_start:
            # O-0138 final B4: the keys were removed or changed outside the relay: a phone paired before that must
            # pair again (a new device id) instead of registering a key on trust, which anyone could do first
            self.audit.write("key_refused", device=device_id, key_id=key_id, reason="keys untrusted: pair again")
            await self._safe_send({"type": "approval_key_ack", "v": 1, "key_id": key_id, "ok": False,
                                   "reason": "the approval keys on the computer were changed: pair this phone again"})
            return
        if have and have["pub"] != pub:
            self.audit.write("key_refused", device=device_id, key_id=key_id)
            await self._safe_send({"type": "approval_key_ack", "v": 1, "key_id": key_id, "ok": False,
                                   "reason": "this phone already has a key: pair again to replace it"})
            return
        if not have:
            from relay.tls import write_private
            keys[device_id] = {"key_id": key_id, "pub": pub, "added": int(time.time())}
            self.state_store.set("keys", json.dumps(keys))  # O-0138 final B4: the trusted copy
            write_private(self.keys_path, (json.dumps(keys, indent=2) + "\n").encode("utf-8"))
            self.audit.write("key_added", device=device_id, key_id=key_id,
                             fingerprint=hashlib.sha256(raw).hexdigest()[:16])
        await self._safe_send({"type": "approval_key_ack", "v": 1, "key_id": key_id, "ok": True})

    def _on_response(self, device_id: str, m: dict) -> None:
        p = self.pending.get(m.get("id"))
        decision = m.get("decision")
        if not p or p.tier not in (1, 2) or decision not in ("approve", "deny"):
            return
        if decision == "deny":  # refusing needs no signature: it can only make things safer
            self._decide(p.id, "denied", f"phone:{device_id}")
            return
        if p.tier == 1:  # low risk: a tap from the paired phone (identity checked by the caller), like the voice yes
            self._decide(p.id, "approved", f"phone-tap:{device_id}")
            return
        if time.time() > p.expires_at:
            self.audit.write("signature_refused", id=p.id, device=device_id, reason="expired")
            return
        key = self._keys().get(device_id)
        try:
            sig = base64.b64decode(m.get("sig", ""), validate=True)
            ok = bool(key) and m.get("key_id") == key["key_id"] and self.verifier.verify(
                base64.b64decode(key["pub"]), signed_message(p.payload, "approve"), sig)
        except Exception:
            ok = False
        if not ok:
            self.audit.write("signature_refused", id=p.id, device=device_id, key_id=m.get("key_id"),
                             reason="no key for this phone" if not key else "bad signature")
            return
        self._decide(p.id, "approved", f"phone:{device_id}:{key['key_id']}")

    # --- PC panel ---
    def deny(self, rid: str, by: str = "pc-panel") -> bool:
        p = self.pending.get(rid)
        return self._refuse(p, by) if p else False

    # --- kill switch ---
    def kill(self, why: str = "stop") -> int:
        self.halted = True
        if self.helper is not None:  # only makes things safer: the helper denies its pending records too
            try:
                self.helper.call("stop", {"why": str(why)[:200]})
            except Exception as e:
                log.error("safety helper stop failed: %s", e)
            return sum(self._decide(rid, "denied", "kill-switch", why) for rid in list(self.pending))
        n = sum(self._decide(rid, "denied", "kill-switch", why) for rid in list(self.pending))
        self.audit.write("kill_switch", on=True, why=why, denied=n)
        return n

    def resume(self, approval_id: str = "") -> None:
        """Helper mode: Stop is the helper's flag. With an approved(resume_agent) id it is cleared there; without
        one, this only follows the helper (e.g. the phone's own POST /resume). HelperError if refused."""
        if self.helper is not None:
            if approval_id:
                self.helper.call("resume", {"approval_id": approval_id})
            self.halted = bool(self.helper.call("status", {}).get("stopped"))
            return
        if self.halted:
            self.halted = False
            self.audit.write("kill_switch", on=False)

    def on_event(self, ev: dict) -> None:
        """P6: the relay's `events` long-poll passes each helper event here, to keep the Stop cache right."""
        if ev.get("kind") == "stopped":
            self.halted = True
            for rid in list(self.pending):
                self._decide(rid, "denied", "kill-switch", "stopped")
        elif ev.get("kind") == "resumed":
            self.halted = False
        elif ev.get("kind") == "approval_decided":  # a credential_fill answered by the phone's POST /value
            self._decide(str(ev.get("id", "")), ev.get("decision", "denied"), ev.get("by", ""))

    def view(self) -> dict:
        now = time.time()
        pending = [{"id": p.id, "action": p.action, "tier": p.tier, "summary": p.summary, "params": p.params,
                    "expires_in": max(0, int(p.expires_at - now))} for p in self.pending.values()]
        if self.helper is not None:
            st = self.helper.call("status", {})
            pol = st.get("policy") or self.helper.call("policy_get", {})
            self.halted = bool(st.get("stopped"))
            return {"file": "(safety helper)", "broken": "", "tiers": TIER_NAMES,
                    "unknown_tier": pol.get("unknown_tier", UNKNOWN_TIER), "floor": pol.get("floor", FLOOR),
                    "actions": [{"action": k, "tier": v} for k, v in sorted(pol.get("actions", {}).items())],
                    "pending": pending, "halted": self.halted, "audit": self.audit.tail(20)[::-1],
                    "audit_ok": bool(st.get("audit_ok")),
                    "keys": [{"device": d["device_id"], "key_id": "registered"} for d in st.get("devices", [])
                             if d.get("has_key")]}
        pol = self.effective_policy()
        return {
            "file": str(self.policy_path), "broken": pol.get("broken", ""),
            "tiers": TIER_NAMES, "unknown_tier": pol["unknown_tier"], "floor": FLOOR,
            "actions": [{"action": k, "tier": tier_of(pol, k)} for k in sorted(pol["actions"])],
            "pending": pending,
            "halted": self.halted,
            "audit": self.audit.tail(20)[::-1],
            "audit_ok": verify_chain(self.audit.path) is None,
            "keys": [{"device": d, "key_id": k["key_id"]} for d, k in self._keys().items()],
        }


# ---------- CLI (what the agent runs) ----------

def ask(port: int, action: str, params: dict, summary: str, timeout_s: float | None = None) -> dict:
    import urllib.request
    body = {"action": action, "params": params, "summary": summary}
    if timeout_s:
        body["timeout_s"] = timeout_s
    from relay.config import load_config, local_headers
    req = urllib.request.Request(f"http://127.0.0.1:{port}/approvals/request", data=json.dumps(body).encode(),
                                 headers=local_headers(load_config().home), method="POST")
    with urllib.request.urlopen(req, timeout=(timeout_s or max(TIMEOUT_S.values())) + 30) as r:
        return json.loads(r.read())


def cli(argv: list[str] | None = None) -> int:
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="python -m relay.approvals", description="ask the user before a powerful action")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask", help="ask for approval; blocks until approved, denied or timed out")
    a.add_argument("action")
    a.add_argument("--summary", default="")
    a.add_argument("--param", action="append", default=[], metavar="KEY=VALUE")
    a.add_argument("--timeout", type=float)
    a.add_argument("--script-file", help="admin_script: the PowerShell script (no quoting, no command-line limit)")
    sub.add_parser("verify-audit", help="check the audit log's hash chain")
    args = ap.parse_args(argv)
    from relay.config import load_config
    cfg = load_config()
    if args.cmd == "verify-audit":
        bad = verify_chain(cfg.home / "audit.log")
        print("audit log intact" if bad is None else f"audit log broken at line {bad}")
        return 0 if bad is None else 1
    params = dict(p.split("=", 1) if "=" in p else (p, "") for p in args.param)
    if args.script_file:  # PLAN-REVIEW edit 7: from a file, not --param (quoting, the 8191-character line)
        from pathlib import Path
        try:
            params["script"] = Path(args.script_file).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            print(json.dumps({"decision": "error", "reason": f"--script-file: {e}"}), file=sys.stderr)
            return 2
    if args.action == "admin_script" and "script" in params:  # O-0222: the phone signs the text + its hash
        from relay.helper.elevate import script_sha256
        params["script"] = params["script"].replace("\r\n", "\n")
        try:
            params.setdefault("sha256", script_sha256(params["script"]))
        except UnicodeEncodeError:
            pass  # the check below says why
    if args.action in ("admin_install", "admin_script"):  # say in plain words what the phone will show
        from relay.helper.elevate import CHECKS, Refused
        check, card, _ = CHECKS[args.action]
        try:
            print(f"Asking the phone: {card(check(params))}", file=sys.stderr)
        except Refused as e:
            print(json.dumps({"decision": "error", "reason": f"{args.action}: {e}"}), file=sys.stderr)
            return 2
    import urllib.error
    try:
        out = ask(cfg.speak_port, args.action, params, args.summary, args.timeout)
    except urllib.error.HTTPError as e:  # the relay answered with an error (bad action name, guard)
        print(e.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except OSError as e:
        print(json.dumps({"decision": "error", "reason": f"relay not reachable: {e}"}), file=sys.stderr)
        return 2
    print(json.dumps(out))
    if args.action in ("admin_install", "admin_script") and out.get("decision") == "approved":
        return admin_install(cfg.home, str(out.get("id", "")), params,
                             **({"method": "admin_script"} if args.action == "admin_script" else {}))
    return 0 if out.get("decision") == "approved" else 1


def admin_install(home, approval_id: str, params: dict, wait_s: float = 1800, helper=None,
                  method: str = "admin_install") -> int:
    """O-0170: after the phone's yes, the safety helper spends that approval and hands the signed request to the
    install service, which re-checks everything itself. Waits for its result. 0 = installed. O-0222: method
    admin_script runs the approved script instead, and prints its exit code and output."""
    import sys
    from relay.helper_api import HelperError, read_mode
    from relay.naming import APP_SLUG
    if helper is None:
        mode = read_mode(home)
        if mode["mode"] not in ("service", "daemon"):
            print("NOT installed: admin installs need the safety helper (Windows: installer -AdminInstall; "
                  "Mac: the installer's 'Admin installs by Face ID' option)")
            return 1
        from relay.helper.client import HelperClient
        helper = HelperClient(mode["addr"], mode.get("server_sid"), connect_wait=5)
    try:
        seq = helper.call("events", {"after": 1 << 62, "timeout_s": 0})["seq"]
        helper.call(method, {**params, "approval_id": approval_id})
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            r = helper.call("events", {"after": seq, "timeout_s": 25})
            seq = r["seq"]
            for ev in r["events"]:
                if ev.get("kind") == f"{method}_done" and ev.get("approval_id") == approval_id:
                    if method == "admin_script":
                        if not ev.get("ok"):
                            print(f"NOT run: {ev.get('error') or 'refused'}")
                            return 1
                        print(json.dumps({k: ev.get(k) for k in ("rc", "stdout", "stderr", "truncated")}))
                        return 0 if ev.get("rc") == 0 else 1
                    if ev.get("ok"):
                        print(f"installed {params.get('package_id')}")
                        return 0
                    print(f"NOT installed: {ev.get('error') or 'refused'}")
                    return 1
    except HelperError as e:
        print(f"NOT installed: {e.code}: {e.msg}")
        return 1
    except OSError as e:
        print(f"NOT installed: safety helper not reachable: {e}", file=sys.stderr)
        return 2
    print(f"no result after {int(wait_s)} s: check `{APP_SLUG} helper status` and the audit log", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(cli())
