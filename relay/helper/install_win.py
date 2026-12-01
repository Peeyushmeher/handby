"""P6 Windows: install / update / remove / roll back the safety helper service. Run ELEVATED (one UAC click):

    <venv python> -I relay\\helper\\install_win.py --owner-sid <SID> --home <home> --source <tree>
        --python-zip <python-3.13.17-embed-amd64.zip> --livekit-zip <livekit_..._windows_amd64.zip> [--test]
    ... --remove [--purge]        stop + delete the service, code dir, firewall rules (--purge: the data too)
    ... --rollback                the service goes, the newest backup goes back into <home> (plan §4 Rollback)

Order (plan §5; the i2 spike, 2026-11-26: lock the data dir while it is EMPTY, after `sc create`):
  1 stop an old service; 2 code dir in Program Files (admin-only write): embeddable Python (SHA-256 checked after
  it is copied there, so nothing user-writable is trusted), a `._pth` that lists only the stdlib, ..\\app and
  ..\\site, the helper code, the helper lock pip-installed with --require-hashes, livekit-server.exe (zip SHA-256
  checked); 3 `sc create` as NT SERVICE\\<name>, sidtype unrestricted, failure restart x3, auto start; 4 the data
  dir (SYSTEM + the service SID only) and an admin-only backup dir, each locked while empty; 5 firewall rules for
  the helper's own programs; 6 stop the user's `up`, start the service, wait for `hello` as admin; 7 migrate
  (relay/helper/migrate.py); 8 give helper.json / .env.livekit back to the owner.
--test uses the name <Name>Test with its own pipe, dirs and the test ports (plan §7.4), never the real install.

Residual risk (said in docs/approvals.md): this script and the venv python run from user-writable folders, so an
agent that is already hostile when the person clicks UAC for an update could have changed them first.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

if not __package__:  # run by path from the elevated step: make `relay` importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from relay.helper_api import API, HOST_FILE, SERVICE_NAME, paths  # noqa: E402
from relay.naming import APP_NAME, APP_SLUG  # noqa: E402

# sourced: python.org API sha256_sum for 3.13.17 embed-amd64; a download matched it on 2026-11-26
PY_ZIP = "python-3.13.17-embed-amd64.zip"
PY_ZIP_SHA = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
PY_ZIP_URL = f"https://www.python.org/ftp/python/3.13.17/{PY_ZIP}"
LK_ZIP_SHA = "5d071ea43339f0140d24a66f0b2ff8a7bf6c4d0dceb19b30abca835670213667"  # = install.ps1's pin (a test checks)
PTH = "python313._pth"
# What the helper runs: the contract module, the name, and relay/helper's runtime modules (not the installers).
NOT_SHIPPED: set[str] = set()  # review S6: remove / rollback run the installed copy, so the installers ship too
SYSTEM, ADMINS, USERS = "*S-1-5-18", "*S-1-5-32-544", "*S-1-5-32-545"
SYSTEM_NAME = r"NT AUTHORITY\SYSTEM"  # what icacls prints (English Windows; inferred same on others: well-known)
TEST_PORTS = {"token_port": 39787, "livekit_port": 39788}


def service_sid(name: str) -> str:
    """S-1-5-80-<SHA1(UTF-16LE(UPPER(name))) as 5 little-endian uint32> (the i2 spike matched `sc showsid`)."""
    d = hashlib.sha1(name.upper().encode("utf-16-le")).digest()
    return "S-1-5-80-" + "-".join(str(int.from_bytes(d[i:i + 4], "little")) for i in range(0, 20, 4))


@dataclass
class Layout:
    name: str
    code: Path
    data: Path
    backup: Path
    addr: str

    @classmethod
    def make(cls, test: bool = False) -> "Layout":
        p, sfx = paths("win32"), "-test" if test else ""
        code, data = Path(p["code"]), Path(p["data"])
        return cls(SERVICE_NAME + ("Test" if test else ""), code.with_name(code.name + sfx),
                   data.with_name(data.name + sfx), Path(p["backup"]).with_name("backup" + sfx), str(p["addr"]) + sfx)

    @property
    def python(self) -> Path:
        return self.code / "python" / "python.exe"

    @property
    def livekit(self) -> Path:
        return self.code / "bin" / "livekit-server.exe"

    # O-0170 option 2: the LocalSystem install service (opt-in: --admin-install)
    @property
    def inst_name(self) -> str:
        return self.name.replace(SERVICE_NAME, SERVICE_NAME.replace("Helper", "") + "Installer", 1)

    @property
    def inst_data(self) -> Path:
        return self.data.with_name(self.data.name.replace("helper", "installer", 1))

    @property
    def inst_addr(self) -> str:
        return self.addr + "-install"


def service_argv(lay: Layout) -> list[str]:
    """The frozen host argv (helper_api.py): -E -s (not -I: -m must find relay through the ._pth)."""
    argv = [str(lay.python), "-E", "-s", "-m", "relay.helper", "--service"]
    return argv + (["--data", str(lay.data)] if lay.name != SERVICE_NAME else [])


def _q(a: str) -> str:
    return f'"{a}"' if " " in a else a


class Runner:
    """Every OS command goes through here (tests replace it)."""

    def run(self, argv: list[str], check: bool = True) -> tuple[int, str]:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace")
        if check and r.returncode != 0:
            raise RuntimeError(f"{argv[0]} {' '.join(argv[1:3])} failed ({r.returncode}): {(r.stdout + r.stderr)[-300:]}")
        return r.returncode, r.stdout + r.stderr


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_verified(src: Path, dest: Path, want: str) -> Path:
    """Copy into the admin-only dir FIRST, then hash the copy: the user can't swap it after the check."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    got = sha256(dest)
    if got != want:
        dest.unlink()
        raise RuntimeError(f"SHA-256 mismatch for {src.name} (got {got}, pinned {want}): nothing installed")
    return dest


def shipped_files(source: Path) -> list[tuple[Path, str]]:
    """(source file, path under app/) for the helper's code."""
    # relay/tls.py: server.py + web.py import it (the token-site cert); relay/pairing.py: admin.py's pair link (R1)
    # relay/firewall.py + relay/config.py: the installed install_win/install_mac's remove + rollback (review S6)
    rel = ["relay/__init__.py", "relay/naming.py", "relay/helper_api.py", "relay/tls.py", "relay/pairing.py",
           "relay/firewall.py", "relay/config.py"]
    rel += sorted(f"relay/helper/{p.name}" for p in (source / "relay" / "helper").glob("*.py") if p.name not in NOT_SHIPPED)
    return [(source / r, r) for r in rel]


def install_code(lay: Layout, source: Path, py_zip: Path, lk_zip: Path, run: Runner, offline_wheels: Path | None = None) -> None:
    if lay.code.exists():
        shutil.rmtree(lay.code)
    zp = copy_verified(py_zip, lay.code / "dl" / PY_ZIP, PY_ZIP_SHA)
    with zipfile.ZipFile(zp) as z:
        z.extractall(lay.code / "python")
    (lay.python.parent / PTH).write_text("python313.zip\n.\n..\\app\n..\\site\n", encoding="ascii")  # no `import site`
    for src, rel in shipped_files(source):
        (lay.code / "app" / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, lay.code / "app" / rel)
    lock = source / "requirements-lock" / "helper_win_amd64.txt"
    pip = [sys.executable, "-I", "-m", "pip", "install", "--disable-pip-version-check", "-q", "--require-hashes",
           "--only-binary=:all:", "--python-version", "3.13", "--implementation", "cp", "--platform", "win_amd64",
           "--target", str(lay.code / "site"), "-r", str(lock)]
    if offline_wheels:
        pip += ["--no-index", "--find-links", str(offline_wheels)]
    run.run(pip)
    # pip --target builds in the admin's private %TEMP% and MOVES the result in: the moved files keep that ACL, so
    # the service account (and Users) can't read site\ -> ImportError before the SCM connect (7009 timeout).
    run.run(["icacls", str(lay.code / "site"), "/reset", "/T", "/C", "/Q"])  # back to the code dir's inherited ACL
    lz = copy_verified(lk_zip, lay.code / "dl" / lk_zip.name, LK_ZIP_SHA)
    with zipfile.ZipFile(lz) as z:
        lay.livekit.parent.mkdir(parents=True, exist_ok=True)
        lay.livekit.write_bytes(z.read("livekit-server.exe"))
    shutil.rmtree(lay.code / "dl")


def lock_empty_dir(d: Path, grants: dict[str, str], run: Runner) -> None:
    """Create + lock (no inheritance, only `grants` {icacls arg: the name icacls prints}) while EMPTY (i2 spike: /T
    fails once admin lost access). An existing dir must already carry exactly our ACL: a dir the agent made first
    is refused, never trusted."""
    if d.exists():
        from relay.helper.migrate import _linky
        # Our own lock leaves admin no READ_CONTROL (owner SYSTEM, no Admins ACE): `icacls <d>` is "Access is denied"
        # and every reinstall was refused. Take the owner (only the dir, not /r: the DACL is untouched) and read it.
        # /a: the owner is BUILTIN\Administrators, never this admin's own account: the agent runs as that account
        # (unelevated) and an owner may rewrite the DACL; Administrators is deny-only in an unelevated token.
        # No give-back to SYSTEM: that needs WRITE_OWNER, which our lock never grants (it failed with error 5 on a
        # real reinstall and left the helper stopped). An elevated admin could take the dir anyway.
        if not _linky(d):
            run.run(["takeown", "/f", str(d), "/a"], check=False)
        _, out = run.run(["icacls", str(d)], check=False)
        if _linky(d) or not acl_ok(out, d, set(grants.values())):
            raise RuntimeError(f"{d} already exists with other permissions (made by someone else?): "
                               "remove it as administrator, then run the installer again")
        return
    d.mkdir(parents=True)
    run.run(["icacls", str(d), "/setowner", SYSTEM])
    run.run(["icacls", str(d), "/inheritance:r", "/grant:r", *[f"{g}:(OI)(CI)F" for g in grants]])


def fresh_dir(d: Path, grants: dict[str, str], run: Runner, lock=None) -> None:
    """O-0186 A2: the install service's dir is ALWAYS made new here: an existing one (ours or one the agent made first
    in ProgramData, with planted files carrying their own ACLs) is moved aside and deleted (rmtree never follows a
    junction), then a new empty dir is locked. Only the spent approval ids carry over (adding ids only refuses more),
    and the audit log (hb-review-2 B2: the record of past SYSTEM installs; a boundary line marks the reinstall, and
    lines before it are only as trustworthy as the old dir was). lock(d): macOS makes the new dir itself (root 700)."""
    from relay.helper.migrate import _linky
    used: list[str] = []
    audit = b""
    if d.exists() or _linky(d):
        if not _linky(d) and lock is None:  # a dir made first may carry an ACL without Admins: take it to move it
            run.run(["takeown", "/f", str(d), "/a"], check=False)
            run.run(["icacls", str(d), "/grant", f"{ADMINS}:F"], check=False)
        uf, af = d / "used.json", d / "audit.jsonl"
        if not _linky(d) and not _linky(uf):
            try:
                used = [x for x in json.loads(uf.read_text(encoding="utf-8")) if isinstance(x, str)]
            except (OSError, ValueError, TypeError):
                used = []
        if not _linky(d) and not _linky(af):
            try:
                audit = af.read_bytes()[-(16 * 1024 * 1024):]  # ponytail: keep the last 16 MB, rotate if it matters
            except OSError:
                audit = b""
        old = d.with_name(f"{d.name}.old-{time.time_ns()}")
        os.rename(d, old)  # renames a link itself, never its target
        shutil.rmtree(old, ignore_errors=True)  # ponytail: a leftover it can't delete is harmless (nothing uses it)
    lock(d) if lock else lock_empty_dir(d, grants, run)
    if used:
        (d / "used.json").write_text(json.dumps(sorted(set(used))), encoding="utf-8")
    if audit:
        if not audit.endswith(b"\n"):
            audit += b"\n"
        line = json.dumps({"t": int(time.time()), "event": "reinstalled"}, sort_keys=True) + "\n"
        (d / "audit.jsonl").write_bytes(audit + line.encode("utf-8"))


def acl_ok(icacls_out: str, d: Path, names: set[str]) -> bool:
    """`icacls <d>` prints "<d> NAME:(perms)" then "<spaces>NAME:(perms)" lines: only `names`, none inherited."""
    want = {n.lower() for n in names}
    seen = []
    for ln in icacls_out.splitlines():
        if ":(" not in ln:
            continue
        ln = ln.strip()
        if ln.lower().startswith(str(d).lower()):
            ln = ln[len(str(d)):].strip()
        who, perms = ln.split(":(", 1)
        if who.strip().lower() not in want or "(I)" in "(" + perms:
            return False
        seen.append(who)
    return bool(seen)


def secure_parent(d: Path, run: Runner) -> None:
    """ProgramData\\<App>: Users can create folders in ProgramData, so the agent may have made it first. Take it
    over: owner Administrators, no inheritance, Users read only."""
    d.mkdir(parents=True, exist_ok=True)
    run.run(["icacls", str(d), "/setowner", ADMINS])
    run.run(["icacls", str(d), "/inheritance:r", "/grant:r", f"{SYSTEM}:(OI)(CI)F", f"{ADMINS}:(OI)(CI)F",
             f"{USERS}:(OI)(CI)RX"])


def create_service(lay: Layout, run: Runner) -> None:
    argv = service_argv(lay)
    bin_path = " ".join([f'"{argv[0]}"'] + [_q(a) for a in argv[1:]])  # always quoted: no unquoted-path hijack
    exists = run.run(["sc.exe", "query", lay.name], check=False)[0] == 0
    verb = "config" if exists else "create"
    run.run(["sc.exe", verb, lay.name, "binPath=", bin_path, "obj=", f"NT SERVICE\\{lay.name}", "start=", "auto",
             "DisplayName=", f"{APP_NAME} safety helper{' (test)' if lay.name.endswith('Test') else ''}"])
    run.run(["sc.exe", "sidtype", lay.name, "unrestricted"])
    run.run(["sc.exe", "failure", lay.name, "reset=", "86400", "actions=", "restart/5000/restart/5000/restart/5000"])
    run.run(["sc.exe", "description", lay.name, f"Holds {APP_NAME}'s phone keys, approvals and Stop away from "
                                                "the AI agent's user account."])


def stop_service(lay: Layout, run: Runner, wait_s: float = 30) -> None:
    if run.run(["sc.exe", "query", lay.name], check=False)[0] != 0:
        return
    run.run(["sc.exe", "stop", lay.name], check=False)
    end = time.time() + wait_s
    while time.time() < end and "STOPPED" not in run.run(["sc.exe", "query", lay.name], check=False)[1]:
        time.sleep(0.5)


def host_config(lay: Layout, cfg, owner_sid: str, test: bool) -> dict:
    """<code>/host.json (helper_api HOST_FILE, in the code dir: admin-only write, world-readable, nothing secret)."""
    import platform
    ports = TEST_PORTS if test else {"token_port": cfg.token_port, "livekit_port": cfg.livekit_port}
    return {"owner": owner_sid, "owner_sid": owner_sid, "owner_uid": None, "addr": lay.addr, "service_name": lay.name,
            "server_sid": service_sid(lay.name), "network": {"mode": cfg.network.mode, "host": cfg.network.host},
            **ports, "public_livekit_url": cfg.network.public_livekit_url or None, "livekit_exe": str(lay.livekit),
            "pc_name": platform.node()}


def create_install_service(lay: Layout, run: Runner) -> None:
    """LocalSystem: every argument fixed in the admin-only binPath (helper state path, helper SID, pipe)."""
    argv = [str(lay.python), "-E", "-s", "-m", "relay.helper.installsvc", "--service", "--data", str(lay.inst_data),
            "--helper-state", str(lay.data / "state.json"), "--helper-sid", service_sid(lay.name),
            "--pipe", lay.inst_addr, "--name", lay.inst_name]
    bin_path = " ".join([f'"{argv[0]}"'] + [_q(a) for a in argv[1:]])
    exists = run.run(["sc.exe", "query", lay.inst_name], check=False)[0] == 0
    run.run(["sc.exe", "config" if exists else "create", lay.inst_name, "binPath=", bin_path, "obj=", "LocalSystem",
             "start=", "auto", "DisplayName=", f"{APP_NAME} install service{' (test)' if lay.name.endswith('Test') else ''}"])
    run.run(["sc.exe", "description", lay.inst_name, f"Installs a program only after a Face ID yes on the paired "
                                                     f"phone for that exact file and hash ({APP_NAME})."])


def give_back(files: list[Path], owner_sid: str, run: Runner) -> None:
    """Files the elevated step wrote in the user's home: owned by and readable only by the owner (as write_private)."""
    from relay.helper.migrate import _linky
    for f in files:
        if f.exists() and not _linky(f):  # review M3: never through a link / junction the agent planted
            run.run(["icacls", str(f), "/setowner", f"*{owner_sid}", "/L"])
            run.run(["icacls", str(f), "/inheritance:r", "/grant:r", f"*{owner_sid}:F", "/L"])


def _stop_user_up(source: Path, cfg) -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"{APP_SLUG}_cli", source / "bin" / f"{APP_SLUG}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.stop_up(cfg)


def install(a, run: Runner | None = None, client=None) -> dict:
    """Any failure starts the services that were there again, so a failed reinstall never leaves voice down."""
    run = run or Runner()
    try:
        return _install(a, run, client)
    except BaseException:
        lay = Layout.make(a.test)
        for name in (lay.inst_name, lay.name):  # rc 1060 (not there) / 1056 (running) are fine
            run.run(["sc.exe", "start", name], check=False)
        raise


def _install(a, run: Runner, client=None) -> dict:
    from relay import firewall
    from relay.config import load_config
    from relay.helper import migrate
    run = run or Runner()
    lay = Layout.make(a.test)
    home, source = Path(a.home), Path(a.source)
    cfg = load_config(home / "config.json")
    if not cfg.network.host:  # the helper binds + signs its cert for it: an empty host crashes the service on start
        raise RuntimeError(f"no network host in {home / 'config.json'}: finish setup first (nothing installed)")
    stop_service(lay, run)
    install_code(lay, source, Path(a.python_zip), Path(a.livekit_zip), run,
                 Path(a.offline_wheels) if getattr(a, "offline_wheels", None) else None)
    create_service(lay, run)
    sid = service_sid(lay.name)
    secure_parent(lay.data.parent, run)
    lock_empty_dir(lay.data, {SYSTEM: SYSTEM_NAME, f"*{sid}": f"NT SERVICE\\{lay.name}"}, run)
    lock_empty_dir(lay.backup, {SYSTEM: SYSTEM_NAME, ADMINS: r"BUILTIN\Administrators"}, run)
    conf = host_config(lay, cfg, a.owner_sid, a.test)
    if getattr(a, "admin_install", False):  # O-0170 option 2: SECURITY: an elevation service, opt-in at the PC
        stop_service(Layout(lay.inst_name, lay.code, lay.inst_data, lay.backup, lay.inst_addr), run)
        fresh_dir(lay.inst_data, {SYSTEM: SYSTEM_NAME, ADMINS: r"BUILTIN\Administrators"}, run)
        create_install_service(lay, run)
        if getattr(a, "admin_scripts", False):  # O-0222: its own switch, a file only this elevated step writes
            from relay.helper.elevate import SCRIPTS_ON
            (lay.inst_data / SCRIPTS_ON).write_text("on\n", encoding="utf-8")
        conf["install_addr"], conf["install_data"] = lay.inst_addr, str(lay.inst_data)
    else:  # run again without --admin-install = admin installs off. The audit log stays; re-enabling drops the pins
        stop_service(Layout(lay.inst_name, lay.code, lay.inst_data, lay.backup, lay.inst_addr), run)
        run.run(["sc.exe", "delete", lay.inst_name], check=False)
    (lay.code / HOST_FILE).write_text(json.dumps(conf, indent=1), encoding="utf-8")
    firewall.add_helper_rules(cfg, str(lay.python), str(lay.livekit))
    if not a.test:
        _stop_user_up(source, cfg)
    if getattr(a, "admin_install", False):
        run.run(["sc.exe", "start", lay.inst_name], check=False)
    run.run(["sc.exe", "start", lay.name], check=False)  # rc 1056 = already running
    if client is None:
        from relay.helper.client import HelperClient
        client = HelperClient(lay.addr, server_sid=sid, connect_wait=60)
    mode = {"mode": "service", "addr": lay.addr, "server_sid": sid}
    if a.test:  # plan §7.4: never migrate the live home in the test install
        client.call("hello", {"api": API})
        out = False
    else:
        out = migrate.migrate(home, client, lay.backup, mode)
        give_back([home / "helper.json", home / ".env.livekit"], a.owner_sid, run)
    return {"mode": mode, "migrated": out}


def _rm_code(lay: Layout, run: Runner) -> None:
    """Delete the code dir. review S6: remove / rollback now run FROM it (its python.exe is in use), so then the
    delete waits in a detached cmd until this process has exited."""
    here = Path(sys.executable).resolve()
    if lay.code.resolve() in here.parents:
        subprocess.Popen(["cmd.exe", "/c", f'ping -n 4 127.0.0.1 >nul & rmdir /s /q "{lay.code}"'],
                         creationflags=0x00000008 | 0x00000200, close_fds=True)  # DETACHED_PROCESS | NEW_GROUP
        return
    shutil.rmtree(lay.code, ignore_errors=True)


def _rm_locked(d: Path, run: Runner) -> None:
    if d.exists():
        run.run(["takeown", "/f", str(d), "/r", "/d", "Y"], check=False)
        run.run(["icacls", str(d), "/reset", "/T", "/Q"], check=False)
        shutil.rmtree(d, ignore_errors=True)


def remove(a, run: Runner | None = None) -> None:
    from relay import firewall
    run = run or Runner()
    lay = Layout.make(a.test)
    stop_service(lay, run)
    run.run(["sc.exe", "delete", lay.name], check=False)
    stop_service(Layout(lay.inst_name, lay.code, lay.inst_data, lay.backup, lay.inst_addr), run)
    run.run(["sc.exe", "delete", lay.inst_name], check=False)  # O-0170: the install service, if any
    _rm_code(lay, run)
    firewall.remove_helper_rules()
    if a.purge:
        _rm_locked(lay.inst_data, run)
        _rm_locked(lay.data, run)
        _rm_locked(lay.backup, run)
    if a.home:
        (Path(a.home) / "helper.json").unlink(missing_ok=True)


def rollback(a, run: Runner | None = None) -> Path:
    from relay.helper import migrate
    run = run or Runner()
    lay = Layout.make(a.test)
    stop_service(lay, run)
    run.run(["sc.exe", "delete", lay.name], check=False)
    from relay import firewall
    firewall.remove_helper_rules()
    _rm_code(lay, run)
    b = migrate.rollback(Path(a.home), lay.backup)
    give_back([Path(a.home) / r for r in migrate.BACKED_UP], a.owner_sid, run)
    return b  # the data dir stays (purge with --remove --purge); the user runs `<slug> helper rollback-user` next


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="install_win.py")
    ap.add_argument("--owner-sid", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--source")
    ap.add_argument("--python-zip")
    ap.add_argument("--livekit-zip")
    ap.add_argument("--offline-wheels")
    ap.add_argument("--test", action="store_true")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--remove", action="store_true")
    g.add_argument("--rollback", action="store_true")
    ap.add_argument("--purge", action="store_true")
    ap.add_argument("--admin-install", action="store_true", help="also the LocalSystem install service (O-0170)")
    ap.add_argument("--admin-scripts", action="store_true",
                    help="(with --admin-install) let the install service run Face-ID-approved scripts as SYSTEM")
    ap.add_argument("--log")
    a = ap.parse_args(argv)
    if a.admin_scripts and not a.admin_install:
        ap.error("--admin-scripts needs --admin-install")
    try:
        if a.remove:
            remove(a)
            msg = "safety helper removed" + (" with its data" if a.purge else "")
        elif a.rollback:
            msg = f"rolled back from {rollback(a)}"
        else:
            if not (a.source and a.python_zip and a.livekit_zip):
                ap.error("install needs --source, --python-zip and --livekit-zip")
            out = install(a)
            msg = "safety helper installed" + ("" if not out["migrated"] else f"; moved: {out['migrated']}")
            if a.admin_install:  # D1: it trusts no phone yet; `admin pair` enrolls the one the person confirms
                msg += f"; admin installs: now run `{APP_SLUG} admin pair` at this PC to enroll your phone"
                msg += "; admin scripts: ON (each runs as SYSTEM after Face ID)" if a.admin_scripts else ""
        rc = 0
    except Exception as e:  # the elevated window closes: the log is how the installer learns what happened
        msg, rc = f"FAILED: {e.__class__.__name__}: {e}", 1
    if a.log:  # the elevated process can't print into the user's console; never through a planted link
        from relay.helper import migrate
        log = Path(a.log)
        try:
            if a.home and Path(a.home) in log.parents:
                migrate.write_home(Path(a.home), log, (msg + "\n").encode("utf-8"))
            else:
                log.write_text(msg + "\n", encoding="utf-8")
        except (OSError, RuntimeError):
            pass
    print(msg)
    return rc


if __name__ == "__main__":
    sys.exit(main())
