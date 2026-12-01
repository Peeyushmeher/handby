"""O-0224: the macOS install service (pkg / app / app_remove) with a fake probe for every OS check. Payloads come from
a REAL helper Core and a real P-256 phone key; pkgutil / codesign / spctl / hdiutil / ditto / installer are fakes, so
this runs on any OS. BUILD.md lists what only a real Mac can show."""
import hashlib
import json
import os
import plistlib
import time
from pathlib import Path

import pytest

from relay.helper import elevate_mac as em
from relay.helper.core import P256Verifier
from relay.helper.elevate import Installer, Refused, key_sha256, summary, validate
from test_helper_core import code_of, env, own, pair  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
TEAM = "AB12CD34EF"
PUB = f"Example Corp ({TEAM})"
BLOB = b"PKG-bytes"
PKG = {"kind": "pkg", "package_id": "com.example.tool", "name": "Tool", "publisher": PUB,
       "url": "https://example.com/dl/tool-1.0.pkg", "sha256": hashlib.sha256(BLOB).hexdigest(), "size": str(len(BLOB))}
APP = {**PKG, "kind": "app", "url": "https://example.com/dl/Tool.zip"}
REMOVE = {"kind": "app_remove", "package_id": "com.example.tool", "name": "Tool", "publisher": PUB}

PKGUTIL_OK = f"""Package "com.example.tool.pkg":
   Status: signed by a developer certificate issued by Apple for distribution
   Notarization: trusted by the Apple notary service
   Signed with a trusted timestamp on: 2026-11-01 10:00:00 +0000
   Certificate Chain:
    1. Developer ID Installer: {PUB}
       Expires: 2030-01-01 00:00:00 +0000
       SHA256 Fingerprint:
           AB CD
       ------------------------------------------------------------------------
    2. Developer ID Certification Authority
    3. Apple Root CA
"""


def codesign_dv(ident="com.example.tool", team=TEAM, leaf=f"Developer ID Application: {PUB}", exe="Tool"):
    return (f"Executable=/x/Tool.app/Contents/MacOS/{exe}\nIdentifier={ident}\nFormat=app bundle with Mach-O thin\n"
            f"Authority={leaf}\nAuthority=Developer ID Certification Authority\nAuthority=Apple Root CA\n"
            f"TeamIdentifier={team}\n")


class Mac:
    """The fake OS: answers per tool; `ditto -x -k` / `ditto src dst` / `hdiutil attach` act on the tmp tree."""

    def __init__(self):
        self.calls, self.pkgutil, self.spctl, self.verify = [], PKGUTIL_OK, 0, 0
        self.dv = {}  # bundle dir name -> codesign -dv text (default: codesign_dv())
        self.archive = ["Tool.app"]  # what the zip / dmg holds at its top level
        self.pkginfo = b'<pkg-info identifier="com.example.tool"><payload/></pkg-info>'
        self.ls, self.as_nobody = "", []  # `ls -le` output; the argv run as nobody
        self.outside = None  # a zip with ../ or link-then-file: where it writes when NOT unpacked as nobody

    def _bundle(self, d: Path):
        (d / "Contents").mkdir(parents=True)
        (d / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.tool"}))

    def __call__(self, argv, nobody=False):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if nobody:
            self.as_nobody.append(argv)
        tool = argv[0]
        if tool == em.PKGUTIL and argv[1] == "--expand":
            (Path(argv[-1]) / "comp.pkg").mkdir(parents=True)
            (Path(argv[-1]) / "comp.pkg" / "PackageInfo").write_bytes(self.pkginfo)
            return 0, ""
        if tool == em.PKGUTIL:
            return 0, self.pkgutil
        if tool == em.SPCTL:
            return self.spctl, ""
        if tool == em.LS:
            return 0, self.ls
        if tool == em.DITTO and argv[1] == "-x":
            if self.outside is not None and not nobody:  # root following the archive's link: writes anywhere
                self.outside.write_text("pwned")
            for n in self.archive:
                self._bundle(Path(argv[-1]) / n)
            return 0, ""
        if tool == em.HDIUTIL and argv[1] == "attach":
            for n in self.archive:
                self._bundle(Path(argv[argv.index("-mountpoint") + 1]) / n)
            return 0, ""
        if tool == em.DITTO:
            import shutil
            shutil.copytree(argv[-2], argv[-1])
            return 0, ""
        if tool == em.CODESIGN and "--verify" in argv:
            return self.verify, ""
        if tool == em.CODESIGN:
            return 0, self.dv.get(Path(argv[-1]).name, codesign_dv())
        return 0, ""


@pytest.fixture
def mac(tmp_path, env, monkeypatch):  # noqa: F811
    c, clock, _ = env
    phone, dev, _ = pair(c)
    state = tmp_path / "helper-state.json"
    state.write_text(json.dumps({"devices": c.st["devices"]}), encoding="utf-8")
    d = tmp_path / "svc"
    d.mkdir()
    (d / "phones.json").write_text(json.dumps({dev: key_sha256(c.st["devices"][dev]["key"]["pub"])}))
    apps = tmp_path / "Applications"
    apps.mkdir()
    monkeypatch.setattr(em, "APPS", apps)
    monkeypatch.setattr(em, "UNPACK", tmp_path / "unpack")  # root 0711 on a Mac; outside the service's dir
    monkeypatch.setattr(em, "_root_dir", lambda d, mode: d.mkdir(exist_ok=True))
    monkeypatch.setattr(em, "_chown", lambda p, uid, gid: None)
    monkeypatch.setattr(em, "nobody_ids", lambda: (-2, -2))
    fake, ran, body = Mac(), [], {"b": BLOB}
    i = Installer(d, state, P256Verifier(), fetch=lambda url, dest: dest.write_bytes(body["b"]),
                  run=lambda argv: ran.append(argv) or 0, clock=clock, probe=fake)
    return c, phone, dev, i, fake, ran, body, apps


def signed(c, phone, dev, params):
    r = own(c, "approval_create", {"action": "admin_install", "params": params})
    return {"payload": r["payload"], "sig": phone.sign(r["payload"]), "device_id": dev, "params": dict(params)}


def events(i):
    return [json.loads(x)["event"] for x in i.audit_file.read_text(encoding="utf-8").splitlines()]


# ---------- params and the card ----------

@pytest.mark.parametrize("bad", [{"publisher": "Example Corp"}, {"publisher": "Example Corp (ab12cd34ef)"},
                                 {"publisher": "Example Corp (AB12)"}])
def test_mac_publisher_must_carry_the_team_id(bad):
    for p in (PKG, APP, REMOVE):
        with pytest.raises(Refused, match="TEAMID"):
            validate({**p, **bad})


def test_app_is_a_dmg_or_zip_and_remove_downloads_nothing():
    with pytest.raises(Refused, match="dmg or .zip"):
        validate({**APP, "url": "https://example.com/dl/Tool.pkg"})
    validate({**APP, "url": "https://example.com/dl/Tool.dmg"})
    with pytest.raises(Refused):
        validate({**REMOVE, "url": PKG["url"]})  # app_remove has exactly its own keys


def test_cards_name_the_bundle_id_and_team():
    assert summary(validate(REMOVE)) == ("Remove the app Tool (com.example.tool) by Example Corp (AB12CD34EF) "
                                         "from Applications, as administrator")
    assert summary(validate(APP)).startswith("Install Tool (com.example.tool) into Applications by Example "
                                             "Corp (AB12CD34EF) as administrator: from example.com/dl/Tool.zip")
    assert summary(validate(PKG)).startswith("Install Tool by Example Corp (AB12CD34EF) as administrator")


# ---------- pkg ----------

def test_pkg_installs_once_with_the_fixed_installer_argv(mac):
    c, phone, dev, i, fake, ran, _, _ = mac
    req = signed(c, phone, dev, PKG)
    assert i.handle(req) == {"package_id": "com.example.tool", "rc": 0}
    assert ran[0][:2] == [em.INSTALLER, "-pkg"] and ran[0][3:] == ["-target", "/"]
    assert [x[0] for x in fake.calls] == [em.PKGUTIL, em.SPCTL, em.PKGUTIL] and fake.calls[1][1:4] == ["--assess", "--type", "install"]
    assert events(i) == ["installed"] and not list(i.dir.glob("dl-*"))
    with pytest.raises(Refused, match="already used"):
        i.handle(req)
    assert len(ran) == 1


@pytest.mark.parametrize("out,why", [
    (PKGUTIL_OK.replace(PUB, "Other Corp (ZZ99ZZ99ZZ)"), "signed by 'Developer ID Installer: Other Corp"),
    (PKGUTIL_OK.replace(TEAM, "ZZ99ZZ99ZZ"), "not by"),  # same name, other team
    (PKGUTIL_OK.replace("a developer certificate issued by Apple for distribution", "a certificate trusted by Mac OS X"),
     "no valid Developer ID"),
    (PKGUTIL_OK.replace("    2. Developer", "    1. Developer ID Installer: Example Corp (AB12CD34EF)\n    2. Developer"),
     "no valid Developer ID"),  # two leaves: never pick one
    ("Package \"x.pkg\":\n   Status: no signature\n", "no valid Developer ID")])
def test_pkg_signer_must_be_the_approved_developer_id(mac, out, why):
    c, phone, dev, i, fake, ran, _, _ = mac
    fake.pkgutil = out
    with pytest.raises(Refused, match=why):
        i.handle(signed(c, phone, dev, PKG))
    assert ran == [] and events(i) == ["install_refused"]


def test_pkg_refused_when_gatekeeper_says_no_or_bytes_differ(mac):
    c, phone, dev, i, fake, ran, body, _ = mac
    fake.spctl = 3
    with pytest.raises(Refused, match="Gatekeeper"):
        i.handle(signed(c, phone, dev, PKG))
    fake.spctl, body["b"] = 0, b"PKG-bytez"
    with pytest.raises(Refused, match="hash or size"):
        i.handle(signed(c, phone, dev, PKG))
    assert ran == []


def test_unpinned_phone_and_param_swap_refused_before_any_check(mac):
    c, phone, dev, i, fake, ran, _, _ = mac
    req = signed(c, phone, dev, PKG)
    with pytest.raises(Refused, match="not this install"):
        i.handle({**req, "params": {**PKG, "publisher": "Other Corp (ZZ99ZZ99ZZ)"}})
    (i.dir / "phones.json").write_text("{}")
    with pytest.raises(Refused, match="admin pair"):
        i.handle(req)
    assert fake.calls == [] and ran == []


# ---------- app ----------

def test_app_from_a_zip_lands_in_applications_after_every_check(mac):
    c, phone, dev, i, fake, ran, _, apps = mac
    assert i.handle(signed(c, phone, dev, APP))["rc"] == 0
    assert (apps / "Tool.app" / "Contents" / "Info.plist").is_file()
    tools = [x[0] for x in fake.calls]
    assert tools.index(em.CODESIGN) < tools.index(em.SPCTL) and [em.CHOWN, "-R", "root:wheel"] in [x[:3] for x in fake.calls]
    assert ran == [] and not list(i.dir.glob("dl-*"))


def test_app_from_a_dmg_is_detached_again(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    p = {**APP, "url": "https://example.com/dl/Tool.dmg"}
    assert i.handle(signed(c, phone, dev, p))["rc"] == 0
    assert (apps / "Tool.app").is_dir()
    assert any(x[:2] == [em.HDIUTIL, "detach"] for x in fake.calls)
    attach = next(x for x in fake.calls if x[:2] == [em.HDIUTIL, "attach"])
    assert {"-nobrowse", "-readonly", "-noautoopen"} <= set(attach)


@pytest.mark.parametrize("dv,why", [
    (codesign_dv(team="ZZ99ZZ99ZZ"), "not the approved one"),
    (codesign_dv(ident="com.evil.tool"), "not the approved one"),
    (codesign_dv(leaf="Apple Development: Someone (AB12CD34EF)"), "not the approved one"),  # not Developer ID
    (codesign_dv(exe="Tool\nIdentifier=com.example.tool"), "does not verify"),  # a second Identifier line: refused
])
def test_app_signature_must_be_the_approved_bundle_and_team(mac, dv, why):
    c, phone, dev, i, fake, _, _, apps = mac
    fake.dv["Tool.app"] = dv
    with pytest.raises(Refused, match=why):
        i.handle(signed(c, phone, dev, APP))
    assert not (apps / "Tool.app").exists()


def test_app_refused_when_codesign_verify_or_gatekeeper_fails_or_two_apps(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake.verify = 1
    with pytest.raises(Refused, match="does not verify"):
        i.handle(signed(c, phone, dev, APP))
    fake.verify, fake.spctl = 0, 1
    with pytest.raises(Refused, match="Gatekeeper"):
        i.handle(signed(c, phone, dev, APP))
    fake.spctl, fake.archive = 0, ["Tool.app", "Helper.app"]
    with pytest.raises(Refused, match="exactly one app"):
        i.handle(signed(c, phone, dev, APP))
    assert list(apps.iterdir()) == []


def test_app_update_only_over_the_same_app(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake._bundle(apps / "Tool.app")
    (apps / "Tool.app" / "old-marker").write_text("1")
    orig = fake.__call__

    def probe(argv, **kw):  # the bundle moved aside as old.app is someone else's
        if argv[0] == em.CODESIGN and "--verify" not in argv and str(argv[-1]).endswith("old.app"):
            fake.calls.append([str(a) for a in argv])
            return 0, codesign_dv(ident="com.other.app")
        return orig(argv, **kw)
    i.probe = probe
    with pytest.raises(Refused, match="different app"):
        i.handle(signed(c, phone, dev, APP))
    assert (apps / "Tool.app" / "old-marker").exists()  # put back, untouched
    i.probe = fake
    assert i.handle(signed(c, phone, dev, APP))["rc"] == 0  # same id + team: replaced
    assert not (apps / "Tool.app" / "old-marker").exists()


def test_link_in_applications_is_never_followed(mac, tmp_path):
    c, phone, dev, i, fake, _, _, apps = mac
    other = tmp_path / "elsewhere.app"
    fake._bundle(other)
    try:
        os.symlink(other, apps / "Tool.app", target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    with pytest.raises(Refused, match="a link"):
        i.handle(signed(c, phone, dev, APP))
    assert (other / "Contents").is_dir()


# ---------- app_remove ----------

def test_remove_moves_the_one_matching_bundle_then_deletes_it(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake._bundle(apps / "Tool.app")
    (apps / "Other.app" / "Contents").mkdir(parents=True)
    (apps / "Other.app" / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.other"}))
    assert i.handle(signed(c, phone, dev, REMOVE))["rc"] == 0
    assert not (apps / "Tool.app").exists() and (apps / "Other.app").exists()
    signed_path = next(x for x in fake.calls if x[0] == em.CODESIGN)[-1]
    assert Path(signed_path).parent.parent == i.dir  # checked AFTER the move, inside the root-only dir
    assert events(i) == ["installed"] and json.loads(i.audit_file.read_text().splitlines()[0])["kind"] == "app_remove"


def test_remove_refused_for_another_team_and_puts_it_back(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake._bundle(apps / "Tool.app")
    orig = fake.__call__
    i.probe = lambda argv, **kw: (0, codesign_dv(team="ZZ99ZZ99ZZ")) if argv[0] == em.CODESIGN and "-dv" in argv else orig(argv, **kw)
    with pytest.raises(Refused, match="not removed"):
        i.handle(signed(c, phone, dev, REMOVE))
    assert (apps / "Tool.app" / "Contents" / "Info.plist").is_file()


def test_remove_needs_exactly_one_match(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    with pytest.raises(Refused, match="0 apps"):
        i.handle(signed(c, phone, dev, REMOVE))
    fake._bundle(apps / "Tool.app")
    fake._bundle(apps / "Tool copy.app")
    with pytest.raises(Refused, match="2 apps"):
        i.handle(signed(c, phone, dev, REMOVE))
    assert (apps / "Tool.app").exists() and (apps / "Tool copy.app").exists()


def test_bundle_id_ignores_odd_info_plists(tmp_path):
    a = tmp_path / "A.app"
    (a / "Contents").mkdir(parents=True)
    (a / "Contents" / "Info.plist").write_bytes(b"\0" * (em.MAX_PLIST + 1))
    assert em.bundle_id(a) == ""
    (a / "Contents" / "Info.plist").write_bytes(b"not a plist")
    assert em.bundle_id(a) == ""
    assert em.bundle_id(tmp_path / "missing.app") == ""


# ---------- the helper end to end (no url for a remove) ----------

def test_helper_spends_the_proof_for_a_remove(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake._bundle(apps / "Tool.app")
    c.installer = i.handle
    r = own(c, "approval_create", {"action": "admin_install", "params": REMOVE})
    own(c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone",
                                "key_id": phone.key_id, "sig": phone.sign(r["payload"])})
    assert code_of(own, c, "admin_install", {**REMOVE, "url": PKG["url"], "approval_id": r["id"]}) == "needs_approval"
    assert own(c, "admin_install", {**REMOVE, "approval_id": r["id"]})["started"]
    for _ in range(200):
        if any(e["kind"] == "admin_install_done" for e in c.events):
            break
        time.sleep(0.02)
    assert any(e["kind"] == "admin_install_done" and e["ok"] for e in c.events)
    assert not (apps / "Tool.app").exists()


# ---------- the service host and the helper's client ----------

def test_service_answers_only_the_helper_uid():
    from relay.helper import installsvc
    lst = [("r", "w", "owner", None), ("r", "w", "admin", None), ("r", "w", None, None)]
    assert [x[2] for x in installsvc.helper_only(iter(lst))] == ["helper", None, None]


def test_client_refuses_a_socket_root_did_not_make(monkeypatch, tmp_path):
    import stat as st
    from relay.helper import installsvc

    class S:
        def __init__(self, mode, uid):
            self.st_mode, self.st_uid = mode, uid
    good_dir, good_sock = S(st.S_IFDIR | 0o755, 0), S(st.S_IFSOCK | 0o666, 0)
    for d, s in ((S(st.S_IFDIR | 0o777, 0), good_sock), (S(st.S_IFDIR | 0o755, 501), good_sock),
                 (good_dir, S(st.S_IFSOCK | 0o666, 501)), (good_dir, S(st.S_IFREG | 0o666, 0))):
        monkeypatch.setattr(installsvc.os, "lstat", lambda p, d=d, s=s: d if p.name == "run" else s)
        with pytest.raises(ConnectionError, match="not root's"):
            installsvc.open_root_unix(str(tmp_path / "run" / "install.sock"))


def test_service_main_needs_the_mac_args(monkeypatch, tmp_path):
    from relay.helper import installsvc
    monkeypatch.setattr(installsvc.sys, "platform", "darwin")
    served = []
    monkeypatch.setattr(installsvc, "mac_serve", lambda a, inst: served.append((a, inst)) or 0)
    with pytest.raises(SystemExit):
        installsvc.main(["--data", str(tmp_path), "--helper-state", "s.json", "--sock", "/x/install.sock"])
    assert installsvc.main(["--data", str(tmp_path), "--helper-state", "s.json", "--helper-uid", "250",
                            "--sock", "/x/install.sock"]) == 0
    a, inst = served[0]
    assert a.helper_uid == 250 and inst.probe is installsvc.probe_noshell


# ---------- install_mac: the opt-in LaunchDaemon ----------

def test_admin_install_service_on_and_off(tmp_path):
    from relay.helper import install_mac as im
    from test_install_mac import Run
    lay = im.Layout(tmp_path)
    lay.inst_plist.parent.mkdir(parents=True)
    lay.inst_data.parent.mkdir(parents=True, exist_ok=True)
    r = Run()
    keys = im.admin_install_service(lay, True, 250, r)
    assert keys == {"install_addr": "/var/run/handby-install/install.sock", "install_data": "/var/db/handby-installer"}
    d = plistlib.loads(lay.inst_plist.read_bytes())
    assert "UserName" not in d and d["Label"] == "local.handby.installer"  # root
    assert d["ProgramArguments"] == [str(im.FRAMEWORK_PY), "-E", "-s", "-m", "relay.helper.installsvc", "--data",
                                     "/var/db/handby-installer", "--helper-state", "/var/db/handby/state.json",
                                     "--helper-uid", "250", "--sock", "/var/run/handby-install/install.sock"]
    assert ["chmod", "700", str(lay.inst_data)] in r.argv and lay.inst_data.is_dir()
    # a reinstall: pins gone (D1), spent ids + the audit log kept
    for f, v in (("phones.json", "{\"x\": \"y\"}"), ("used.json", "[\"a1\"]"), ("audit.jsonl", "{\"event\": \"installed\"}\n")):
        (lay.inst_data / f).write_text(v)
    im.admin_install_service(lay, True, 250, r)
    assert not (lay.inst_data / "phones.json").exists() and json.loads((lay.inst_data / "used.json").read_text()) == ["a1"]
    assert '"reinstalled"' in (lay.inst_data / "audit.jsonl").read_text()
    assert im.admin_install_service(lay, False, 250, r) == {} and not lay.inst_plist.exists()
    assert ["launchctl", "bootout", "system/local.handby.installer"] in r.argv


def test_install_mac_flag_is_off_by_default():
    import argparse
    from relay.helper import install_mac as im
    seen = {}
    im_install = im.install
    try:
        im.install = lambda a: seen.setdefault("a", a) or {"migrated": False}
        orig = im.os.geteuid if hasattr(im.os, "geteuid") else None
        im.os.geteuid = lambda: 0
        im.main(["--owner", "sam", "--home", "/h", "--source", "s", "--livekit-tar", "t"])
        assert seen["a"].admin_install is False
        seen.clear()
        im.main(["--owner", "sam", "--home", "/h", "--source", "s", "--livekit-tar", "t", "--admin-install"])
        assert seen["a"].admin_install is True
    finally:
        im.install = im_install
        if orig is None:
            del im.os.geteuid
        else:
            im.os.geteuid = orig
    assert isinstance(seen["a"], argparse.Namespace)


# ---------- the pkg: an option, OFF by default, that only root can turn on ----------

def test_pkg_choice_is_off_by_default_and_the_flag_is_root_only():
    build = (ROOT / "scripts" / "build_pkg.sh").read_text(encoding="utf-8")
    assert 'start_selected="false"' in build and "local.handby.admininstall" in build
    post = (ROOT / "scripts" / "macpkg" / "postinstall").read_text(encoding="utf-8")
    flag = (ROOT / "scripts" / "macpkg" / "admininstall" / "postinstall").read_text(encoding="utf-8")
    assert 'FLAG="/var/db/handby-admin-install.flag"' in post and 'FLAG="/var/db/handby-admin-install.flag"' in flag
    assert '--admin-install' in post and 'rm -f "$FLAG"' in post
    assert "sudo" not in flag and "read " not in flag  # it never asks for anything


# ---------- security review fixes (H1 H2 M1 L1 L2 L4) ----------

def _with_mode(monkeypatch, name, bits):
    """os.lstat as on a Mac where the entry called `name` carries `bits` (Windows can't make setuid files / FIFOs)."""
    real = em.os.lstat

    class St:
        def __init__(self, st, extra):
            self.st_mode, self.st_uid, self.st_nlink = (st.st_mode & ~0o170000) | extra, st.st_uid, st.st_nlink
    monkeypatch.setattr(em.os, "lstat", lambda p: St(real(p), bits) if Path(p).name == name else real(p))


@pytest.mark.parametrize("bits,why", [(0o100000 | 0o4000, "setuid"), (0o100000 | 0o2000, "setuid / setgid"),
                                      (0o010000, "not a file, folder or link")])
def test_setuid_setgid_or_odd_entries_refused(mac, monkeypatch, bits, why):
    c, phone, dev, i, fake, _, _, apps = mac
    orig = fake.__call__

    def probe(argv, nobody=False):  # the archive also holds Contents/MacOS/evil
        r = orig(argv, nobody)
        if argv[0] == em.DITTO:
            (Path(argv[-1]) / "Tool.app" / "Contents" / "evil").write_text("x")
        return r
    i.probe = probe
    _with_mode(monkeypatch, "evil", bits)
    with pytest.raises(Refused, match=why):
        i.handle(signed(c, phone, dev, APP))
    assert not (apps / "Tool.app").exists()


def test_acl_refused(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake.ls = "drwxr-xr-x  3 root  wheel  96 Tool.app\n 0: user:sam allow add_file,delete\n"
    with pytest.raises(Refused, match="ACL"):
        i.handle(signed(c, phone, dev, APP))
    assert not (apps / "Tool.app").exists()


def test_zip_unpacked_as_nobody_with_noacl_outside_the_service_dir(mac, tmp_path):
    c, phone, dev, i, fake, _, _, apps = mac
    fake.outside = tmp_path / "pwned-by-root"  # a link-then-file zip: harmless only because nobody unpacks it
    assert i.handle(signed(c, phone, dev, APP))["rc"] == 0
    assert not fake.outside.exists()
    (ditto,) = [x for x in fake.calls if x[0] == em.DITTO]
    assert ditto in fake.as_nobody and "--noacl" in ditto
    assert Path(ditto[-1]).parent.parent == tmp_path / "unpack" and i.dir not in Path(ditto[-1]).parents
    assert list((tmp_path / "unpack").iterdir()) == []  # the per-request box is gone


def test_dmg_signature_checked_before_attach_and_copied_out_as_nobody(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    p = {**APP, "url": "https://example.com/dl/Tool.dmg"}
    fake.dv["com.example.tool.dmg"] = codesign_dv(team="ZZ99ZZ99ZZ")  # the downloaded image's own signature
    with pytest.raises(Refused, match="disk image is not signed by team"):
        i.handle(signed(c, phone, dev, p))
    assert not any(x[:2] == [em.HDIUTIL, "attach"] for x in fake.calls)
    fake.dv.clear()
    assert i.handle(signed(c, phone, dev, p))["rc"] == 0
    verify_dmg = next(x for x in fake.calls if x[0] == em.CODESIGN)
    assert "--deep" not in verify_dmg and verify_dmg[-1].endswith("com.example.tool.dmg")
    assert [x for x in fake.as_nobody if x[0] == em.DITTO and "--noacl" in x]


def test_dmg_detached_even_when_its_content_is_refused(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake.archive = ["Tool.app", "Helper.app"]
    with pytest.raises(Refused, match="exactly one app"):
        i.handle(signed(c, phone, dev, {**APP, "url": "https://example.com/dl/Tool.dmg"}))
    assert any(x[:2] == [em.HDIUTIL, "detach"] for x in fake.calls)


def test_app_folder_must_be_the_approved_name(mac):
    c, phone, dev, i, fake, _, _, apps = mac
    fake.archive = ["Finder.app"]
    with pytest.raises(Refused, match="not 'Tool.app'"):
        i.handle(signed(c, phone, dev, APP))
    assert list(apps.iterdir()) == []


def test_control_characters_in_the_app_folder_refused(monkeypatch, tmp_path):
    class E:
        name = "Tool\x1b[2J.app"
        path = str(tmp_path) + "/" + name

        def is_dir(self, follow_symlinks=True):
            return True
    monkeypatch.setattr(em.os, "scandir", lambda d: [E()])
    with pytest.raises(Refused, match="control characters"):
        em._one_app(tmp_path, {"name": "Tool\x1b[2J"})


def test_relocatable_pkg_refused(mac):
    c, phone, dev, i, fake, ran, _, _ = mac
    fake.pkginfo = b'<pkg-info><relocate><bundle id="com.example.tool"/></relocate></pkg-info>'
    with pytest.raises(Refused, match="relocatable"):
        i.handle(signed(c, phone, dev, PKG))
    fake.pkginfo = b'<pkg-info><bundle id="com.example.tool" relocatable="true"/></pkg-info>'
    with pytest.raises(Refused, match="relocatable"):
        i.handle(signed(c, phone, dev, PKG))
    assert ran == []


def test_unpack_parent_must_be_roots(monkeypatch, tmp_path):
    import stat as st
    real = em.os.lstat

    class S:
        def __init__(self, mode, uid):
            self.st_mode, self.st_uid = mode, uid
    monkeypatch.setattr(em, "_chown", lambda p, uid, gid: None)
    for fake_st in (S(st.S_IFDIR | 0o711, 501), S(st.S_IFDIR | 0o777, 0), S(st.S_IFLNK | 0o755, 0)):
        monkeypatch.setattr(em.os, "lstat", lambda p, s=fake_st: s)
        with pytest.raises(Refused, match="not a root-owned dir"):
            em._root_dir(tmp_path / "unpack", 0o711)
    monkeypatch.setattr(em.os, "lstat", real)


# ---------- re-review: N1 hard links, N2 oversized PackageInfo, N3 purge ----------

def test_hard_linked_file_refused_before_the_chown(mac, monkeypatch):
    c, phone, dev, i, fake, _, _, apps = mac
    orig = fake.__call__

    def probe(argv, nobody=False):  # the archive holds Contents/MacOS/link, a hard link to an outside file
        r = orig(argv, nobody)
        if argv[0] == em.DITTO:
            (Path(argv[-1]) / "Tool.app" / "Contents" / "link").write_text("x")
        return r
    i.probe = probe
    real = em.os.lstat

    class St:
        def __init__(self, st):
            self.st_mode, self.st_uid, self.st_nlink = st.st_mode, st.st_uid, 2
    monkeypatch.setattr(em.os, "lstat", lambda p: St(real(p)) if Path(p).name == "link" else real(p))
    with pytest.raises(Refused, match="hard-linked"):
        i.handle(signed(c, phone, dev, APP))
    assert not any(x[0] == em.CHOWN for x in fake.calls)  # refused BEFORE root's chown -R touched anything
    assert not (apps / "Tool.app").exists()


def test_check_tree_runs_before_and_after_the_chown(mac, monkeypatch):
    c, phone, dev, i, fake, _, _, apps = mac
    order = []
    real = em.check_tree
    monkeypatch.setattr(em, "check_tree", lambda top, probe: order.append("check") or real(top, probe))
    orig = fake.__call__
    i.probe = lambda argv, nobody=False: (order.append("chown") if argv[0] == em.CHOWN else None) or orig(argv, nobody)
    assert i.handle(signed(c, phone, dev, APP))["rc"] == 0
    assert order == ["check", "chown", "check"]


def test_oversized_packageinfo_refused_not_truncated(mac):
    c, phone, dev, i, fake, ran, _, _ = mac
    fake.pkginfo = b"<pkg-info>" + b" " * em.MAX_PLIST + b"<relocate/></pkg-info>"
    with pytest.raises(Refused, match="too large"):
        i.handle(signed(c, phone, dev, PKG))
    assert ran == []


def test_purge_removes_the_unpack_dir(tmp_path):
    import argparse
    from relay.helper import install_mac as im
    from test_install_mac import Run
    lay = im.Layout(tmp_path)
    for d in (lay.unpack, lay.inst_data):
        (d / "leftover").mkdir(parents=True)
    im.remove(argparse.Namespace(purge=False, home=None), Run(), root=tmp_path)
    assert lay.unpack.exists()
    im.remove(argparse.Namespace(purge=True, home=None), Run(), root=tmp_path)
    assert not lay.unpack.exists() and not lay.inst_data.exists()
    assert str(lay.unpack).replace("\\", "/").endswith(em.UNPACK.as_posix())
