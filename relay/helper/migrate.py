"""P6 migration (plan §4): move an existing install's safety state out of the user's ~/.<slug> into the helper.

Two halves, because each can read something the other can't:

  admin step (elevated / root, from install_win.py or install_mac.py), after the helper answers `hello`:
      migrate(home, helper, backup_root)
    stop is the caller's job (the user's `up` must not write during the move). It backs up the moved files into
    `backup_root` (admin-only: the backup holds the old LiveKit secret), builds the admin_import bundle with the
    stricter-of rules below, calls admin_import, and only then deletes the moved files from the home and the
    LiveKit key + secret from .env.livekit. Idempotent: <backup_root>/migrated.json records what was done.
  user step (`<slug> migrate-user`, as the user, because only the user can read their keychain / Credential
  Manager):
      migrate_user(home, helper)
    sends the saved cards (card_add), then clears the OS store and the keyring cards. No phone keys (review M4:
    the import_keys slot let the agent register its own key): a phone whose key the admin step could not trust
    pairs again at the computer (`admin pair`).

Stricter-of rules (today's logic in relay/approvals.py, no Approvals() object: its constructor writes):
  keys     the OS-store copy; else the file only if it matches the OS-store baseline; else none (pair again)
  policy   per action the higher tier of the OS-store copy and the file (an outside edit can raise, never lower)
  stopped  the file OR the OS store says so, OR a phone is paired but the saved state is missing
  desktop  on only if the OS store says so (desktop.json is a copy for people)
  devices, caps, ledger, audit: as they are.

Rollback (`<slug> helper rollback`, elevated): the installer removes the service, then rollback(home, backup_root)
copies the newest backup back and removes helper.json; rollback_user(home) re-seeds the OS store from those files
so the previous release starts from a consistent state (not fail-closed Stopped).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

from relay.helper_api import API, MODE_FILE

# What moves out of the home (plan §4 step 2). cards.json stays until migrate_user (it lists the keyring cards).
MOVED = ("devices.json", "approval_keys.json", "approvals.json", "stopped", "buy.json", "buys.json", "desktop.json",
         "audit.log", "state_hashes.json", "state.json")
BACKED_UP = MOVED + ("cards.json", ".env.livekit", "tls/key.pem", "tls/cert.pem")
LK_SECRETS = ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
KEEP_BACKUPS = 3
DONE_FILE = "migrated.json"


# ---------- review M3: root/admin touching the user's home never follows a link the agent planted ----------

def _linky(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)  # 0x400: reparse point


def _home_ok(home: Path, p: Path) -> bool:
    """No symlink / junction anywhere from the home down to p (the home itself included)."""
    home, p = Path(home), Path(p)
    q = p
    while True:
        if _linky(q):
            return False
        if q == home or q.parent == q:
            return q == home
        q = q.parent


POSIX_FD = os.name == "posix" and os.open in os.supports_dir_fd


def _parts(home: Path, p: Path) -> list[str]:
    rel = Path(p).relative_to(Path(home))
    if any(x in ("", ".", "..") for x in rel.parts):
        raise RuntimeError(f"{p}: not a plain path under {home}")
    return list(rel.parts)


def _open_dir(home: Path, parts: list[str]) -> int:
    """review R4 (POSIX): open the home, then each folder below it, relative to the one before, never following a
    link. A folder the agent swaps for a link after we checked it can't redirect us: we hold the real fd."""
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in parts:
            nxt = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_home_file(home: Path, p: Path, flags: int = os.O_RDONLY) -> int | None:
    """An fd for a plain file under the home, opened without following any link (None: missing). Raises on a link
    or a non-regular file. POSIX: by dir_fd; Windows: lstat checks + the same-inode test (junction race remains)."""
    p = Path(p)
    if POSIX_FD:
        parts = _parts(home, p)
        try:
            d = _open_dir(home, parts[:-1])
        except FileNotFoundError:
            return None
        except OSError as e:
            raise RuntimeError(f"{p}: a folder on the way is a link or unreadable ({e}): refusing") from None
        try:
            try:
                fd = os.open(parts[-1], flags | os.O_NOFOLLOW, dir_fd=d)
            except FileNotFoundError:
                return None
            except OSError as e:
                raise RuntimeError(f"{p} is a link or unreadable ({e}): refusing") from None
        finally:
            os.close(d)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise RuntimeError(f"{p} is not a plain file: refusing")
        return fd
    if not p.exists() and not _linky(p):
        return None
    if not _home_ok(home, p):
        raise RuntimeError(f"{p} is (or is under) a link: refusing")
    if not stat.S_ISREG(os.lstat(p).st_mode):
        raise RuntimeError(f"{p} is not a plain file: refusing")
    try:
        fd = os.open(p, flags | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    st, lst = os.fstat(fd), os.lstat(p)
    if not stat.S_ISREG(st.st_mode) or (st.st_ino, st.st_dev) != (lst.st_ino, lst.st_dev):
        os.close(fd)
        raise RuntimeError(f"{p} changed while opened: refusing")
    return fd


def read_home(home: Path, p: Path) -> bytes | None:
    """A regular file under the home, read without following links. None: missing; a planted link is refused."""
    fd = open_home_file(home, p)
    if fd is None:
        return None
    try:
        out = b""
        while chunk := os.read(fd, 1 << 20):
            out += chunk
        return out
    finally:
        os.close(fd)


def write_home(home: Path, p: Path, data: bytes) -> None:
    """Replace (never follow) a file under the home: whatever is there goes, a new 600 file is created exclusively."""
    p = Path(p)
    if POSIX_FD:
        parts = _parts(home, p)
        d = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in parts[:-1]:  # make missing folders as we go, each one opened without following
                try:
                    os.mkdir(name, 0o700, dir_fd=d)
                except FileExistsError:
                    pass
                nxt = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=d)
                os.close(d)
                d = nxt
            try:
                os.unlink(parts[-1], dir_fd=d)  # a planted link: only the link goes
            except FileNotFoundError:
                pass
            fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
        finally:
            os.close(d)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        if not _home_ok(home, p.parent):
            raise RuntimeError(f"{p.parent} is (or is under) a link: refusing to write there as admin")
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def unlink_home(home: Path, p: Path) -> None:
    """Remove a file under the home without following a link on the way (POSIX: by dir_fd)."""
    p = Path(p)
    if POSIX_FD:
        parts = _parts(home, p)
        try:
            d = _open_dir(home, parts[:-1])
        except OSError:
            return
        try:
            os.unlink(parts[-1], dir_fd=d)
        except FileNotFoundError:
            pass
        finally:
            os.close(d)
    elif _home_ok(home, p.parent):
        p.unlink(missing_ok=True)


def _hjson(home: Path, rel: str):
    try:
        b = read_home(home, Path(home) / rel)
        return json.loads(b) if b is not None else None
    except ValueError:
        return None


def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _sha(p: Path) -> str:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""


def _store(home: Path, store=None):
    if store is not None:
        return store
    from relay.approvals import StateStore
    return StateStore(home)


def _store_json(store, key: str):
    try:
        return json.loads(store.get(key) or "null")
    except (ValueError, TypeError):
        return None


# ---------- admin step ----------

def build_bundle(home: Path, store=None) -> tuple[dict, list[str]]:
    """The admin_import bundle from the old layout, and plain-words notes for the person (what they must redo)."""
    from relay.approvals import UNKNOWN_TIER, load_policy, tier_of
    home, store = Path(home), _store(home, store)
    notes: list[str] = []
    b: dict = {}

    devs = _hjson(home, "devices.json")
    b["devices"] = [d for d in (devs or {}).get("devices", []) if isinstance(d, dict) and d.get("device_id")]
    paired = bool(b["devices"]) or (home / "approval_keys.json").exists()
    base = _store_json(store, "baseline")
    state_missing = paired and not isinstance(base, dict)

    keys = _store_json(store, "keys")
    if not isinstance(keys, dict):
        file_keys = _hjson(home, "approval_keys.json")
        raw = read_home(home, home / "approval_keys.json")
        if isinstance(base, dict) and isinstance(file_keys, dict) and file_keys \
                and base.get("approval_keys.json") == (hashlib.sha256(raw).hexdigest() if raw is not None else ""):
            keys = file_keys
        else:
            keys = {}
    known = {d["device_id"] for d in b["devices"]}
    b["keys"] = {d: k for d, k in keys.items() if d in known and isinstance(k, dict) and k.get("pub")}
    b["open_key_slot"] = False  # review M4: no key slot; a phone without a trusted key pairs again
    if not b["keys"] and b["devices"]:
        notes.append(f"the phone's Face ID key could not be trusted: pair it again at the computer "
                     f"(`{__import__('relay.naming', fromlist=['APP_SLUG']).APP_SLUG} admin pair`)")

    saved = _store_json(store, "policy")
    file = load_policy(home / "approvals.json") if _home_ok(home, home / "approvals.json") else load_policy(home / "-")
    if not isinstance(saved, dict) or not isinstance(saved.get("actions"), dict):
        saved = file
    sp = {"unknown_tier": int(saved.get("unknown_tier", UNKNOWN_TIER)), "actions": saved.get("actions", {})}
    names = set(sp["actions"]) | set(file["actions"])
    b["policy"] = {"unknown_tier": max(sp["unknown_tier"], file["unknown_tier"]),
                   "actions": {a: max(tier_of(sp, a), tier_of(file, a)) for a in sorted(names)}}

    b["stopped"] = (home / "stopped").exists() or store.get("stopped") == "1" or state_missing
    if state_missing:
        notes.append("the saved state was missing: Handby starts Stopped (Resume on the phone with Face ID)")
    b["desktop_enabled"] = store.get("desktop_enabled") == "1"

    caps = _hjson(home, "buy.json") or {}
    b["caps"] = {k: caps.get(k) if isinstance(caps.get(k), str) else None for k in ("per_order", "per_day")}
    ledger = _hjson(home, "buys.json")
    b["ledger"] = [r for r in ledger if isinstance(r, dict)] if isinstance(ledger, list) else []
    raw = read_home(home, home / "audit.log")
    b["audit_lines"] = raw.decode("utf-8", errors="replace").splitlines() if raw else []

    key, cert = home / "tls" / "key.pem", home / "tls" / "cert.pem"
    kb, cb = read_home(home, key), read_home(home, cert)
    if kb and cb:  # same cert in the helper: paired phones keep their pinned fingerprint
        b["tls"] = {"key_pem": kb.decode("ascii"), "cert_pem": cb.decode("ascii")}
    return b, notes


def backup(home: Path, backup_root: Path, now: float | None = None) -> Path:
    """Copy BACKED_UP into <backup_root>/backup-<ts>/ (the caller made backup_root admin-only). Keeps the last 3."""
    home, backup_root = Path(home), Path(backup_root)
    dest = backup_root / time.strftime("backup-%Y%m%d-%H%M%S", time.gmtime(now if now is not None else time.time()))
    n = 0
    while dest.exists():
        n += 1
        dest = dest.with_name(dest.name.split("~")[0] + f"~{n}")
    for rel in BACKED_UP:
        data = read_home(home, home / rel)
        if data is not None:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            (dest / rel).write_bytes(data)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "source.json").write_text(json.dumps({"home": str(home)}), encoding="utf-8")
    for old in sorted(p for p in backup_root.glob("backup-*") if p.is_dir())[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)
    return dest


def latest_backup(backup_root: Path) -> Path | None:
    bs = sorted(p for p in Path(backup_root).glob("backup-*") if p.is_dir())
    return bs[-1] if bs else None


def strip_lk_secrets(env_file: Path) -> None:
    """Drop LIVEKIT_API_KEY / _SECRET from .env.livekit, keep the rest (LIVEKIT_URL). Never through a link."""
    home = Path(env_file).parent
    raw = read_home(home, env_file)
    if raw is None:
        return
    lines = raw.decode("utf-8", errors="replace").splitlines()
    keep = [ln for ln in lines if ln.split("=", 1)[0].strip() not in LK_SECRETS]
    if keep != lines:
        write_home(home, env_file, ("\n".join(keep) + "\n").encode("utf-8") if keep else b"")


def migrate(home: Path, helper, backup_root: Path, mode: dict | None, store=None, now: float | None = None,
            strip_lk: bool = True) -> dict:
    """The admin step. `helper` is a HelperClient connected as admin (or any Helper); `mode` is what goes into
    <home>/helper.json ({"mode", "addr", "server_sid"}; None = write none: in-process). The home is changed only
    after the helper took the bundle."""
    home, backup_root = Path(home), Path(backup_root)
    hello = helper.call("hello", {"api": API})  # raises HelperError("version") on a mismatch: nothing changed yet
    done = _read_json(backup_root / DONE_FILE)
    left = [rel for rel in MOVED if (home / rel).exists()] + [r for r in ("tls/key.pem", "tls/cert.pem")
                                                               if (home / r).exists()]
    if isinstance(done, dict) and done.get("home") == str(home) and not left:
        if mode:
            _write_mode(home, mode)
        return {"skipped": "already migrated", "hello": hello}
    bdir = backup(home, backup_root, now)
    bundle, notes = build_bundle(home, store)
    report = helper.call("admin_import", {"bundle": bundle})
    # the helper has it: now the home loses the moved files (a failure above leaves the home untouched)
    for rel in left:
        unlink_home(home, home / rel)  # never through a linked folder
    if strip_lk:
        strip_lk_secrets(home / ".env.livekit")
    if mode:
        _write_mode(home, mode)
    backup_root.mkdir(parents=True, exist_ok=True)
    (backup_root / DONE_FILE).write_text(json.dumps({"home": str(home), "backup": bdir.name, "at": now or time.time(),
                                                     "hashes": {r: _sha(bdir / r) for r in BACKED_UP
                                                                if (bdir / r).exists()}}), encoding="utf-8")
    return {"report": report, "notes": notes, "backup": str(bdir)}


def migrate_inprocess(home: Path, admin, owner, store=None, keyring_backend=None) -> dict | None:
    """In-process mode (no helper.json: Linux, install.sh alone, a declined admin prompt), first start of the new
    relay: the same import into the in-process Core, so nobody re-pairs. `admin` / `owner` call the Core with those
    roles. The old files go to <home>/pre-p6/ (not isolated: same user, like everything in this mode); .env.livekit
    is left alone. None = nothing to import (fresh home, or done before)."""
    home = Path(home)
    if not any((home / r).exists() for r in MOVED) and not (home / "cards.json").exists():
        return None
    out = migrate(home, admin, home / "pre-p6", None, store=store, strip_lk=False)
    out["user"] = migrate_user(home, owner, store=store, keyring_backend=keyring_backend)
    return out


def _write_mode(home: Path, mode: dict) -> None:
    write_home(Path(home), Path(home) / MODE_FILE, (json.dumps(mode, sort_keys=True) + "\n").encode("utf-8"))


# ---------- user step ----------

def migrate_user(home: Path, helper, store=None, keyring_backend=None) -> dict:
    """As the user: saved cards -> card_add, then clear the OS store + keyring cards (no keys: review M4)."""
    from relay.card import SERVICE, forget_all
    from relay.helper_api import HelperError
    home, store = Path(home), _store(home, store)
    kr = keyring_backend
    if kr is None:
        import keyring as kr
    out = {"cards": 0, "keys": 0, "notes": []}
    rows = _read_json(home / "cards.json")
    for r in rows if isinstance(rows, list) else []:
        try:
            c = json.loads(kr.get_password(SERVICE, f"card-{r.get('last4')}") or "null")
        except Exception:
            c = None
        if not isinstance(c, dict):
            out["notes"].append(f"card ending {r.get('last4')}: not readable, add it again on the setup page")
            continue
        helper.call("card_add", {"number": c["number"], "exp": c["exp"], "name": c["name"]})
        out["cards"] += 1
    # review M4: no import_keys (its slot let any owner caller, i.e. the agent, register its own key). Keys come only
    # from the admin step's read of the OS store, or the phone pairs again at the computer (`admin pair`).
    deleted, failed = forget_all(home, kr)
    if failed:
        out["notes"].append(f"{failed} card(s) could not be removed from the keychain: remove them by hand")
    store.clear()
    return out


# ---------- rollback ----------

def rollback(home: Path, backup_root: Path) -> Path:
    """Admin, after the service is gone: the newest backup back into the home, helper.json removed. The caller
    gives the files back to the user (icacls /setowner, chown)."""
    home = Path(home)
    b = latest_backup(backup_root)
    if b is None:
        raise FileNotFoundError(f"no backup in {backup_root}")
    for rel in BACKED_UP:
        if (b / rel).is_file():
            write_home(home, home / rel, (b / rel).read_bytes())  # never through a link the agent planted
    if _home_ok(home, home):
        (home / MODE_FILE).unlink(missing_ok=True)
    (Path(backup_root) / DONE_FILE).unlink(missing_ok=True)
    return b


def rollback_user(home: Path, store=None) -> None:
    """As the user: the OS store as the previous release keeps it, from the restored files (so it trusts them)."""
    from relay.approvals import WATCHED, load_policy
    home, store = Path(home), _store(home, store)
    keys = _read_json(home / "approval_keys.json")
    if isinstance(keys, dict):
        store.set("keys", json.dumps(keys))
    pol = load_policy(home / "approvals.json")
    pol.pop("broken", None)
    store.set("policy", json.dumps(pol, sort_keys=True))
    store.set("baseline", json.dumps({n: _sha(home / n) for n in WATCHED}, sort_keys=True))
    if (home / "stopped").exists():
        store.set("stopped", "1")
    # desktop control stays off: turning it on again takes Face ID, as before
