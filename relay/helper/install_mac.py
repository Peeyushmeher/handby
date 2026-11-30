"""P6 macOS: install / remove / roll back the safety helper LaunchDaemon. Run as ROOT (the pkg's postinstall):

    <venv python> -I relay/helper/install_mac.py --owner <user> --home <~user/.handby> --source <tree>
        --livekit-tar <livekit bottle .tar.gz>
    ... --remove [--purge]   |   ... --rollback

UNTESTED ON MAC (written on Windows 2026-11-26; plan §7.5 is the real-Mac pass, it blocks the release).

  1 hidden user + group _handby (dscl, a free id in 200-400, shell /usr/bin/false, home /var/empty, IsHidden 1);
  2 code dir /Library/Application Support/<App>/helper root:wheel 755: relay/ (the helper's modules only), site/
    (the helper lock, pip --require-hashes; relay/helper/__main__.py puts it on sys.path), bin/livekit-server (the
    bottle's SHA-256 checked after it is copied there), host.json; Python = python.org's root-owned Framework 3.13,
    never Homebrew (a user-writable prefix);
  3 data /var/db/<slug> _handby 700, backup /var/db/<slug>-backup root 700, run dir <App>/run root-made, owned by
    _handby, 755 (only _handby can create the socket: no squat check needed);
  4 the LaunchDaemon plist (UserName/GroupName _handby, KeepAlive, RunAtLoad, fixed env), bootstrap system;
  5 macOS Firewall: allow the helper's Python + livekit-server (when the firewall is on);
  6 wait for `hello` as root, migrate, then give helper.json / .env.livekit back to the owner.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import sys
import tarfile
import time
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from relay.helper.install_win import Runner, copy_verified, shipped_files  # noqa: E402  (platform-neutral bits)
from relay.helper_api import API, DAEMON_USER, HOST_FILE, LAUNCHD_LABEL, paths  # noqa: E402
from relay.naming import APP_NAME  # noqa: E402

FRAMEWORK_PY = Path("/Library/Frameworks/Python.framework/Versions/3.13/bin/python3")
# = install.sh's LK_SHA (Homebrew's livekit 1.13.11 arm64_sequoia bottle; a test checks they match)
LK_SHA = "1268330c7264fcc1626f673f5abb8cb1a1691344ac171f1941014c45fe4da214"
LK_IN_TAR = "livekit/1.13.11/bin/livekit-server"
PLIST = Path("/Library/LaunchDaemons") / f"{LAUNCHD_LABEL}.plist"
ID_RANGE = range(200, 400)


class Layout:
    def __init__(self, root: Path = Path("/")):
        p = paths("darwin")
        r = lambda q: root / str(q).lstrip("/")  # noqa: E731  (tests pass a tmp root)
        self.code, self.data, self.backup = r(p["code"]), r(p["data"]), r(p["backup"])
        self.sock = r(p["addr"])
        self.run_dir = self.sock.parent
        self.plist = r(PLIST)
        self.addr = str(p["addr"])

    @property
    def livekit(self) -> Path:
        return self.code / "bin" / "livekit-server"


def free_id(taken: set[int]) -> int:
    for i in ID_RANGE:
        if i not in taken:
            return i
    raise RuntimeError("no free user/group id in 200-400")


def _ids(run: Runner, kind: str) -> set[int]:
    _, out = run.run(["dscl", ".", "-list", f"/{kind}", "PrimaryGroupID" if kind == "Groups" else "UniqueID"],
                     check=False)
    return {int(w) for ln in out.splitlines() for w in ln.split()[1:2] if w.isdigit()}


def ensure_user(run: Runner) -> int:
    """_handby user + group (same id). Returns the uid. Idempotent."""
    rc, out = run.run(["dscl", ".", "-read", f"/Users/{DAEMON_USER}", "UniqueID"], check=False)
    if rc == 0 and out.split()[-1:] and out.split()[-1].isdigit():
        return int(out.split()[-1])
    i = free_id(_ids(run, "Users") | _ids(run, "Groups"))
    g, u = f"/Groups/{DAEMON_USER}", f"/Users/{DAEMON_USER}"
    for argv in (["-create", g], ["-create", g, "PrimaryGroupID", str(i)], ["-create", g, "RealName", f"{APP_NAME} helper"],
                 ["-create", u], ["-create", u, "UniqueID", str(i)], ["-create", u, "PrimaryGroupID", str(i)],
                 ["-create", u, "UserShell", "/usr/bin/false"], ["-create", u, "NFSHomeDirectory", "/var/empty"],
                 ["-create", u, "RealName", f"{APP_NAME} helper"], ["-create", u, "IsHidden", "1"],
                 ["-create", u, "Password", "*"]):
        run.run(["dscl", ".", *argv])
    return i


def install_code(lay: Layout, source: Path, lk_tar: Path, run: Runner) -> None:
    if lay.code.exists():
        shutil.rmtree(lay.code)
    for src, rel in shipped_files(source):
        (lay.code / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, lay.code / rel)
    run.run([str(FRAMEWORK_PY), "-I", "-m", "pip", "install", "--disable-pip-version-check", "-q", "--require-hashes",
             "--only-binary=:all:", "--target", str(lay.code / "site"),
             "-r", str(source / "requirements-lock" / "helper_macos_arm64.txt")])
    t = copy_verified(lk_tar, lay.code / "dl" / lk_tar.name, LK_SHA)
    with tarfile.open(t) as tf:
        m = tf.getmember(LK_IN_TAR)
        lay.livekit.parent.mkdir(parents=True, exist_ok=True)
        lay.livekit.write_bytes(tf.extractfile(m).read())
    os.chmod(lay.livekit, 0o755)
    shutil.rmtree(lay.code / "dl")
    run.run(["chown", "-R", "root:wheel", str(lay.code)])
    run.run(["chmod", "-R", "go-w", str(lay.code)])


def make_dirs(lay: Layout, run: Runner) -> None:
    for d, owner, mode in ((lay.data, f"{DAEMON_USER}:{DAEMON_USER}", "700"), (lay.backup, "root:wheel", "700"),
                           (lay.run_dir, f"{DAEMON_USER}:{DAEMON_USER}", "755")):
        if d.is_symlink():
            raise RuntimeError(f"{d} is a symlink: refusing")
        d.mkdir(parents=True, exist_ok=True)
        run.run(["chown", owner, str(d)])
        run.run(["chmod", mode, str(d)])


def plist_dict(lay: Layout) -> dict:
    """The frozen host argv (helper_api.py): -E -s -m relay.helper, WorkingDirectory = the code dir."""
    return {"Label": LAUNCHD_LABEL, "ProgramArguments": [str(FRAMEWORK_PY), "-E", "-s", "-m", "relay.helper"],
            "WorkingDirectory": str(paths("darwin")["code"]), "UserName": DAEMON_USER, "GroupName": DAEMON_USER,
            "RunAtLoad": True, "KeepAlive": True, "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
            "StandardOutPath": str(paths("darwin")["data"]) + "/helper.log",
            "StandardErrorPath": str(paths("darwin")["data"]) + "/helper.log"}


def host_config(lay: Layout, cfg, owner: str, owner_uid: int) -> dict:
    import platform
    return {"owner": owner, "owner_sid": None, "owner_uid": owner_uid, "addr": lay.addr, "service_name": LAUNCHD_LABEL,
            "server_sid": None, "network": {"mode": cfg.network.mode, "host": cfg.network.host},
            "token_port": cfg.token_port, "livekit_port": cfg.livekit_port,
            "public_livekit_url": cfg.network.public_livekit_url or None,
            "livekit_exe": str(paths("darwin")["code"]) + "/bin/livekit-server", "pc_name": platform.node()}


def give_back(files: list[Path], owner: str, run: Runner, home: Path | None = None, uid: int | None = None,
              fchown=None, fchmod=None) -> None:
    """Files root wrote in the user's home, back to the user (600). review M3 + R4: on the opened file itself (fd,
    never a path a link could redirect, folder by folder from the home), so `chown -h`'s parent race is gone."""
    from relay.helper import migrate
    fchown = fchown or os.fchown
    fchmod = fchmod or os.fchmod
    uid = uid if uid is not None else __import__("pwd").getpwnam(owner).pw_uid
    for f in files:
        try:
            fd = migrate.open_home_file(Path(home) if home else f.parent, f)
        except RuntimeError as e:
            run.log(f"not given back (a link?): {e}") if hasattr(run, "log") else None
            continue
        if fd is None:
            continue
        try:
            fchown(fd, uid, -1)
            fchmod(fd, 0o600)
        finally:
            os.close(fd)


def install(a, run: Runner | None = None, client=None, root: Path = Path("/"), owner_uid: int | None = None) -> dict:
    from relay import firewall
    from relay.config import load_config
    from relay.helper import migrate
    run = run or Runner()
    lay = Layout(root)
    home = Path(a.home)
    if home.is_symlink():  # N9: a symlinked home could point root's writes anywhere
        raise RuntimeError(f"{home} is a symlink: refusing")
    cfg = load_config(home / "config.json")
    uid = owner_uid if owner_uid is not None else __import__("pwd").getpwnam(a.owner).pw_uid
    run.run(["launchctl", "bootout", f"system/{LAUNCHD_LABEL}"], check=False)
    ensure_user(run)
    install_code(lay, Path(a.source), Path(a.livekit_tar), run)
    # postinstall runs this with the root-owned Framework Python from the root-owned payload (no venv: nothing
    # user-writable runs as root); migrate's writes need cryptography, now in the root-owned site dir
    sys.path.insert(0, str(lay.code / "site"))
    (lay.code / HOST_FILE).write_text(json.dumps(host_config(lay, cfg, a.owner, uid), indent=1), encoding="utf-8")
    make_dirs(lay, run)
    lay.plist.parent.mkdir(parents=True, exist_ok=True)
    lay.plist.write_bytes(plistlib.dumps(plist_dict(lay)))
    run.run(["chown", "root:wheel", str(lay.plist)])
    run.run(["chmod", "644", str(lay.plist)])
    firewall.mac_add_apps([os.path.realpath(FRAMEWORK_PY), str(FRAMEWORK_PY.parents[1] / "Resources" / "Python.app"
                                                               / "Contents" / "MacOS" / "Python"), str(lay.livekit)])
    stop_user_up(Path(a.source), cfg)
    run.run(["launchctl", "bootstrap", "system", str(lay.plist)])
    if client is None:
        from relay.helper.client import HelperClient
        client = HelperClient(lay.addr, server_sid=None, connect_wait=60)
    mode = {"mode": "daemon", "addr": lay.addr, "server_sid": None}
    out = migrate.migrate(home, client, lay.backup, mode)
    give_back([home / "helper.json", home / ".env.livekit"], a.owner, run, home=home, uid=uid)
    return {"mode": mode, "migrated": out}


def stop_user_up(source: Path, cfg) -> None:
    from relay.helper.install_win import _stop_user_up
    _stop_user_up(source, cfg)


def remove(a, run: Runner | None = None, root: Path = Path("/")) -> None:
    from relay import firewall  # noqa: F401  (macOS: the apps stay "allowed" but nothing listens; see firewall.py)
    run = run or Runner()
    lay = Layout(root)
    run.run(["launchctl", "bootout", f"system/{LAUNCHD_LABEL}"], check=False)
    lay.plist.unlink(missing_ok=True)
    for d in (lay.code, lay.run_dir):
        shutil.rmtree(d, ignore_errors=True)
    run.run(["dscl", ".", "-delete", f"/Users/{DAEMON_USER}"], check=False)
    run.run(["dscl", ".", "-delete", f"/Groups/{DAEMON_USER}"], check=False)
    if a.purge:
        shutil.rmtree(lay.data, ignore_errors=True)
        shutil.rmtree(lay.backup, ignore_errors=True)
    if a.home:
        (Path(a.home) / "helper.json").unlink(missing_ok=True)


def rollback(a, run: Runner | None = None, root: Path = Path("/")) -> Path:
    from relay.helper import migrate
    run = run or Runner()
    lay = Layout(root)
    run.run(["launchctl", "bootout", f"system/{LAUNCHD_LABEL}"], check=False)
    lay.plist.unlink(missing_ok=True)
    shutil.rmtree(lay.code, ignore_errors=True)
    b = migrate.rollback(Path(a.home), lay.backup)
    give_back([Path(a.home) / r for r in migrate.BACKED_UP], a.owner, run, home=Path(a.home))
    return b


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="install_mac.py")
    ap.add_argument("--owner", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--source")
    ap.add_argument("--livekit-tar")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--remove", action="store_true")
    g.add_argument("--rollback", action="store_true")
    ap.add_argument("--purge", action="store_true")
    a = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("run as root (the pkg does)", file=sys.stderr)
        return 1
    try:
        if a.remove:
            remove(a)
            print("safety helper removed" + (" with its data" if a.purge else ""))
        elif a.rollback:
            print(f"rolled back from {rollback(a)}")
        else:
            if not (a.source and a.livekit_tar):
                ap.error("install needs --source and --livekit-tar")
            out = install(a)
            print(f"safety helper installed; {out['migrated']}")
        return 0
    except Exception as e:
        print(f"FAILED: {e.__class__.__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
