"""The install service (Windows: LocalSystem `HandbyInstaller`; O-0170 option 2, owner decision 27 Nov). The ONE privileged step.

It trusts nothing the helper (or the agent behind it) sends except bytes it re-checks itself:
- the phone's tier-2 signature over the exact payload string, with a phone key that is BOTH in the helper's state
  and pinned in this service's own admin-only dir (phones.json, written only by the elevated `handby admin pair`,
  one confirmed phone at a time; --admin-install pins none, D1). A helper that rewrites its own state.json can't add
  a key (O-0186 A1);
- the payload must be action admin_install (no duplicate keys), with params == the request params exactly, its
  summary (the Face ID card text) == summary(params), unexpired and no more than MAX_AGE_S from expiry, and its id
  unused (the used-set is persisted BEFORE the install runs; one request at a time);
- the download goes into a fresh per-request dir this service makes (SYSTEM-only), opened "xb"; the COPY is hashed
  and sized, a mismatch deletes it (O-0186 A2/A5);
- msi: the copy's Authenticode signature must be valid and its signer must be the signed publisher (A3);
- winget: the manifest's one installer URL + SHA-256 and its Publisher for that exact id + version must be the
  signed ones (A3/A6);
- a fixed argv per kind (no shell, absolute system paths), then an audit line (also on every failure, A7).
O-0222 admin_script (its own switch, off by default): the same signature / pin / single-use checks over the exact
script text and its SHA-256, refused while the helper is stopped or the switch file (written only by the elevated
installer) is missing; the text runs once from a fresh file in a SYSTEM-only dir, time-limited, output capped.
macOS (O-0224, a root LaunchDaemon; the same checks, then relay/helper/elevate_mac.py): kind pkg / app / app_remove,
publisher written as Apple writes it, "Name (TEAMID)", so the Team ID is part of what the phone signed.
SECURITY: this makes Handby an elevation service. A forged/replayed/swapped request = admin for the agent."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

MSIEXEC = r"C:\Windows\System32\msiexec.exe"
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
PIN_FILE = "phones.json"  # {device_id: sha256 hex of the phone's public key}, in the service's admin-only dir
MAX_AGE_S = 600  # the signed payload is good for at most 10 min (the helper caps approvals at 600 s too)
MAX_SIZE = 500 * 1024 * 1024
KEYS = {"msi": {"kind", "package_id", "name", "publisher", "url", "sha256", "size"},
        "winget": {"kind", "package_id", "version", "name", "publisher", "url", "sha256", "size"},
        # macOS: pkg = a Developer ID Installer .pkg; app = a .dmg / .zip holding one .app (package_id = its bundle
        # id); app_remove = delete that bundle from /Applications (nothing downloaded)
        "pkg": {"kind", "package_id", "name", "publisher", "url", "sha256", "size"},
        "app": {"kind", "package_id", "name", "publisher", "url", "sha256", "size"},
        "app_remove": {"kind", "package_id", "name", "publisher"}}
MAC_KINDS = ("pkg", "app", "app_remove")
TEAM_PUB_RE = re.compile(r"^.+ \(([A-Z0-9]{10})\)$")  # "Example Corp (AB12CD34EF)": Apple's own "Name (TEAMID)"
PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:\d{1,5})?/[A-Za-z0-9._~%/+-]*$")
TEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,&()+'_-]{0,79}$")  # what the phone shows: plain and short
VER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")
# O-0222 admin_script: what the phone shows must be what runs. Printable ASCII + newline / tab only: no bidi or
# zero-width tricks, no homoglyphs, no tab / CR (the CLI turns CRLF into LF before hashing). PLAN-REVIEW edit 12.
SCRIPT_KEYS = {"purpose", "script", "sha256"}
MAX_SCRIPT = 4000          # characters (= bytes, ASCII): the policy cap
SCRIPT_RE = re.compile(r"[\x20-\x7e\n]+")      # used with fullmatch: "$" would let a trailing newline in
PURPOSE_RE = re.compile(r"[\x20-\x7e]{1,120}")
SCRIPTS_ON = "scripts_on"  # in the service's admin-only dir; only the elevated installer writes it (--admin-scripts)
SCRIPT_TIMEOUT_S = 600
MAX_OUT = 8000             # characters kept of stdout and of stderr each (16 KB in all; lengths are audited)
# A warning on the card, NOT a filter: obfuscation can dodge any list (docs/approvals.md says so).
# Security review L1: it also flags running or importing a file, and user-writable places (the text the person reads
# is then not all that runs: whoever can write that file decides the rest).
HIDING_RE = re.compile(r"(?i)(-e(nc|ncodedcommand)?\b|\biex\b|invoke-expression|frombase64string|downloadstring"
                       r"|downloadfile|invoke-webrequest|\biwr\b|start-bitstransfer|net\.webclient"
                       r"|(^|[\s;({|])&\s*\S"                    # the call operator: & <path> / & $x
                       r"|(^|[\s;({|])\.\s+['\"$\w\\/.~]"       # dot-sourcing: . <path>
                       r"|import-module\s+\S*[\\/]|start-process|\$env:(temp|tmp|userprofile|appdata|localappdata|public)"
                       r"|\buserprofile\b|c:\\users\\|c:\\programdata\\)")


class Refused(Exception):
    pass


def validate(params: dict) -> dict:
    p = dict(params or {})
    if p.get("kind") not in KEYS or set(p) != KEYS[p["kind"]]:
        raise Refused(f"params must be exactly {sorted(KEYS.get(p.get('kind'), KEYS['msi']))}")
    if not all(isinstance(v, str) for v in p.values()):
        raise Refused("params are strings")
    if not PKG_RE.match(p["package_id"]) or ("url" in p and (not URL_RE.match(p["url"]) or not SHA_RE.match(p["sha256"]))):
        raise Refused("bad package_id / url (https only) / sha256 (64 lowercase hex)")
    if not TEXT_RE.match(p["name"]) or not TEXT_RE.match(p["publisher"]):
        raise Refused("name / publisher: plain text, 80 characters at most")
    if "size" in p and (not p["size"].isdigit() or not 0 < int(p["size"]) <= MAX_SIZE):
        raise Refused("size: the installer's size in bytes")
    if p["kind"] in MAC_KINDS and not TEAM_PUB_RE.match(p["publisher"]):
        raise Refused("publisher: as Apple writes it, Name (TEAMID), e.g. Example Corp (AB12CD34EF)")
    if p["kind"] == "app" and not p["url"].lower().endswith((".dmg", ".zip")):
        raise Refused("an app comes as a .dmg or .zip download")
    if "version" in p and not VER_RE.match(p["version"]):
        raise Refused("bad version")
    return p


def summary(p: dict) -> str:
    """The Face ID card / CLI text, derived ONLY from the signed params (never agent text). The source shows the host
    AND the first two path segments (github.com/<owner>/<repo>/...): the host alone hides whose repo it is (A3)."""
    from urllib.parse import urlsplit
    if p["kind"] == "app_remove":
        return f"Remove the app {p['name']} ({p['package_id']}) by {p['publisher']} from Applications, as administrator"
    u = urlsplit(p["url"])
    segs = [s for s in u.path.split("/") if s]
    where = "/".join([u.netloc] + segs[:2]) + ("/..." if len(segs) > 2 else "")
    ver = f" {p['version']}" if p.get("version") else ""
    if p["kind"] == "app":  # the bundle id is what the install checks; the name is only what the agent wrote
        ver = f" ({p['package_id']}) into Applications"
    return (f"Install {p['name']}{ver} by {p['publisher']} as administrator: from {where}, "
            f"{int(p['size']) / 1e6:.1f} MB, SHA-256 {p['sha256'][:12]}")


def script_sha256(script: str) -> str:
    return hashlib.sha256(script.encode("ascii")).hexdigest()


def validate_script(params: dict) -> dict:
    p = dict(params or {})
    if set(p) != SCRIPT_KEYS or not all(isinstance(v, str) for v in p.values()):
        raise Refused(f"params must be exactly {sorted(SCRIPT_KEYS)} (strings)")
    if not PURPOSE_RE.fullmatch(p["purpose"]) or not p["purpose"].strip():
        raise Refused("purpose: one line of plain text, 120 characters at most")
    if len(p["script"]) > MAX_SCRIPT:
        raise Refused(f"script: {MAX_SCRIPT} characters at most (the phone must show all of it)")
    if not SCRIPT_RE.fullmatch(p["script"]) or not p["script"].strip():
        raise Refused("script: printable ASCII (0x20-0x7E) and newlines only (no tabs)")
    if not SHA_RE.match(p["sha256"]) or p["sha256"] != script_sha256(p["script"]):
        raise Refused("sha256 is not the SHA-256 of this script")
    return p


def script_summary(p: dict) -> str:
    """The Face ID card text: only the hash and line count (never agent text; the purpose and the whole script are
    shown below it as signed params). PLAN-REVIEW edits 11 + 12."""
    lines = p["script"].count("\n") + 1
    warn = ("\nWARNING: it downloads, decodes or evaluates code, or runs files others can change, so the text below"
            " may not be all it runs."
            if HIDING_RE.search(p["script"]) else "")
    return (f"Runs as SYSTEM: full control of this PC, for good (it could even approve its own requests later). "
            f"PowerShell, {lines} lines, SHA-256 {p['sha256'][:16]}. Read the whole script before you approve.{warn}")


CHECKS = {"admin_install": (validate, summary, "install"), "admin_script": (validate_script, script_summary, "script")}
ADMIN_ACTIONS = tuple(CHECKS)  # PLAN-REVIEW edit 7: the one list the helper, its API and this service share


def approve_word(action: str) -> str:
    """PLAN-REVIEW edit 8: a script yes is signed over "\napprove-script", which only the app that shows the whole
    script (scrolled to the end) signs. An old app's "\napprove" over a clipped card is refused."""
    return "approve-script" if action == "admin_script" else "approve"


def _no_dupes(pairs):
    """json object_pairs_hook: Python keeps the LAST duplicate key, another parser (the phone) may show the first."""
    out = {}
    for k, v in pairs:
        if k in out:
            raise Refused(f"duplicate key {k!r} in the signed payload")
        out[k] = v
    return out


def key_sha256(pub_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(pub_b64, validate=True)).hexdigest()


def pinnable(devices: list[dict]) -> list[dict]:
    """The confirmed phones with a current (not migrated) Face ID key, from the helper's `status`."""
    return [d for d in devices if d.get("confirmed") and d.get("has_key") and not d.get("key_migrated")
            and SHA_RE.match(d.get("key_sha256") or "")]


def read_pins(dir: Path) -> dict:
    try:
        pins = json.loads((Path(dir) / PIN_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return pins if isinstance(pins, dict) else {}


def _write_pins(dir: Path, pins: dict) -> dict:
    """Always a new file put in place, never an old one rewritten."""
    tmp = Path(dir) / f"{PIN_FILE}.new"
    tmp.unlink(missing_ok=True)
    with open(tmp, "x", encoding="utf-8") as f:
        json.dump(pins, f, sort_keys=True)
    os.replace(tmp, Path(dir) / PIN_FILE)
    return pins


def pin_phone(dir: Path, devices: list[dict], device_id: str, key_fp: str) -> dict:
    """`handby admin pair`: add ONLY the phone the person just confirmed, and only if its key is still the one whose
    fingerprint was shown (hb-review-2 B1). Every other pin stays; nothing else the helper lists is added."""
    d = next((x for x in pinnable(devices) if x["device_id"] == device_id), None)
    if not d or not key_fp or d["key_sha256"][:16] != key_fp:
        raise Refused("this phone's key is not the one shown when you confirmed it")
    return _write_pins(dir, {**read_pins(dir), device_id: d["key_sha256"]})


def unpin_phone(dir: Path, device_id: str) -> dict:
    """`handby admin revoke`: the install service stops trusting that phone too."""
    pins = read_pins(dir)
    pins.pop(device_id, None)
    return _write_pins(dir, pins)


def authenticode_signer(path: Path) -> str:
    """The signer's simple name (CN) of a VALID Authenticode signature on `path`, "" if unsigned or invalid. The path
    goes in through the environment, never into the command text."""
    cmd = ("$s = Get-AuthenticodeSignature -LiteralPath $env:HB_SIGNED_FILE; "
           "if ($s.Status -eq 'Valid') { $s.SignerCertificate.GetNameInfo(0, $false) }")
    r = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", cmd], shell=False, timeout=120,
                       capture_output=True, text=True, errors="replace", env={**os.environ, "HB_SIGNED_FILE": str(path)})
    return r.stdout.strip() if r.returncode == 0 else ""


def verify(req: dict, devices: dict, used: set, now: float, verifier, pins: dict) -> dict:
    """req = {payload, sig, device_id, params[, action]}. pins = this service's own {device_id: key sha256}. Returns
    the validated params; raises Refused. Does NOT mark used."""
    action = req.get("action") or "admin_install"
    if action not in CHECKS:
        raise Refused(f"unknown action {str(action)[:40]!r}")
    check, card, noun = CHECKS[action]
    params = check(req.get("params") or {})
    payload = req.get("payload")
    try:
        body = json.loads(payload, object_pairs_hook=_no_dupes)
    except (TypeError, ValueError):
        raise Refused("payload is not JSON") from None
    if not isinstance(body, dict):
        raise Refused("payload is not a JSON object")
    if body.get("action") != action or body.get("params") != params or int(body.get("tier", 0)) < 2:
        raise Refused(f"the signed payload is not this {noun}")  # param-swapped / other action
    if body.get("summary") != card(params):
        raise Refused(f"the phone was not shown this {noun}")  # the card text is part of what was signed
    exp = body.get("expires_at")
    if not isinstance(exp, (int, float)) or now > exp or exp - now > MAX_AGE_S:
        raise Refused("expired (or not short-lived)")
    if not isinstance(body.get("id"), str) or body["id"] in used:
        raise Refused("already used")  # replay
    d = devices.get(req.get("device_id") or "")
    key = (d or {}).get("key")
    if not d or d.get("confirmed") is False or not key or key.get("migrated"):
        raise Refused("no trusted Face ID key for this phone")
    try:
        pinned = pins.get(req.get("device_id")) == key_sha256(key["pub"])
    except (TypeError, ValueError):
        pinned = False
    if not pinned:  # A1: the helper's state alone is not enough; the key must be the one an elevated step pinned
        raise Refused("this phone's key is not enrolled with the install service: run "
                      "`handby admin pair` at the PC")
    try:
        ok = verifier.verify(base64.b64decode(key["pub"]), f"{payload}\n{approve_word(action)}".encode("utf-8"),
                             base64.b64decode(req.get("sig") or "", validate=True))
    except Exception:
        ok = False
    if not ok:
        raise Refused("bad signature")  # forged
    return params


def command(p: dict, path: Path, winget: str) -> list[str]:
    """The fixed silent install argv per kind (absolute system binary, no shell)."""
    if p["kind"] == "msi":  # fixed path, never from an environment variable the agent could set
        return [MSIEXEC, "/i", str(path), "/qn", "/norestart"]
    if p["kind"] == "winget":  # winget re-checks the same installer hash from the same manifest version
        return [winget, "install", "--id", p["package_id"], "--version", p["version"], "--exact", "--silent",
                "--scope", "machine", "--source", "winget", "--disable-interactivity",
                "--accept-package-agreements", "--accept-source-agreements"]
    raise Refused(f"no installer for kind {p['kind']!r}")


def manifest_matches(show_out: str, p: dict) -> bool:
    """`winget show --id X --version V --exact --scope machine`: exactly one top-level Publisher line equal to the
    signed publisher, and exactly one `Installer:` block holding exactly one Url + SHA256, the signed ones. Lines
    anywhere else (release notes, ...) never count (A6)."""
    lines = show_out.splitlines()
    pubs = [ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Publisher:")]
    starts = [i for i, ln in enumerate(lines) if ln.rstrip() == "Installer:"]
    if pubs != [p["publisher"]] or len(starts) != 1:
        return False
    block = []
    for ln in lines[starts[0] + 1:]:
        if ln.strip() and not ln[0].isspace():
            break
        block.append(ln)
    urls = [m.group(1) for ln in block if (m := re.match(r"^\s+Installer Url:\s*(\S+)\s*$", ln))]
    shas = [m.group(1).lower() for ln in block if (m := re.match(r"^\s+Installer SHA256:\s*([0-9a-fA-F]{64})\s*$", ln))]
    return urls == [p["url"]] and shas == [p["sha256"]]


class Installer:
    """dir: the service's admin-only dir (SYSTEM + Administrators only, made fresh by the elevated installer).
    helper_state: the helper's state.json. query(argv) -> stdout (winget show). winget: winget.exe's absolute path,
    found at service start. signer(path) -> the valid Authenticode signer's name, or ""."""

    def __init__(self, dir: Path, helper_state: Path, verifier, fetch, run, clock=time.time, query=None,
                 winget: str = "", signer=authenticode_signer, probe=None, run_script=None):
        self.dir, self.helper_state, self.verifier = Path(dir), Path(helper_state), verifier
        self.fetch, self.run, self.clock, self.query, self.winget = fetch, run, clock, query, winget
        self.signer, self.probe = signer, probe  # probe(argv) -> (rc, stdout + stderr): the macOS checks
        self.run_script = run_script  # (argv, cwd, timeout, stopped) -> (rc, out, err): O-0222 admin_script
        self.used_file, self.audit_file = self.dir / "used.json", self.dir / "audit.jsonl"
        self._lock = threading.Lock()  # A4: one request at a time, so used check -> write can't interleave

    def _used(self) -> set:
        try:
            return set(json.loads(self.used_file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return set()

    def _pins(self) -> dict:
        return read_pins(self.dir)

    def _audit(self, **kw) -> None:
        with open(self.audit_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": int(self.clock()), **kw}, sort_keys=True) + "\n")

    def handle(self, req: dict) -> dict:
        with self._lock:  # ponytail: one install at a time is fine on one PC
            return self._handle(req)

    def _handle(self, req: dict) -> dict:
        if req.get("action") == "admin_script":
            return self._script(req)
        used = self._used()
        devices = json.loads(self.helper_state.read_text(encoding="utf-8")).get("devices", {})
        try:
            p = verify(req, devices, used, self.clock(), self.verifier, self._pins())
        except Refused as e:
            self._audit(event="install_refused", why=str(e),
                        package_id=str((req.get("params") or {}).get("package_id"))[:100])
            raise
        rid = json.loads(req["payload"])["id"]
        self.used_file.write_text(json.dumps(sorted(used | {rid})), encoding="utf-8")  # spent BEFORE anything runs
        work = Path(tempfile.mkdtemp(prefix="dl-", dir=self.dir))  # A2/A5: new per request; 0o700 = SYSTEM-only
        try:
            ext = p["url"].lower().rsplit(".", 1)[1] if p["kind"] == "app" else p["kind"]  # .dmg / .zip: tools go by name
            rc = self._install(p, work / f"{p['package_id']}.{ext}")
        except Refused as e:
            self._audit(event="install_refused", why=str(e), package_id=p["package_id"], approval=rid)
            raise
        except Exception as e:  # A7: a spent approval always leaves an audit line
            self._audit(event="install_failed", why=type(e).__name__, package_id=p["package_id"], approval=rid)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self._audit(event="installed" if rc == 0 else "install_failed", package_id=p["package_id"], url=p.get("url"),
                    sha256=p.get("sha256"), kind=p["kind"], approval=rid, device=req["device_id"], rc=rc)
        return {"package_id": p["package_id"], "rc": rc}

    def _install(self, p: dict, dest: Path) -> int:
        if p["kind"] in MAC_KINDS:
            from relay.helper import elevate_mac
            if self.probe is None:
                raise Refused("the macOS checks are not available to the install service")
            if p["kind"] == "app_remove":  # nothing to download
                return elevate_mac.remove_app(p, dest.parent, self.probe)
        self.fetch(p["url"], dest)
        data = dest.read_bytes()
        got = hashlib.sha256(data).hexdigest()
        if got != p["sha256"] or len(data) != int(p["size"]):
            raise Refused(f"hash or size mismatch (got {got}, {len(data)} bytes)")
        if p["kind"] == "msi":
            who = self.signer(dest)
            if not who:
                raise Refused("the MSI has no valid Authenticode signature")
            if who != p["publisher"]:
                raise Refused(f"the MSI is signed by {who!r}, not by {p['publisher']!r}")
        if p["kind"] == "winget":
            if not self.winget or self.query is None:
                raise Refused("winget is not available to the install service")
            show = [self.winget, "show", "--id", p["package_id"], "--version", p["version"], "--exact",
                    "--scope", "machine", "--source", "winget", "--disable-interactivity", "--accept-source-agreements"]
            if not manifest_matches(self.query(show), p):
                raise Refused("the winget manifest's publisher / installer URL / SHA-256 is not the approved one")
        if p["kind"] == "pkg":
            elevate_mac.check_pkg(p, dest, self.probe)
            return self.run([elevate_mac.INSTALLER, "-pkg", str(dest), "-target", "/"])
        if p["kind"] == "app":
            return elevate_mac.install_app(p, dest, dest.parent, self.probe)
        return self.run(command(p, dest, self.winget))

    def _stopped(self) -> bool:
        """PLAN-REVIEW edit 9: polled while a script runs; Stop in the helper (or an unreadable state) kills it."""
        try:
            return json.loads(self.helper_state.read_text(encoding="utf-8")).get("stopped") is not False
        except (OSError, ValueError):
            return True

    def _script(self, req: dict) -> dict:
        """O-0222: one approved PowerShell script, once, as SYSTEM. Every refusal leaves an audit line."""
        sha = str((req.get("params") or {}).get("sha256"))[:64]
        try:
            if not (self.dir / SCRIPTS_ON).is_file():
                raise Refused("admin scripts are off on this PC (installer -AdminScripts turns them on)")
            st = json.loads(self.helper_state.read_text(encoding="utf-8"))
            if st.get("stopped") is not False:  # Stop on (or a state without the flag): nothing runs
                raise Refused("stopped: resume first")
            if self.run_script is None:
                raise Refused("this install service can't run scripts")
            used = self._used()
            p = verify(req, st.get("devices", {}), used, self.clock(), self.verifier, self._pins())
        except Refused as e:
            self._audit(event="script_refused", why=str(e), sha256=sha)
            raise
        rid = json.loads(req["payload"])["id"]
        self.used_file.write_text(json.dumps(sorted(used | {rid})), encoding="utf-8")  # spent BEFORE anything runs
        work = Path(tempfile.mkdtemp(prefix="ps-", dir=self.dir))  # fresh, inside the SYSTEM + Administrators dir
        base = {"sha256": p["sha256"], "approval": rid, "device": req["device_id"], "purpose": p["purpose"],
                "script": p["script"]}  # edit 13: the text lives in this admin-only audit, not the helper's
        try:
            path = work / "script.ps1"
            with open(path, "xb") as f:
                f.write(p["script"].encode("ascii"))
            if hashlib.sha256(path.read_bytes()).hexdigest() != p["sha256"]:  # what runs is what was signed
                raise Refused("the script file is not the approved text")
            rc, out, err = self.run_script(script_command(path), work, SCRIPT_TIMEOUT_S, self._stopped)
        except Refused as e:
            self._audit(event="script_refused", why=str(e), **base)
            raise
        except Exception as e:  # A7: a spent approval always leaves an audit line
            self._audit(event="script_failed", why=type(e).__name__, **base)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        out, err = out or "", err or ""
        self._audit(event="script_ran" if rc == 0 else "script_failed", rc=rc, out_len=len(out), err_len=len(err),
                    **base)
        return {"sha256": p["sha256"], "rc": rc, "stdout": out[:MAX_OUT], "stderr": err[:MAX_OUT],
                "truncated": len(out) > MAX_OUT or len(err) > MAX_OUT}


def script_command(path: Path) -> list[str]:
    """The fixed argv: absolute powershell.exe, no profile, no prompts, the one file. No shell."""
    return [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)]
