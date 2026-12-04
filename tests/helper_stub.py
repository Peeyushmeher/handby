"""In-memory stand-in for the P6 safety helper, with the documented semantics of relay/helper_api.py.

For I3/I4 tests before (and besides) the real Core. No files, no network, no crypto: signature checks go through the
`verify(pub_bytes, message_bytes, sig_bytes) -> bool` callable you pass (default: sig == b"ok:" + message).

    h = HelperStub()
    dev, secret = h.pair_phone(key=True)          # a paired phone with a key (test shortcut)
    r = h.call("approval_create", {"action": "payment", ...})
    h.approve(r["id"], dev)                       # the phone's Face ID yes, signed (test shortcut)
    h.call("card_release", {...})
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import secrets
import time
from datetime import date
from decimal import Decimal, InvalidOperation

from relay import helper_api as api
from relay.helper_api import HelperError

TIER_NAMES = {0: "auto", 1: "voice", 2: "phone", 3: "pc"}
FAKE_PUB = base64.b64encode(b"\x04" + b"\x01" * 64).decode()


def _default_verify(pub: bytes, message: bytes, sig: bytes) -> bool:
    return sig == b"ok:" + message


def fake_sig(payload: str, decision: str = "approve") -> str:
    """What the default verify accepts for this payload."""
    return base64.b64encode(b"ok:" + f"{payload}\n{decision}".encode("utf-8")).decode()


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _money(s) -> Decimal:
    try:
        d = Decimal(str(s).strip().lstrip("$"))
    except InvalidOperation:
        raise HelperError("bad_request", f"want an amount like 22.50, got {s!r}") from None
    if not d.is_finite() or d <= 0 or d > Decimal("1000000"):
        raise HelperError("bad_request", f"want an amount above 0, got {s!r}")
    return d.quantize(Decimal("0.01"))


class HelperStub:
    def __init__(self, verify=_default_verify, clock=time.time, role: str = api.OWNER,
                 default_actions: dict | None = None, floor: dict | None = None):
        if default_actions is None or floor is None:
            from relay.approvals import DEFAULT_ACTIONS, FLOOR
            default_actions = DEFAULT_ACTIONS if default_actions is None else default_actions
            floor = FLOOR if floor is None else floor
        self.verify, self.clock, self.role = verify, clock, role
        self.floor = dict(floor)
        self.policy = {"unknown_tier": 2, "actions": dict(default_actions)}
        self.stopped = False
        self.desktop_enabled = False
        self.devices: dict[str, dict] = {}       # device_id -> {device_id, name, added, secret_hash, key}
        self.pending_code: dict | None = None
        self.revoke_pending: dict[str, float] = {}
        self.approvals: dict[str, dict] = {}
        self.caps = {"per_order": None, "per_day": None}
        self.ledger_rows: list[dict] = []
        self.cards: dict[str, dict] = {}
        self.released: set[tuple[str, str]] = set()
        self.values: dict[str, dict] = {}        # PLAN-pay2: approval id -> {kind, site, value}
        self.profile: dict = {}
        self.audit: list[dict] = []
        self.events_list: list[dict] = []
        self.kicked: list[str] = []
        self.calls: list[tuple[str, dict]] = []  # every call, for assertions
        self.key_slot_until = 0.0
        self.ever_paired = False
        self.caller = role

    # ---------- the Helper protocol ----------
    def call(self, method: str, args: dict | None = None):
        return self.dispatch(method, args or {}, self.role)

    def dispatch(self, method: str, args: dict, role: str):
        args = api.check_args(method, args, role)
        self.calls.append((method, copy.deepcopy(args)))
        self.caller = role
        self._tick()
        return copy.deepcopy(getattr(self, "m_" + method)(**args))

    # ---------- test shortcuts ----------
    def pair_phone(self, name: str = "phone", key: bool = True) -> tuple[str, str]:
        dev, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
        self.devices = {dev: {"device_id": dev, "name": name, "added": self.clock(), "secret_hash": _h(secret),
                              "key": {"key_id": "k1", "pub": FAKE_PUB} if key else None}}
        self.ever_paired = True
        return dev, secret

    def approve(self, rid: str, device_id: str | None = None) -> dict:
        """The phone's signed yes (tier 2), or a tap (tier 1)."""
        a = self.approvals[rid]
        device_id = device_id or next(iter(self.devices), "")
        if a["tier"] >= 2:
            return self.call("approval_respond", {"id": rid, "decision": "approve", "device_id": device_id,
                                                  "via": "phone", "key_id": self.devices[device_id]["key"]["key_id"],
                                                  "sig": fake_sig(a["payload"])})
        return self.call("approval_respond", {"id": rid, "decision": "approve", "device_id": device_id,
                                              "via": "phone-tap"})

    def proof(self, action: str, params: dict | None = None) -> str:
        """A fresh signed approval for `action` (needs a paired phone with a key): its id, for approval_id."""
        if not self.devices:
            self.pair_phone()
        r = self.m_approval_create(action, params or {}, "test")
        self.approve(r["id"])
        return r["id"]

    # ---------- internals ----------
    def _audit(self, event: str, **fields) -> int:
        self.audit.append({"t": self.clock(), "event": event, **fields})
        return len(self.audit)

    def _event(self, kind: str, **fields) -> None:
        self.events_list.append({"seq": len(self.events_list) + 1, "kind": kind, "t": self.clock(), **fields})

    def _tier(self, action: str) -> int:
        return max(self.policy["actions"].get(action, self.policy["unknown_tier"]), self.floor.get(action, 0))

    def _tick(self) -> None:
        now = self.clock()
        self.revoke_pending.clear()  # review M2: no lost-phone timer

    def _do_revoke(self, dev: str, why: str) -> None:
        self.revoke_pending.pop(dev, None)
        if self.devices.pop(dev, None):
            self.kicked.append(f"phone-{dev}")
            self._audit("device_revoked", device=dev, why=why)
            self._event("device_revoked", device_id=dev)

    def _proven(self, approval_id: str | None, action: str, params: dict | None = None, consume: bool = True) -> dict:
        a = self.approvals.get(approval_id or "")
        if self.stopped and action not in ("resume_agent", "remove_phone"):  # review S3
            raise HelperError("stopped", "resume first")
        ok = (a and a["action"] == action and a["decision"] == "approved" and a["verified"] and a["tier"] >= 2
              and not a["used"] and self.clock() - a["decided_at"] < api.PROOF_MAX_AGE_S
              and all(a["params"].get(k) == v for k, v in (params or {}).items()))
        if not ok:
            raise HelperError("needs_approval", f"needs a Face ID approval for {action}")
        if consume:
            a["used"] = True
        return a

    def _phone(self, secret: str) -> str:
        h = _h(secret)
        for d in self.devices.values():
            if secrets.compare_digest(h, d["secret_hash"]):
                if d.get("confirmed") is False:  # review T1
                    raise HelperError("conflict", "waiting for the computer to confirm this phone")
                return d["device_id"]
        raise HelperError("forbidden", "unknown phone")

    def _decide(self, a: dict, decision: str, by: str, verified: bool = False) -> None:
        a.update(decision=decision, by=by, verified=verified, decided_at=self.clock())
        self._audit("decided", id=a["id"], action=a["action"], decision=decision, by=by)
        if decision == "approved" and a["kind"] == "payment":
            self.ledger_rows.append({**a["params"], "payment_id": a["id"], "t": int(self.clock()),
                                     "day": date.today().isoformat()})

    # ---------- methods ----------
    def m_hello(self, **kw):
        v = kw["api"]
        if v != api.API:
            raise HelperError("version", f"helper api {api.API}, client {v}")
        return {"api": api.API, "version": "stub", "mode": "inprocess", "owner": "test", "stopped": self.stopped}

    def m_status(self):
        now = self.clock()
        return {"stopped": self.stopped, "desktop_enabled": self.desktop_enabled,
                "devices": [{"device_id": d["device_id"], "name": d["name"], "added": d["added"],
                             "has_key": bool(d["key"] and not d["key"].get("migrated")),
                             "key_migrated": bool(d["key"] and d["key"].get("migrated")),
                             "confirmed": d.get("confirmed") is not False,
                             "key_fp": hashlib.sha256(base64.b64decode(d["key"]["pub"])).hexdigest()[:16]
                             if d["key"] else "",
                             "key_sha256": hashlib.sha256(base64.b64decode(d["key"]["pub"])).hexdigest()
                             if d["key"] else ""} for d in self.devices.values()],
                "policy": self.m_policy_get(), "caps": dict(self.caps),
                "cards": [{"last4": k, "exp": c["exp"]} for k, c in self.cards.items()],
                "pending": [{k: a[k] for k in ("id", "action", "tier", "summary", "params", "expires_at")}
                            for a in self.approvals.values() if a["decision"] == "pending" and a["expires_at"] > now],
                "audit_ok": True, "livekit_running": True,
                "revoke_pending": [{"device_id": d, "since": s, "due": s + api.REVOKE_WAIT_S}
                                   for d, s in self.revoke_pending.items()]}

    def m_events(self, after: int, timeout_s: float = 0):
        return {"seq": len(self.events_list), "events": [e for e in self.events_list if e["seq"] > after]}

    def m_room_token(self):
        return {"url": "ws://127.0.0.1:7880", "token": f"stub-token:{api.RELAY_IDENTITY}"}

    def m_kick(self, identity: str):
        self.kicked.append(identity)
        return {}

    def m_pair_code(self, approval_id: str | None = None):
        if self.caller != api.ADMIN:  # review M1: as the Core
            if self.devices:
                if not any(d["key"] and not d["key"].get("migrated") for d in self.devices.values()):
                    raise HelperError("forbidden", "the paired phone has no Face ID key: `admin pair`")
                self._proven(approval_id, "pair_new_device")
            elif self.ever_paired:
                raise HelperError("forbidden", "a phone was paired here before: `admin pair`")
        code = secrets.token_urlsafe(16)
        self.pending_code = {"code_hash": _h(code), "expires": self.clock() + 600,
                             "needs_confirm": self.caller == api.ADMIN}
        return {"url": "https://127.0.0.1:8443", "code": code, "fp": "ab" * 32, "mode": "lan"}

    def m_revoke(self, device_id: str, approval_id: str | None = None):
        d = self.devices.get(device_id)
        if not d:
            raise HelperError("not_found", "no such device")
        if self.caller == api.ADMIN:
            self._do_revoke(device_id, "removed at the computer (admin)")
            return {"revoked": True}
        if not d["key"] or d["key"].get("migrated"):  # review M1 / R2
            raise HelperError("forbidden", f"this phone has no Face ID key: `admin revoke {device_id}`")
        self._proven(approval_id, "remove_phone")  # review M2: no timer
        self._do_revoke(device_id, "approved on the phone")
        return {"revoked": True}

    def m_pair_confirm(self, device_id: str):
        if device_id not in self.devices:
            raise HelperError("not_found", "no such device")
        self.devices[device_id]["confirmed"] = True
        for old in [x for x in self.devices if x != device_id]:
            self._do_revoke(old, "replaced by a new pairing")
        return {"confirmed": True}

    def m_revoke_cancel(self, device_id: str):
        if self.revoke_pending.pop(device_id, None) is not None:
            self._event("revoke_cancelled", device_id=device_id)
        return {}

    def _create(self, action: str, params: dict, summary: str, timeout_s, kind: str = "plain"):
        if not re.fullmatch(r"[a-z0-9_.-]{1,64}", action):
            raise HelperError("bad_request", "action must match [a-z0-9_.-]{1,64}")
        params = {str(k)[:64]: str(v)[:500] for k, v in list(params.items())[:20]}
        from relay.helper.core import GATE_SUMMARY  # review S5: the helper's text for gates
        summary = GATE_SUMMARY.get(action, summary)
        tier = self._tier(action)
        rid = secrets.token_hex(8)
        base = {"id": rid, "action": action, "tier": tier, "params": params, "summary": str(summary)[:300],
                "kind": kind, "payload": "", "expires_at": 0, "decision": "pending", "by": "", "verified": False,
                "decided_at": 0.0, "used": False}
        self.approvals[rid] = base
        if self.stopped and action not in ("resume_agent", "remove_phone"):
            self._decide(base, "denied", "kill-switch")
            return {"id": rid, "decision": "denied", "by": "kill-switch", "reason": "stopped: resume first"}
        if tier == 0:
            self._decide(base, "approved", "auto")
            return {"id": rid, "decision": "approved", "by": "auto"}
        if tier == 3:
            self._decide(base, "denied", "policy")
            return {"id": rid, "decision": "denied", "by": "policy",
                    "reason": "only at the computer: do it there by hand"}
        timeout = min(float(timeout_s or {1: 60, 2: 120}[tier]), 600)
        base["expires_at"] = int(self.clock() + timeout)
        base["payload"] = api.canon({"v": 1, "id": rid, "nonce": secrets.token_hex(16), "action": action,
                                     "params": params, "summary": base["summary"], "tier": tier,
                                     "expires_at": base["expires_at"], "pc": "stub-pc"})
        return {"id": rid, "tier": tier, "tier_name": TIER_NAMES[tier], "payload": base["payload"],
                "expires_at": base["expires_at"], "decision": "pending"}

    def m_approval_create(self, action: str, params: dict | None = None, summary: str = "", timeout_s=None):
        return self._create(action, params or {}, summary, timeout_s)

    def m_approval_respond(self, id: str, decision: str, device_id: str = "", via: str = "phone",
                           sig: str = "", key_id: str = ""):
        a = self.approvals.get(id)
        if not a:
            raise HelperError("not_found", "no such approval")
        if a["decision"] != "pending":
            return {"id": id, "decision": a["decision"], "by": a["by"]}
        if decision not in ("approve", "deny") or via not in ("phone", "phone-tap", "voice"):
            raise HelperError("bad_request", "decision approve|deny, via phone|phone-tap|voice")
        if decision == "deny":
            self._decide(a, "denied", f"relay:{via}:{device_id}" if device_id else f"relay:{via}")
            return {"id": id, "decision": "denied", "by": a["by"]}
        if self.clock() > a["expires_at"]:
            raise HelperError("expired", "too late")
        if a["tier"] == 1:
            self._decide(a, "approved", f"relay:{via}:{device_id}" if device_id else f"relay:{via}")
            return {"id": id, "decision": "approved", "by": a["by"]}
        d = self.devices.get(device_id)
        if d and d.get("confirmed") is False:  # review T1: an unconfirmed admin-pair device signs nothing
            raise HelperError("denied", "this phone is not confirmed on the computer yet")
        if d and d["key"] and d["key"].get("migrated"):  # review R2
            raise HelperError("forbidden", "this phone's Face ID key came from the old install: pair it again")
        key = d and d["key"]
        try:
            ok = bool(key) and via == "phone" and key_id == key["key_id"] and self.verify(
                base64.b64decode(key["pub"]), f"{a['payload']}\napprove".encode(), base64.b64decode(sig, validate=True))
        except ValueError:
            ok = False
        if not ok:
            self._audit("signature_refused", id=id, device=device_id)
            raise HelperError("denied", "bad signature")
        self._decide(a, "approved", f"phone:{device_id}:{key_id}", verified=True)
        return {"id": id, "decision": "approved", "by": a["by"]}

    def m_approval_close(self, id: str, decision: str, by: str = ""):
        a = self.approvals.get(id)
        if not a:
            raise HelperError("not_found", "no such approval")
        if decision not in ("timeout", "denied"):
            raise HelperError("bad_request", "timeout|denied")
        if a["decision"] == "pending":
            self._decide(a, decision, by)
        return {}

    def m_approval_get(self, id: str):
        a = self.approvals.get(id)
        if not a:
            raise HelperError("not_found", "no such approval")
        return {k: v for k, v in a.items() if k != "kind"}

    def m_stop(self, why: str = "stop"):
        self.stopped = True
        self.values.clear()
        n = 0
        for a in self.approvals.values():
            if a["decision"] == "pending":
                self._decide(a, "denied", "kill-switch")
                n += 1
            elif a["decision"] == "approved" and a["action"] not in ("resume_agent", "remove_phone")                     and a["kind"] != "payment":
                a["used"] = True  # review S3
        self._event("stopped", why=why)
        return {"stopped": True, "denied": n}

    def m_resume(self, approval_id: str | None = None):
        via = "admin" if self.caller == api.ADMIN else "phone"
        if via != "admin":
            self._proven(approval_id, "resume_agent")
        self.stopped = False
        self._audit("kill_switch", on=False, via=via)
        self._event("resumed", via=via)
        return {"stopped": False}

    def m_policy_get(self):
        return {"v": 1, "unknown_tier": self.policy["unknown_tier"], "actions": dict(self.policy["actions"]),
                "floor": dict(self.floor), "tiers": TIER_NAMES}

    def m_policy_set(self, actions: dict, unknown_tier: int | None = None, approval_id: str | None = None):
        for k, v in actions.items():
            if not (re.fullmatch(r"[a-z0-9_.-]{1,64}", str(k)) and isinstance(v, int) and v in TIER_NAMES):
                raise HelperError("bad_request", f"bad entry {k!r}: {v!r}")
        new = {k: max(v, self.floor.get(k, 0)) for k, v in actions.items()}
        old_tier = lambda k: self._tier(k)  # noqa: E731
        names = set(new) | set(self.policy["actions"])
        new_unk = self.policy["unknown_tier"] if unknown_tier is None else unknown_tier
        if self.caller != api.ADMIN and (new_unk < self.policy["unknown_tier"] or any(
                self.floor.get(k) == 3 and new.get(k, new_unk) != self._tier(k) for k in names)):
            raise HelperError("forbidden", "only at the computer, as admin")
        lowered = new_unk < self.policy["unknown_tier"] or any(
            max(new.get(k, new_unk), self.floor.get(k, 0)) < old_tier(k) for k in names)
        if lowered:
            self._proven(approval_id, "lower_approval_tiers",
                         {"diff_sha256": api.actions_sha256(actions, unknown_tier)})
        self.policy = {"unknown_tier": new_unk, "actions": new}
        self._event("policy_changed")
        return self.m_policy_get()

    def m_desktop_set(self, enabled: bool, approval_id: str | None = None):
        if enabled and not self.desktop_enabled:
            self._proven(approval_id, "desktop_control_on")
        if enabled != self.desktop_enabled:
            self.desktop_enabled = enabled
            self._event("desktop_changed", enabled=enabled)
        return {"enabled": self.desktop_enabled}

    def m_caps_get(self):
        return dict(self.caps)

    def m_caps_set(self, **kw):
        new = dict(self.caps)
        for k, v in kw.items():
            new[k] = None if v in (None, "") else str(_money(v))
        inf = Decimal("Infinity")
        raised = any((Decimal(new[k]) if new[k] else inf) > (Decimal(self.caps[k]) if self.caps[k] else inf)
                     for k in new)
        if raised and self.caller != api.ADMIN:
            raise HelperError("forbidden", "raising a cap is done at the computer, as admin")
        self.caps = new
        self._event("caps_changed")
        return dict(self.caps)

    def m_pay_create(self, total: str, currency: str, merchant: str, card: str, item: str, site: str = ""):
        amount = _money(total)
        currency = currency.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", currency) or not re.fullmatch(r"\d{4}", card) or not merchant or not item:
            raise HelperError("bad_request", "want currency XXX, card NNNN, merchant, item")
        spent = sum((Decimal(r["total"]) for r in self.ledger_rows
                     if r["day"] == date.today().isoformat()), Decimal(0))  # review S4: every currency
        why = ""
        if self.caps["per_order"] and amount > Decimal(self.caps["per_order"]):
            why = f"over the per-order cap of {self.caps['per_order']}"
        elif self.caps["per_day"] and spent + amount > Decimal(self.caps["per_day"]):
            why = f"over the per-day cap of {self.caps['per_day']} ({spent} spent today)"
        if why:
            return {"decision": "denied", "by": "cap", "reason": why + ": change the cap at the computer"}
        params = {"total": str(amount), "currency": currency, "merchant": merchant, "card": card, "item": item}
        if site:
            params["site"] = site.strip().lower().removeprefix("www.")
        return self._create("payment", params, f"Total {currency} {amount} on card ending {card} at {merchant}: "
                                               f"{item}", None, kind="payment")

    def m_ledger(self):
        return list(self.ledger_rows)

    def m_receipt_attach(self, payment_id: str, path: str):
        row = next((r for r in self.ledger_rows if r["payment_id"] == payment_id), None)
        if row is None:
            raise HelperError("not_found", "no such payment")
        row["receipt"] = path
        return {}

    def m_card_add(self, number: str, exp: str, name: str):
        from relay.card import luhn
        num = re.sub(r"[ -]", "", number)
        if not (num.isdigit() and 13 <= len(num) <= 19 and luhn(num)):
            raise HelperError("bad_request", "that card number doesn't look right")
        if not re.fullmatch(r"(0[1-9]|1[0-2])/(\d{2})", exp.strip()) or not name.strip():
            raise HelperError("bad_request", "want the expiry as MM/YY and the name on the card")
        self.cards[num[-4:]] = {"number": num, "exp": exp.strip(), "name": name.strip()[:80]}
        return {"last4": num[-4:], "exp": exp.strip()}

    def m_card_remove(self, last4: str):
        if self.cards.pop(last4, None) is None:
            raise HelperError("not_found", "no such card")
        return {}

    def m_card_release(self, payment_id: str, field: str):
        if field not in api.RELEASE_FIELDS:
            raise HelperError("bad_request", "field number|expiry|name")
        if self.stopped:
            raise HelperError("stopped", "resume first")
        a = self.approvals.get(payment_id)
        if not (a and a["kind"] == "payment" and a["decision"] == "approved" and a["verified"]):
            raise HelperError("needs_approval", "no Face ID-approved payment with that id")
        if self.clock() - a["decided_at"] > api.CARD_WINDOW_S:
            raise HelperError("expired", "that payment's approval expired")
        if (payment_id, field) in self.released:
            raise HelperError("conflict", f"the {field} was already released for this payment")
        c = self.cards.get(a["params"]["card"])
        if not c:
            raise HelperError("not_found", "no saved card ends in those digits")
        self.released.add((payment_id, field))
        self._audit("card_release", field=field, card=a["params"]["card"], payment_id=payment_id)
        return {"value": {"number": c["number"], "expiry": c["exp"], "name": c["name"]}[field],
                "card": a["params"]["card"], "site": a["params"].get("site", "")}

    # ---- PLAN-pay2 phone value (same semantics as Core, minus the gate and the clocks) ----
    def m_value_ask(self, kind: str, site: str, payment_id: str = ""):
        if kind not in api.VALUE_KINDS:
            raise HelperError("bad_request", f"kind {'|'.join(api.VALUE_KINDS)}")
        site = site.strip().lower().removeprefix("www.")
        params = {"kind": kind, "site": site}
        if kind == "cvv":
            a = self.approvals.get(payment_id)
            if not (a and a["kind"] == "payment" and a["decision"] == "approved" and a["verified"]):
                raise HelperError("needs_approval", "the security code needs a Face ID-approved payment")
            if a["params"].get("site") != site:
                raise HelperError("bad_request", "that payment was for another website")
            params["payment_id"] = payment_id
        r = self._create("credential_fill", params, f"Send {kind} to {site}?", None)
        if r.get("decision") == "pending":
            self.values[r["id"]] = {"kind": kind, "site": site, "value": None}
        return r

    def phone_value(self, rid: str, value, save: bool = False, device_id: str | None = None) -> dict:
        """Test shortcut: the phone's signed yes plus the typed value, as POST /value does."""
        self.approve(rid, device_id)
        self.values[rid]["value"] = value
        if save:
            self.profile.update(value if isinstance(value, dict) else {"email": value})
        return {"ok": True}

    def m_value_release(self, id: str):
        v, a = self.values.get(id), self.approvals.get(id)
        if not (v and a and v["value"] is not None and a["decision"] == "approved" and a["verified"]
                and a.get("tier", 2) >= 2 and not a["used"]):
            raise HelperError("needs_approval", "nothing was approved and typed on the phone for that id")
        signed = json.loads(a["payload"])["params"]
        if signed.get("site") != v["site"] or signed.get("kind") != v["kind"]:
            raise HelperError("needs_approval", "the approved request doesn't match")
        del self.values[id]
        a["used"] = True
        self._audit("value_release", id=id, kind=v["kind"], site=v["site"])
        return {"kind": v["kind"], "site": v["site"],
                "value": {"email": v["value"]} if v["kind"] == "email" and isinstance(v["value"], str) else v["value"]}

    def m_audit_write(self, event: str, fields: dict | None = None):
        return {"seq": self._audit(event, src="relay", **(fields or {}))}

    def m_audit_tail(self, n: int = 20):
        return self.audit[-min(max(n, 0), api.AUDIT_TAIL_MAX):] if n else []

    def m_audit_verify(self):
        return {"ok": True, "bad_line": None}

    def m_import_keys(self, keys: dict):
        raise HelperError("forbidden", "keys come only from the phone (review M4)")

    def m_admin_wipe(self, purge: bool = False):
        self.__init__(self.verify, self.clock, self.role)
        return {}

    def m_admin_import(self, bundle: dict):
        for d in bundle.get("devices", []):
            self.devices[d["device_id"]] = {"device_id": d["device_id"], "name": d.get("device_name", ""),
                                            "added": d.get("paired_at", 0), "secret_hash": d["secret_hash"],
                                            "key": ({**bundle["keys"][d["device_id"]], "migrated": True}
                                                    if d["device_id"] in bundle.get("keys", {}) else None),
                                            "migrated": True}
            self.ever_paired = True
        self.stopped = self.stopped or bool(bundle.get("stopped"))
        slot = False  # review M4: no key slot
        self.key_slot_until = self.clock() + 600 if slot else 0
        self.tls = bundle.get("tls")
        return {"devices": len(bundle.get("devices", [])), "keys": len(bundle.get("keys", {})), "ledger": 0,
                "audit_lines": 0, "key_slot_open": slot, "tls": bool(self.tls)}

    # ---- phone-facing ----
    def m_phone_pair(self, code: str, device_name: str = "phone", key_id: str = "", pub: str = ""):
        p = self.pending_code
        if not p or self.clock() > p["expires"] or not secrets.compare_digest(_h(code), p["code_hash"]):
            raise HelperError("forbidden", "Scan again")
        dev, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
        confirmed = not p.get("needs_confirm")
        self.pending_code = None
        if confirmed:
            for old in list(self.devices):
                self._do_revoke(old, "replaced by a new pairing")
        self.devices[dev] = {"device_id": dev, "name": device_name[:64], "added": self.clock(),
                             "secret_hash": _h(secret), "key": {"key_id": key_id, "pub": pub} if pub else None,
                             "confirmed": confirmed}
        self.ever_paired = True
        self._event("device_paired", device_id=dev)
        return {"device_id": dev, "secret": secret, "pc_name": "stub-pc", "identity": f"phone-{dev}"}

    def m_phone_token(self, secret: str):
        dev = self._phone(secret)
        return {"serverUrl": "ws://127.0.0.1:7880", "participantToken": f"stub-token:phone-{dev}"}

    def m_phone_key(self, secret: str, key_id: str, pub: str):
        d = self.devices[self._phone(secret)]
        if d.get("migrated"):  # review S1
            raise HelperError("forbidden", "pair this phone again")
        if d["key"] and d["key"]["pub"] != pub:
            raise HelperError("conflict", "this phone already has a key: pair again to replace it")
        if not d["key"]:
            d["key"] = {"key_id": key_id, "pub": pub}
            self._event("key_added", device_id=d["device_id"])
        return {"ok": True}

    def m_phone_stop(self, secret: str):
        self._phone(secret)
        return self.m_stop("phone")

    def m_phone_forget(self, secret: str):
        dev = self._phone(secret)
        if self.devices[dev].get("migrated"):  # review S1
            raise HelperError("denied", "pair this phone again")
        self._do_revoke(dev, "removed on the phone")
        return {"removed": True}

    def m_phone_resume(self, secret: str):
        if self.devices[self._phone(secret)].get("migrated"):  # review S1
            raise HelperError("forbidden", "pair this phone again")
        self.stopped = False
        self._event("resumed")
        return {"stopped": False}
