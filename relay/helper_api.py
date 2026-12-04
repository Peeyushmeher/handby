"""P6 safety helper: the frozen contract between the relay (the agent's OS user) and the helper (another OS user).

Plan: .boss/al-planner-p6.md §1-§2. This file is the ONLY thing the relay, the transport and the core share.
Changes after the freeze go through the boss (t7y).

Design rule (plan §0): every call may come from the hostile agent. Nothing here grants anything without a phone
signature, a phone bearer secret, or an admin/root caller. Tier-1 approvals are never proof for a helper gate.

Wire: one JSON object per line (UTF-8, at most MAX_LINE bytes).
  request  {"v": 1, "id": <int>, "m": "<method>", "a": {...}}
  reply    {"id": <int>, "ok": true, "r": <result>}  or  {"id": <int>, "ok": false, "err": "<code>", "msg": "..."}

Roles (decided by the transport from the OS peer, never by the caller):
  owner  the owner's OS user (the relay, the CLI, and also the agent)
  admin  root / an elevated Administrators token (installer, uninstall, `handby admin ...`)
  web    in the helper process only: the phone-facing HTTPS (relay/helper/web.py). Never given to a socket peer.
A method allows the roles listed in METHODS. admin may also call every owner method.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from relay.naming import APP_NAME, APP_SLUG

API = 1
MAX_LINE = 256 * 1024

# ---------- errors ----------

ERRORS = {
    "bad_request": "wrong or missing arguments",
    "unknown_method": "no such method",
    "forbidden": "wrong caller role, or a bad phone code / bearer secret",
    "stopped": "Stop is on",
    "needs_approval": "approval_id missing, unknown, not approved by signature, wrong action or params, used, "
                      "or older than PROOF_MAX_AGE_S",
    "not_found": "no such device, card, payment or approval",
    "denied": "refused by a rule (e.g. over a cap)",
    "expired": "past expires_at",
    "conflict": "e.g. the device already has a different key",
    "version": "client and helper API versions differ: update the safety helper (run the installer)",
    "internal": "anything else",
}


class HelperError(Exception):
    def __init__(self, code: str, msg: str = ""):
        if code not in ERRORS:
            code, msg = "internal", f"{code}: {msg}"
        super().__init__(f"{code}: {msg}" if msg else code)
        self.code, self.msg = code, msg


# ---------- constants shared by core, relay and web ----------

PROOF_MAX_AGE_S = 600       # approved(X) must be decided less than this long ago
CARD_WINDOW_S = 600         # card_release: the payment approval's age limit
REVOKE_WAIT_S = 24 * 3600   # review M2: unused (no lost-phone timer any more); kept so old imports work
EVENTS_MAX_WAIT_S = 25
AUDIT_TAIL_MAX = 200
ROOM = "boss"
RELAY_IDENTITY = "relay"
RELAY_TOKEN_TTL_S = 6 * 3600
PHONE_TOKEN_TTL_S, LAN_PHONE_TOKEN_TTL_S = 24 * 3600, 120  # 120 s when the phone's URL is plain ws:// (as today)
EVENT_KINDS = ("stopped", "resumed", "device_paired", "device_revoked", "key_added", "policy_changed",
               "caps_changed", "revoke_started", "revoke_cancelled", "desktop_changed", "card_added")
RELEASE_FIELDS = ("number", "expiry", "name", "cvc")  # cvc: phone cards only
DECISIONS = ("approved", "denied", "timeout")
VALUE_KINDS = ("cvv", "password", "code", "address", "email")  # value_ask kinds; approval action "credential_fill"
VALUE_ONCE_S = 120          # a phone-typed value lives this long in helper RAM, one release
VALUE_OPEN_MAX = 5          # open value asks per device

# Every approval result (approval_create, pay_create, approval_respond) carries "id". That id is what a caller passes
# as approval_id to pair_code / revoke / resume / policy_set / desktop_set, and as payment_id to card_release.
# Gate actions: which approval each gated call needs (approved(X)).
GATES = {"pair_code": "pair_new_device", "revoke": "remove_phone", "resume": "resume_agent",
         "policy_set": "lower_approval_tiers", "desktop_set": "desktop_control_on", "card_release": "payment"}


def canon(obj: Any) -> str:
    """Canonical JSON (the tier-2 payload format, approvals.py:409): sorted keys, no spaces, UTF-8 kept."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def actions_sha256(actions: dict, unknown_tier: int | None = None) -> str:
    """policy_set lowering proof: approved(lower_approval_tiers) must carry params["diff_sha256"] == this, over the
    exact new actions (and unknown_tier if the call sets it)."""
    body = {"actions": {k: int(v) for k, v in actions.items()}}
    if unknown_tier is not None:
        body["unknown_tier"] = int(unknown_tier)
    return hashlib.sha256(canon(body).encode("utf-8")).hexdigest()


# ---------- methods: name -> (roles, {arg: (type, required)}) ----------

S, I, B, D, L, N = str, int, bool, dict, list, (int, float)
OWNER, ADMIN, WEB = "owner", "admin", "web"
_O, _A, _W = (OWNER, ADMIN), (ADMIN,), (WEB,)

METHODS: dict[str, tuple[tuple[str, ...], dict[str, tuple[Any, bool]]]] = {
    # -> {api, version, mode, owner, stopped}; raises "version" on an api mismatch
    "hello": (_O, {"api": (I, True)}),
    # -> {stopped, desktop_enabled, devices[{device_id,name,added,has_key}], policy, caps, cards[{last4,exp}],
    #     pending[{id,action,tier,summary,params,expires_at}], audit_ok, livekit_running,
    #     revoke_pending[{device_id,since,due}]}
    "status": (_O, {}),
    # long-poll -> {seq, events[{seq, kind, t, ...}], boot}; seq = the last seq the helper has (pass it back as
    # `after`); boot changes when the helper restarts (its events and seq start again: re-read status)
    "events": (_O, {"after": (I, True), "timeout_s": (N, False)}),
    # -> {url, token} for identity "relay" only. Never mints phone-*.
    "room_token": (_O, {}),
    "kick": (_O, {"identity": (S, True)}),                                     # -> {}
    # -> {url, code, fp, mode[, card_ok (admin only, SEC C1)]}. admin: ok. A phone with a key paired: needs approved(pair_new_device). A keyless phone
    # paired, or none now but one ever before: forbidden (`admin pair`). Only the very first pairing is open (review M1).
    "pair_code": (_O, {"approval_id": (S, False)}),
    # -> {revoked: true}. admin: now. Else needs approved(remove_phone); a keyless phone: forbidden (`admin revoke`).
    # No lost-phone timer (review M2); revoke_cancel is a no-op kept for old relays.
    "revoke": (_O, {"device_id": (S, True), "approval_id": (S, False)}),
    # admin only (`admin pair` after the person typed yes): an admin-code pairing is inert until this (review T1)
    "pair_confirm": (_A, {"device_id": (S, True)}),                            # -> {confirmed: true}
    "revoke_cancel": (_O, {"device_id": (S, True)}),                           # -> {}
    # -> {decision:"approved",by:"auto",id} | {decision:"denied",by:"policy"|"kill-switch",reason,id}
    #    | {id, tier, tier_name, payload, expires_at, decision:"pending"}
    "approval_create": (_O, {"action": (S, True), "params": (D, False), "summary": (S, False),
                             "timeout_s": (N, False)}),
    # via: "phone" (tier 2 needs sig + key_id) | "phone-tap" | "voice" (tier 1 only). deny: always accepted.
    # -> {id, decision, by}
    "approval_respond": (_O, {"id": (S, True), "decision": (S, True), "device_id": (S, False), "via": (S, False),
                              "sig": (S, False), "key_id": (S, False)}),
    "approval_close": (_O, {"id": (S, True), "decision": (S, True), "by": (S, False)}),   # -> {}
    # -> {id, action, tier, params, summary, payload, expires_at, decision, by, verified, decided_at, used}
    "approval_get": (_O, {"id": (S, True)}),
    "stop": (_O, {"why": (S, False)}),                                          # -> {stopped: true, denied: n}
    # owner: needs approved(resume_agent). admin (elevated / root peer, `handby admin resume`): no proof, audited
    # via=admin. There is no keyless owner resume.
    "resume": (_O, {"approval_id": (S, False)}),                                # -> {stopped: false}
    "policy_get": (_O, {}),                    # -> {v, unknown_tier, actions{name:tier}, floor{name:tier}, tiers}
    # raising only: ok. Any lowering: approved(lower_approval_tiers) with params.diff_sha256 == actions_sha256(...).
    # Changing a FLOOR-3 name or lowering unknown_tier: admin only.
    "policy_set": (_O, {"actions": (D, True), "unknown_tier": (I, False), "approval_id": (S, False)}),
    "desktop_set": (_O, {"enabled": (B, True), "approval_id": (S, False)}),
    # O-0170 option 2: install via the LocalSystem install service, after a Face ID yes bound to these params.
    # O-0224 (macOS, root LaunchDaemon): kind pkg | app | app_remove; app_remove has no url / sha256 / size
    "admin_install": (_O, {"package_id": (S, True), "url": (S, False), "sha256": (S, False), "name": (S, True),
                           "publisher": (S, True), "size": (S, False), "kind": (S, False), "version": (S, False),
                           "approval_id": (S, False)}),  # -> {started}; the result arrives as an event     # -> {enabled}
    # O-0222: run one PowerShell script as SYSTEM via the install service (its own off switch), after a Face ID yes
    # bound to this exact text + sha256 -> {started}; the result {ok, rc, stdout, stderr, truncated} is an event
    "admin_script": (_O, {"purpose": (S, True), "script": (S, True), "sha256": (S, True), "approval_id": (S, False)}),
    "caps_get": (_O, {}),                                         # -> {per_order: str|None, per_day: str|None}
    # lowering (incl. None -> a value): owner. Raising (incl. a value -> None): admin.
    "caps_set": (_O, {"per_order": ((S, type(None)), False), "per_day": ((S, type(None)), False)}),
    # like approval_create (action "payment"), plus a caps check -> {decision:"denied",by:"cap",reason}
    "pay_create": (_O, {"total": (S, True), "currency": (S, True), "merchant": (S, True), "card": (S, True),
                        "item": (S, True), "site": (S, False)}),
    "ledger": (_O, {}),                                                         # -> [rows]
    "receipt_attach": (_O, {"payment_id": (S, True), "path": (S, True)}),       # -> {}
    "card_add": (_O, {"number": (S, True), "exp": (S, True), "name": (S, True)}),   # -> {last4, exp}
    "card_remove": (_O, {"last4": (S, True)}),                                  # -> {}
    # -> {value, card, site}. Only after a pay_create approved by signature < CARD_WINDOW_S ago; each field once.
    "card_release": (_O, {"payment_id": (S, True), "field": (S, True)}),
    "audit_write": (_O, {"event": (S, True), "fields": (D, False)}),            # -> {seq}; stored with src "relay"
    "audit_tail": (_O, {"n": (I, False)}),                                      # -> [entries], newest last
    "audit_verify": (_O, {}),                                                   # -> {ok, bad_line}
    # review M4: always refused (forbidden). Kept in the table so an old client gets a clear error
    "import_keys": (_O, {"keys": (D, True)}),                                   # -> {imported: n}
    "admin_wipe": (_A, {"purge": (B, False)}),
    "phone_card_set": (_A, {"enabled": (B, True)}),        # O-0187 `admin phone-card on|off` -> {enabled}
    "admin_import": (_A, {"bundle": (D, True)}),                                # -> report dict
    # ---- phone-facing (role web; relay/helper/web.py maps HTTPS routes onto these) ----
    # POST /pair -> {device_id, secret, pc_name, identity}; bad/expired code -> forbidden
    "phone_pair": (_W, {"code": (S, True), "device_name": (S, False), "key_id": (S, False), "pub": (S, False)}),
    "phone_token": (_W, {"secret": (S, True)}),       # POST /token -> {serverUrl, participantToken}
    "phone_key": (_W, {"secret": (S, True), "key_id": (S, True), "pub": (S, True)}),  # POST /key -> {ok: true}
    "phone_stop": (_W, {"secret": (S, True)}),        # POST /stop -> {stopped: true}
    "phone_resume": (_W, {"secret": (S, True)}),      # POST /resume -> {stopped: false}
    "phone_forget": (_W, {"secret": (S, True)}),      # POST /forget -> {removed: true} (the caller only)
    # O-0187: POST /card_nonce -> {nonce, expires_at}; POST /card {nonce, number, exp, name, cvc} -> {last4, exp,
    # until}. Off / no helper / not pinned (Mac or Windows; Linux refused): not_found. One-time, helper memory only.
    "phone_card_nonce": (_W, {"secret": (S, True)}),
    "phone_card": (_W, {"secret": (S, True), "nonce": (S, True), "number": (S, True), "exp": (S, True),
                        "name": (S, True), "cvc": (S, True)}),
    # ---- phone value (PLAN-pay2): one secret typed on the phone for one site, RAM only, one release ----
    # -> {id, tier, tier_name, payload, expires_at, decision:"pending"}: a tier-2 approval, action credential_fill,
    # payload carries {kind, site}. kind in VALUE_KINDS. cvv needs payment_id: a payment approved by signature for the
    # same site, younger than CARD_WINDOW_S (else needs_approval). Same gate as the phone card (else not_found).
    # At most VALUE_OPEN_MAX open asks per device (else conflict).
    "value_ask": (_O, {"kind": (S, True), "site": (S, True), "payment_id": (S, False)}),
    # -> {kind, site, value: str} (cvv|password|code) or {kind, site, value: {fields}} (address|email), once.
    # Needs the approval signed AND the value posted; wiped after VALUE_ONCE_S, at Stop, at restart. Else needs_approval.
    "value_release": (_O, {"id": (S, True)}),
    # POST /value Bearer {id, key_id, sig, value, save?} -> {ok: true}. The sig is over the approval payload
    # (as approval_respond); a bad sig stores nothing; a repeat for the same id is refused. value is a string
    # (cvv|password|code) or an object (address|email); save (address|email only) writes profile.json.
    "phone_value": (_W, {"secret": (S, True), "id": (S, True), "key_id": (S, True), "sig": (S, True),
                         "value": ((S, D), True), "save": (B, False)}),
    # POST /profile Bearer -> {profile: {...saved fields}}. How the phone pre-fills the address sheet; the profile is
    # never in an approval payload. Written only through phone_value (role web), never by the owner role.
    "phone_profile_get": (_W, {"secret": (S, True)}),
}

# admin_import bundle (I5 builds it from the old ~/.handby; every key optional):
#   {"devices": [{device_id, device_name, paired_at, secret_hash}], "keys": {device_id: {key_id, pub, added}},
#    "policy": {unknown_tier, actions}, "stopped": bool, "caps": {per_order, per_day}, "ledger": [rows],
#    "desktop_enabled": bool, "audit_lines": [str], "open_key_slot": bool,
#    "tls": {"key_pem": str, "cert_pem": str}}   # the token-site cert moves into the data dir: same fp, no re-pair
# (No card data: saved cards arrive in step U via card_add.)
# report: {"devices": n, "keys": n, "ledger": n, "audit_lines": n, "key_slot_open": bool, "tls": bool}
# The core writes the cert as <data>/tls/cert.pem + key.pem (600); web.py serves the token site from there.

# Core config (the host passes it to Core; lk.py and the installer produce the values):
CORE_CFG_KEYS = {
    "owner": "owner OS user name or SID (shown in hello)",
    "mode": "service | daemon | inprocess",
    "pc_name": "shown to the phone at pairing",
    "pair_url": "https://<host>:<token_port>  (what the QR's u= holds)",
    "pair_mode": "lan | tailscale  (the QR's m=)",
    "cert_fp": "SHA-256 of the token-site cert (the QR's fp=)",
    "lk_api_key": "LiveKit API key (helper data only)",
    "lk_api_secret": "LiveKit API secret (helper data only)",
    "lk_relay_url": "ws://127.0.0.1:<port>  (what the relay joins)",
    "lk_phone_url": "ws(s)://<host>:<port>  (what the phone joins)",
    "livekit_running": "callable() -> bool, optional (lk.py's supervisor)",
}


def check_args(method: str, args: Any, role: str) -> dict:
    """The method's args, type-checked. Raises HelperError(unknown_method | forbidden | bad_request)."""
    if method not in METHODS:
        raise HelperError("unknown_method", method)
    roles, spec = METHODS[method]
    if not (role in roles or (role == ADMIN and OWNER in roles)):
        raise HelperError("forbidden", f"{method} needs role {'/'.join(roles)}")
    if not isinstance(args, dict):
        raise HelperError("bad_request", "args must be an object")
    extra = set(args) - set(spec)
    if extra:
        raise HelperError("bad_request", f"unknown args {sorted(extra)}")
    for name, (typ, required) in spec.items():
        if name not in args:
            if required:
                raise HelperError("bad_request", f"missing {name}")
            continue
        v = args[name]
        typs = typ if isinstance(typ, tuple) else (typ,)
        if not isinstance(v, typs) or (isinstance(v, bool) and B not in typs):  # True is an int: not here
            raise HelperError("bad_request", f"{name}: want {typ}")
    return args


# ---------- wire ----------

def encode(obj: dict) -> bytes:
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(line) > MAX_LINE:
        raise HelperError("bad_request", "message too large")
    return line


def decode(line: bytes) -> dict:
    if len(line) > MAX_LINE:
        raise HelperError("bad_request", "message too large")
    try:
        obj = json.loads(line)
    except ValueError as e:
        raise HelperError("bad_request", f"not JSON: {e}") from None
    if not isinstance(obj, dict):
        raise HelperError("bad_request", "not an object")
    return obj


def request(rid: int, method: str, args: dict | None = None) -> bytes:
    return encode({"v": API, "id": rid, "m": method, "a": args or {}})


def reply_ok(rid, result) -> bytes:
    return encode({"id": rid, "ok": True, "r": result})


def reply_err(rid, code: str, msg: str = "") -> bytes:
    return encode({"id": rid, "ok": False, "err": code if code in ERRORS else "internal", "msg": str(msg)[:500]})


def result_of(reply: dict):
    """A decoded reply -> its result, or raise HelperError."""
    if reply.get("ok"):
        return reply.get("r")
    raise HelperError(str(reply.get("err", "internal")), str(reply.get("msg", "")))


# ---------- the interface the relay codes against ----------

class Helper(Protocol):
    """HelperClient (socket/pipe), InProcess (Core in the relay) and tests/helper_stub.py all look like this.
    call() returns the method's result or raises HelperError. Thread-safe; `events` may block up to timeout_s."""

    def call(self, method: str, args: dict | None = None) -> Any: ...


class Dispatch(Protocol):
    """What the transport host calls on the core: role comes from the OS peer check (server.py) or is WEB (web.py)."""

    def dispatch(self, method: str, args: dict, role: str) -> Any: ...


# ---------- per-platform paths ----------

SERVICE_NAME = f"{APP_NAME}Helper"                 # Windows service; its SID is S-1-5-80-<SHA1(upper(name))>
LAUNCHD_LABEL = f"local.{APP_SLUG}.helper"         # macOS LaunchDaemon
DAEMON_USER = f"_{APP_SLUG}"                       # macOS hidden user + group
MODE_FILE = "helper.json"                          # in the user's home: {"mode", "addr", "server_sid"}

# Host argv (I2). Not -I (it implies -P, and -m would not find relay); the code dirs are admin/root-owned instead.
#   <python> -E -s -m relay.helper [--service] [--data DIR]          --data defaults to paths()["data"]
#   Windows binPath: "C:\Program Files\Handby\helper\python\python.exe" -E -s -m relay.helper --service
#   macOS ProgramArguments: [/Library/Frameworks/Python.framework/Versions/3.13/bin/python3, -E, -s, -m, relay.helper]
#         WorkingDirectory: /Library/Application Support/Handby/helper
# paths()["code"] / host.json (HOST_FILE; NOT in the data dir), written by the installer, admin-only write:
#   {owner, owner_sid, owner_uid, addr, service_name, server_sid, network: {mode, host}, token_port, livekit_port,
#    public_livekit_url | null, livekit_exe, pc_name}
# Client (relay/helper/client.py, I2):
#   HelperClient(addr: str, server_sid: str | None = None, timeout: float = 30, connect_wait: float = 60)
#     .call(method, args) -> result, or raises HelperError. Implements Helper. The role comes from the OS peer
#     (an elevated Administrators token / root -> admin). server_sid: Windows squat check; None on macOS.
# __main__ adds <code>/site (the pinned deps) to sys.path itself.
#   client.connect(home, cfg=None) -> Helper   HelperClient or InProcess, from read_mode(home)
# Locking: the server holds ONE global lock around Core.dispatch, EXCEPT "events" (a 25 s long-poll), so Core makes
#   events thread-safe itself (a Condition) and never needs the server lock for it.
HOST_FILE = "host.json"


def _win_folders() -> tuple[str, str]:
    r"""(Program Files, ProgramData) from the shell's known folders, never from %ProgramFiles% / %ProgramData%:
    the user (the agent) can set those through HKCU\Environment or the launcher's env, and an elevated tool that
    trusted them would read the agent's host.json or purge the agent's folder (review round 3, T3)."""
    if sys.platform == "win32":
        try:
            import ctypes
            import uuid
            from ctypes import wintypes

            def known(guid: str) -> str:
                g = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(guid).bytes_le)
                out = wintypes.LPWSTR()
                if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) != 0:
                    raise OSError("SHGetKnownFolderPath")
                try:
                    return out.value
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(out)
            return (known("905e63b6-c1bf-494e-b29c-65b732d3d21a"),   # FOLDERID_ProgramFiles
                    known("62ab5d82-fdc1-4dc3-a9dd-070d1d495d97"))   # FOLDERID_ProgramData
        except (OSError, AttributeError, ValueError):
            pass
    return r"C:\Program Files", r"C:\ProgramData"


def paths(platform: str = sys.platform) -> dict:
    """code: admin/root-only code dir; data: helper-only data dir; backup: migration backups (admin/root only, NOT
    in the data dir; I5 keeps the last 3); addr: socket path or pipe name."""
    if platform == "win32":
        pf, pd = _win_folders()
        return {"code": Path(pf) / APP_NAME / "helper", "data": Path(pd) / APP_NAME / "helper",
                "backup": Path(pd) / APP_NAME / "backup", "addr": rf"\\.\pipe\{APP_SLUG}-helper"}
    if platform == "darwin":
        base = PurePosixPath("/Library/Application Support") / APP_NAME
        return {"code": base / "helper", "data": PurePosixPath("/var/db") / APP_SLUG,
                "backup": PurePosixPath("/var/db") / f"{APP_SLUG}-backup",  # root 700
                "addr": str(base / "run" / "helper.sock")}
    return {"code": Path(), "data": Path(), "backup": Path(), "addr": ""}  # Linux: in-process only


def inprocess_data(home: Path) -> Path:
    """In-process mode (no helper.json): same Core, data in the user's home. Not isolated."""
    return Path(home) / "helper"


def read_mode(home: Path) -> dict:
    """{"mode": "service"|"daemon", "addr", "server_sid"} from <home>/helper.json, or {"mode": "inprocess"}."""
    try:
        d = json.loads((Path(home) / MODE_FILE).read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("mode") in ("service", "daemon"):
            return d
    except (OSError, ValueError):
        pass
    return {"mode": "inprocess"}
