"""The install service's macOS kinds (O-0224). Runs as ROOT inside elevate.Installer, AFTER it has checked the phone's
signature, the pins, the params and the unused id, and (pkg / app) hashed the download in a fresh root-only dir.
UNTESTED ON MAC (written on Windows 2026-11-30; BUILD.md lists what the real-Mac pass must check).

- pkg: `pkgutil --check-signature` must say Developer ID and name the leaf "Developer ID Installer: <publisher>"
  (publisher = "Name (TEAMID)", so the Team ID is bound), and `spctl -a -t install` must accept it (notarized);
  then no <relocate> / relocatable bundles (pkgutil --expand), then /usr/sbin/installer. Limit (as Windows): only
  the publisher is bound; the pkg's own scripts run as root.
- app: one .app called "<name>.app", from a .dmg (its own signature + Team ID checked BEFORE root attaches it) or a
  .zip, unpacked / copied out by `nobody` (ditto --noacl) under a root 0711 dir; then moved into the root-only dir,
  chowned, and refused if any entry is setuid / setgid, not a file/dir/link, or has an ACL; the copy must pass
  `codesign --verify --deep --strict`, carry Identifier == package_id, TeamIdentifier == the Team ID and the leaf
  "Developer ID Application: <publisher>", and `spctl -a -t execute`. An app already at that name is replaced only
  if it is the same bundle id + Team ID (moved into the root-only dir first, then checked there).
- app_remove: the one bundle in /Applications whose Info.plist has that id is MOVED into the root-only dir first
  (nothing can swap it after the check), checked there (bundle id + Team ID), then deleted; any refusal moves it back.
Every tool is an absolute system path, argv only (no shell). probe(argv) -> (rc, stdout + stderr).
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import stat
import tempfile
from pathlib import Path

from relay.helper.elevate import TEAM_PUB_RE, Refused
from relay.naming import APP_SLUG

PKGUTIL, SPCTL, CODESIGN = "/usr/sbin/pkgutil", "/usr/sbin/spctl", "/usr/bin/codesign"
HDIUTIL, DITTO, INSTALLER = "/usr/bin/hdiutil", "/usr/bin/ditto", "/usr/sbin/installer"
CHOWN, CHMOD, LS = "/usr/sbin/chown", "/bin/chmod", "/bin/ls"
APPS = Path("/Applications")
UNPACK = Path(f"/var/db/{APP_SLUG}-unpack")  # root 0711, NOT inside the service's dir: nobody unpacks under it
BAD_NAME = re.compile(r"[\x00-\x1f\x7f]")
ACL_LINE = re.compile(r"^ \d+: ", re.M)  # `ls -le` prints each ACL entry as " 0: user:x allow ..."
DEV_ID_STATUS = "signed by a developer certificate issued by Apple for distribution"
MAX_PLIST = 1 << 20


def team_of(p: dict) -> str:
    return TEAM_PUB_RE.match(p["publisher"]).group(1)


def pkg_signer(out: str) -> str:
    """`pkgutil --check-signature` output -> the chain's leaf ("1. ...") when the Status is the Developer ID one,
    else "". More than one Status or leaf line = "" (never pick one of two)."""
    lines = [ln.strip() for ln in out.splitlines()]
    status = [ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Status:")]
    leaf = [ln[3:].strip() for ln in lines if ln.startswith("1. ")]
    return leaf[0] if status == [DEV_ID_STATUS] and len(leaf) == 1 else ""


def check_pkg(p: dict, path: Path, probe) -> None:
    rc, out = probe([PKGUTIL, "--check-signature", str(path)])
    who = pkg_signer(out) if rc == 0 else ""
    if not who:
        raise Refused("the pkg has no valid Developer ID Installer signature")
    if who != f"Developer ID Installer: {p['publisher']}":
        raise Refused(f"the pkg is signed by {who!r}, not by 'Developer ID Installer: {p['publisher']}'")
    if probe([SPCTL, "--assess", "--type", "install", "-vv", str(path)])[0] != 0:
        raise Refused("Gatekeeper does not accept the pkg (not notarized?)")
    no_relocation(path, probe)


def no_relocation(path: Path, probe) -> None:
    """M1: a relocatable bundle in a pkg is installed wherever a copy with that id already is (anywhere on disk, e.g.
    one the agent planted), so a pkg with <relocate> entries is refused. Expanded only after the signature check, into
    the root-only dir."""
    x = path.parent / "expanded"
    if probe([PKGUTIL, "--expand", str(path), str(x)])[0]:
        raise Refused("could not expand the pkg to check it")
    infos = [f for f in [x / "PackageInfo", *x.glob("*/PackageInfo")] if f.is_file() and not f.is_symlink()]
    if not infos:
        raise Refused("the pkg has no PackageInfo")
    for f in infos:
        if f.stat().st_size > MAX_PLIST:  # N2: refused, never truncated (a <relocate> past the cut would be missed)
            raise Refused("the pkg's PackageInfo is too large to check")
        t = f.read_bytes()
        if len(t) > MAX_PLIST:
            raise Refused("the pkg's PackageInfo is too large to check")
        if b"<relocate" in t or b'relocatable="true"' in t:
            raise Refused("the pkg installs relocatable bundles (they can land outside where it says): refused")


def app_sig(app: Path, probe, deep: bool = True) -> dict:
    """{id, team, leaf} of a bundle whose signature verifies, else {}. A key printed twice (a crafted executable name
    with a newline would print its own `Identifier=` line before the real one) = {}."""
    if probe([CODESIGN, "--verify", *(["--deep"] if deep else []), "--strict", str(app)])[0] != 0:
        return {}
    rc, out = probe([CODESIGN, "-dv", "--verbose=2", str(app)])  # codesign prints this on stderr; probe merges it
    if rc != 0:
        return {}
    kv, auth = {}, []
    for ln in out.splitlines():
        k, sep, v = ln.partition("=")
        if not sep:
            continue
        if k == "Authority":
            auth.append(v.strip())
        elif k in ("Identifier", "TeamIdentifier"):
            if k in kv:
                return {}
            kv[k] = v.strip()
    return {"id": kv.get("Identifier", ""), "team": kv.get("TeamIdentifier", ""), "leaf": auth[0] if auth else ""}


def bundle_id(app: Path) -> str:
    """Info.plist's CFBundleIdentifier, read without following a link and only from a small regular file (a FIFO or
    /dev/zero planted there must not hang or fill root's process). "" if anything is odd."""
    contents = app / "Contents"
    try:
        if stat.S_ISLNK(os.lstat(contents).st_mode):
            return ""
        fd = os.open(contents / "Info.plist", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_PLIST:
            return ""
        v = plistlib.loads(os.read(fd, MAX_PLIST)).get("CFBundleIdentifier")
        return v if isinstance(v, str) else ""
    except Exception:  # noqa: BLE001  (a broken plist is just "not this app")
        return ""
    finally:
        os.close(fd)


def _take(path: Path, work: Path, tag: str) -> Path:
    """Move a bundle out of /Applications into the root-only dir (a rename: the same object, nothing copied)."""
    dst = work / f"{tag}.app"
    try:
        os.rename(path, dst)  # renames a link itself, never its target
    except OSError as e:  # App Management (another developer's app) or a different volume
        raise Refused(f"macOS did not let the install service move {path.name}: {e.strerror or e}") from None
    if stat.S_ISLNK(os.lstat(dst).st_mode):
        os.rename(dst, path)
        raise Refused(f"{path.name} is a link, not an app")
    return dst


def _put_back(moved: Path, path: Path) -> None:
    try:
        if not os.path.lexists(path):
            os.rename(moved, path)
    except OSError:
        pass  # ponytail: left in the root-only dir; Installer deletes the dir, so a refused update loses the old app


def _same_app(sig: dict, p: dict) -> bool:
    return bool(sig) and sig["id"] == p["package_id"] and sig["team"] == team_of(p)


def _one_app(d: Path, p: dict) -> Path:
    hits = [Path(e.path) for e in os.scandir(d) if e.name.endswith(".app") and e.is_dir(follow_symlinks=False)]
    if len(hits) != 1:
        raise Refused(f"the download must hold exactly one app at its top level (found {len(hits)})")
    if BAD_NAME.search(hits[0].name):  # L1: no control characters in what lands in /Applications (and the audit)
        raise Refused("the app's folder name has control characters")
    if hits[0].name != f"{p['name']}.app":  # L2: the folder in /Applications is the name the phone showed
        raise Refused(f"the app is called {hits[0].name!r}, not '{p['name']}.app' as approved")
    return hits[0]


def _chown(path: Path, uid: int, gid: int) -> None:
    os.chown(path, uid, gid)  # tests replace this (no chown on Windows)


def nobody_ids() -> tuple[int, int]:
    import grp
    import pwd
    return pwd.getpwnam("nobody").pw_uid, grp.getgrnam("nobody").gr_gid


def _root_dir(d: Path, mode: int) -> None:
    """A real dir owned by root, not group/other-writable: made here, or refused if someone else made it."""
    try:
        d.mkdir(mode=mode)
        _chown(d, 0, 0)
        os.chmod(d, mode)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise Refused(f"{d} is not a root-owned dir: refusing")


def check_tree(top: Path, probe) -> None:
    """H1: every entry (no link followed) must be a plain file, dir or link, with no setuid / setgid bit and no ACL:
    a setuid-root binary in /Applications after one Face ID yes is root for anyone. N1: no regular file with more than
    one hard link (ditto as nobody can restore a hard link to an outside file; root's chown -R would then take over
    that outside inode). Run BEFORE the chown and again after it."""
    entries = [top]
    for r, ds, fs in os.walk(top):  # never follows links
        entries += [Path(r, x) for x in ds + fs]
    for x in entries:
        st = os.lstat(x)
        m = st.st_mode
        if stat.S_ISREG(m) and st.st_nlink > 1:
            raise Refused(f"the app holds a hard-linked file: {x.relative_to(top)}")
        if m & (stat.S_ISUID | stat.S_ISGID):
            raise Refused(f"the app holds a setuid / setgid file: {x.relative_to(top)}")
        if not (stat.S_ISREG(m) or stat.S_ISDIR(m) or stat.S_ISLNK(m)):
            raise Refused(f"the app holds something that is not a file, folder or link: {x.relative_to(top)}")
    for argv in ([LS, "-led", str(top)], [LS, "-leRA", str(top)]):
        rc, out = probe(argv)
        if rc or ACL_LINE.search(out):
            raise Refused("the app carries access control lists (ACLs)")


def install_app(p: dict, dl: Path, work: Path, probe, apps: Path | None = None, unpack: Path | None = None) -> int:
    apps, unpack = apps or APPS, unpack or UNPACK
    dmg = p["url"].lower().endswith(".dmg")
    if dmg:  # H2: root mounts a disk image: only one signed by the approved team, checked before attaching
        sig = app_sig(dl, probe, deep=False)
        if not sig or sig["team"] != team_of(p):
            raise Refused(f"the disk image is not signed by team {team_of(p)} (got {sig.get('team')!r})")
    # H2: the archive is unpacked / copied out as `nobody` into a nobody-owned dir under a root 0711 parent outside the
    # service's own dir, so a crafted zip (../, link-then-file) can only write where nobody can
    _root_dir(unpack, 0o711)
    box = Path(tempfile.mkdtemp(dir=unpack))
    os.chmod(box, 0o711)
    out = box / "out"
    out.mkdir(mode=0o700)
    _chown(out, *nobody_ids())
    stage = work / "stage"
    stage.mkdir()
    mnt = None
    try:
        if dmg:
            mnt = box / "mnt"
            mnt.mkdir(mode=0o755)
            if probe([HDIUTIL, "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mnt), str(dl)])[0]:
                raise Refused("could not open the disk image (a licence prompt, or not a disk image)")
            src = _one_app(mnt, p)
            rc = probe([DITTO, "--noacl", str(src), str(out / src.name)], nobody=True)[0]
        else:
            inp = box / "in.zip"  # root's copy in root's dir, readable by nobody (the download dir is root 700)
            shutil.copyfile(dl, inp)
            os.chmod(inp, 0o644)
            rc = probe([DITTO, "-x", "-k", "--noacl", str(inp), str(out)], nobody=True)[0]
        if rc:
            raise Refused("could not unpack the app")
        src = _one_app(out, p)
        os.rename(src, stage / src.name)  # into the root-only dir: nothing can change it after the checks
    finally:  # L4: detached whatever failed
        if mnt is not None:
            probe([HDIUTIL, "detach", str(mnt), "-force"])
        shutil.rmtree(box, ignore_errors=True)
    new = stage / src.name
    check_tree(new, probe)  # N1: before the chown, so it never takes over an inode hard-linked from outside
    probe([CHOWN, "-R", "root:wheel", str(new)])  # an admin install: not left writable by whoever made the archive
    probe([CHMOD, "-R", "go-w", str(new)])
    check_tree(new, probe)
    sig = app_sig(new, probe)
    if not sig:
        raise Refused("the app's code signature does not verify")
    if sig["leaf"] != f"Developer ID Application: {p['publisher']}" or not _same_app(sig, p):
        raise Refused(f"the app is {sig['id']!r} by {sig['leaf']!r} (team {sig['team']!r}), not the approved one")
    if probe([SPCTL, "--assess", "--type", "execute", "-vv", str(new)])[0] != 0:
        raise Refused("Gatekeeper does not accept the app (not notarized?)")
    dest = apps / new.name
    old = None
    if os.path.lexists(dest):  # an update: only over the same app
        old = _take(dest, work, "old")
        if not _same_app(app_sig(old, probe), p):
            _put_back(old, dest)
            raise Refused(f"{dest.name} in Applications is a different app: not replaced")
    try:
        os.rename(new, dest)
    except OSError as e:
        if old is not None:
            _put_back(old, dest)
        raise Refused(f"could not put the app in Applications: {e.strerror or e}") from None
    return 0  # the old copy goes with the root-only dir (Installer deletes it)


def remove_app(p: dict, work: Path, probe, apps: Path | None = None) -> int:
    apps = apps or APPS
    hits = [Path(e.path) for e in os.scandir(apps)
            if e.name.endswith(".app") and e.is_dir(follow_symlinks=False) and bundle_id(Path(e.path)) == p["package_id"]]
    if len(hits) != 1:
        raise Refused(f"{len(hits)} apps in Applications have the id {p['package_id']}: removing only exactly one")
    old = _take(hits[0], work, "remove")
    if not _same_app(app_sig(old, probe), p):
        _put_back(old, hits[0])
        raise Refused(f"{hits[0].name} is not {p['package_id']} signed by team {team_of(p)}: not removed")
    shutil.rmtree(old)
    return 0
