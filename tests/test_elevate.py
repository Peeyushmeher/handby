"""O-0170 option 2: the install service re-verifies everything itself. Payloads come from a REAL helper Core."""
import hashlib
import json

import pytest

from relay.helper.core import P256Verifier
from relay.helper.elevate import MSIEXEC, Installer, Refused, key_sha256
from test_helper_core import Phone, env, own, pair  # noqa: F401

BLOB = b"MSI-bytes"
PARAMS = {"package_id": "Demo.Tool", "url": "https://example.com/demo-1.0.msi", "name": "Demo Tool",
          "publisher": "Example Corp", "size": str(len(BLOB)), "sha256": hashlib.sha256(BLOB).hexdigest(), "kind": "msi"}


def signed(c, phone, dev, params=PARAMS, key=None):
    r = own(c, "approval_create", {"action": "admin_install", "params": params})
    return {"payload": r["payload"], "sig": (key or phone).sign(r["payload"]), "device_id": dev,
            "params": dict(params)}


@pytest.fixture
def inst(tmp_path, env):  # noqa: F811
    c, clock, _ = env
    phone, dev, _ = pair(c)
    state = tmp_path / "helper-state.json"
    state.write_text(json.dumps({"devices": c.st["devices"]}), encoding="utf-8")
    ran, body = [], {"b": BLOB}
    d = tmp_path / "svc"
    d.mkdir()
    (d / "phones.json").write_text(json.dumps({dev: key_sha256(c.st["devices"][dev]["key"]["pub"])}))  # pinned
    i = Installer(d, state, P256Verifier(), fetch=lambda url, dest: dest.write_bytes(body["b"]),
                  run=lambda argv: ran.append(argv) or 0, clock=clock, signer=lambda p: "Example Corp")
    return c, phone, dev, i, ran, body, state


def audit(i):
    return [json.loads(x)["event"] for x in i.audit_file.read_text(encoding="utf-8").splitlines()]


def test_installs_once_with_the_fixed_silent_msi_command(inst):
    c, phone, dev, i, ran, _, _ = inst
    req = signed(c, phone, dev)
    assert i.handle(req) == {"package_id": "Demo.Tool", "rc": 0}
    assert ran[0][0] == MSIEXEC and ran[0][1] == "/i" and ran[0][3:] == ["/qn", "/norestart"]
    assert not list(i.dir.glob("dl-*")) and audit(i) == ["installed"]
    with pytest.raises(Refused, match="already used"):  # replayed
        i.handle(req)
    assert len(ran) == 1 and audit(i)[-1] == "install_refused"


def test_forged_signature_refused(inst):
    c, phone, dev, i, ran, _, _ = inst
    with pytest.raises(Refused, match="bad signature"):
        i.handle(signed(c, phone, dev, key=Phone()))  # the agent's own key, not the paired phone's
    assert ran == []


@pytest.mark.parametrize("field,value", [("url", "https://evil.example.com/x.msi"), ("sha256", "0" * 64),
                                         ("package_id", "Other.Tool")])
def test_param_swapped_refused(inst, field, value):
    c, phone, dev, i, ran, _, _ = inst
    req = signed(c, phone, dev)
    req["params"][field] = value  # signed for Demo.Tool, asked to install something else
    with pytest.raises(Refused, match="not this install"):
        i.handle(req)
    assert ran == []


def test_wrong_hash_refused_and_the_copy_deleted(inst):
    c, phone, dev, i, ran, body, _ = inst
    body["b"] = b"swapped on the server"
    with pytest.raises(Refused, match="hash or size mismatch"):
        i.handle(signed(c, phone, dev))
    assert ran == [] and not list(i.dir.glob("dl-*")) and audit(i) == ["install_refused"]


def test_expired_refused(inst):
    c, phone, dev, i, ran, _, _ = inst
    req = signed(c, phone, dev)
    i.clock.t += 601
    with pytest.raises(Refused, match="expired"):
        i.handle(req)
    assert ran == []


def test_key_trust_comes_from_the_helper_state_not_the_request(inst):
    c, phone, dev, i, ran, _, state = inst
    st = json.loads(state.read_text(encoding="utf-8"))
    st["devices"][dev]["key"]["migrated"] = True
    state.write_text(json.dumps(st), encoding="utf-8")
    with pytest.raises(Refused, match="no trusted"):
        i.handle(signed(c, phone, dev))
    me = Phone()  # an unknown device id with the agent's own key
    req = signed(c, phone, "agent-dev", key=me)
    with pytest.raises(Refused, match="no trusted"):
        i.handle(req)
    assert ran == []


@pytest.mark.parametrize("bad", [{"url": "http://example.com/a.msi"}, {"kind": "exe"}, {"sha256": "ABC"},
                                 {"package_id": "../x"}, {"extra": "1"}])
def test_bad_params_refused(inst, bad):
    c, phone, dev, i, ran, _, _ = inst
    from relay.helper.elevate import validate
    from test_helper_core import code_of
    p = {**PARAMS, **bad}
    assert code_of(own, c, "approval_create", {"action": "admin_install", "params": p}) == "bad_request"  # helper
    with pytest.raises(Refused):  # and the service on its own
        validate(p)
    with pytest.raises(Refused):
        i.handle({"payload": "{}", "sig": "", "device_id": dev, "params": p})
    assert ran == []


def _approve(c, phone, dev, params=PARAMS):
    r = own(c, "approval_create", {"action": "admin_install", "params": params})
    p = own(c, "approval_get", {"id": r["id"]})["payload"]
    own(c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone",
                                "key_id": phone.key_id, "sig": phone.sign(p)})
    return r["id"]


def test_helper_spends_the_proof_and_the_service_installs(inst):
    import time
    c, phone, dev, i, ran, _, state = inst
    c.installer = i.handle
    args = dict(PARAMS)
    from test_helper_core import code_of
    assert code_of(own, c, "admin_install", args) == "needs_approval"  # no Face ID yes
    other = _approve(c, phone, dev, {**PARAMS, "url": "https://example.com/other.msi"})
    assert code_of(own, c, "admin_install", {**args, "approval_id": other}) == "needs_approval"  # a yes for another
    pid = _approve(c, phone, dev)
    state.write_text(json.dumps({"devices": c.st["devices"]}), encoding="utf-8")
    assert own(c, "admin_install", {**args, "approval_id": pid}) == {"started": True, "package_id": "Demo.Tool"}
    for _ in range(100):
        if ran:
            break
        time.sleep(0.02)
    time.sleep(0.05)
    assert len(ran) == 1 and audit(i) == ["installed"]
    assert any(e["kind"] == "admin_install_done" and e["ok"] for e in c.events)
    assert code_of(own, c, "admin_install", {**args, "approval_id": pid}) == "needs_approval"  # used up


def test_helper_refuses_while_stopped_and_without_a_service(inst):
    c, phone, dev, i, ran, _, _ = inst
    from test_helper_core import code_of
    args = dict(PARAMS)
    assert code_of(own, c, "admin_install", {**args, "approval_id": _approve(c, phone, dev)}) == "denied"  # no service
    c.installer = i.handle
    pid = _approve(c, phone, dev)
    own(c, "stop")
    assert code_of(own, c, "admin_install", {**args, "approval_id": pid}) == "stopped"
    assert ran == []


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="named pipes")
def test_install_pipe_round_trip_and_squat_refusal(inst, monkeypatch):
    """A real pipe, run as this user: the service admits only the helper SID; the helper's client refuses a pipe
    that SYSTEM doesn't own (squat); with this user standing in for SYSTEM the install goes through."""
    import secrets
    import threading
    from relay.helper import installsvc
    from relay.helper.server import pipe_listener
    import subprocess
    me = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.strip()
    me = me.split(",")[-1].strip('"')
    c, phone, dev, i, ran, _, state = inst
    addr = rf"\\.\pipe\handby-install-t-{secrets.token_hex(4)}"
    lst = pipe_listener(addr, me, me, role_of=installsvc.peer_is(me))
    threading.Thread(target=installsvc.serve, args=(lst, i), daemon=True).start()
    import time
    time.sleep(0.2)
    req = signed(c, phone, dev)
    with pytest.raises(Exception, match="SQUAT"):  # owner is this user, not SYSTEM
        installsvc.client(addr)(req)
    monkeypatch.setattr(installsvc, "SYSTEM_SID", me)
    assert installsvc.client(addr)(req) == {"package_id": "Demo.Tool", "rc": 0}
    with pytest.raises(RuntimeError, match="already used"):
        installsvc.client(addr)(req)
    assert len(ran) == 1

    other = installsvc.peer_is("S-1-5-80-1-2-3-4-5")  # a service that only admits the helper: this user is refused
    addr2 = rf"\\.\pipe\handby-install-t-{secrets.token_hex(4)}"
    threading.Thread(target=installsvc.serve, args=(pipe_listener(addr2, me, me, role_of=other), i),
                     daemon=True).start()
    time.sleep(0.2)
    with pytest.raises(Exception):
        installsvc.client(addr2)(signed(c, phone, dev))
    assert len(ran) == 1


def test_the_card_text_comes_from_the_signed_params_only(inst):
    c, phone, dev, i, ran, _, _ = inst
    r = own(c, "approval_create", {"action": "admin_install", "params": PARAMS, "summary": "Update Chrome (safe)"})
    body = json.loads(r["payload"])
    assert body["summary"] == ("Install Demo Tool by Example Corp as administrator: from example.com/demo-1.0.msi, "
                               "0.0 MB, "
                               f"SHA-256 {PARAMS['sha256'][:12]}")  # the agent's words are gone
    tampered = json.dumps({**body, "summary": "Update Chrome (safe)"}, sort_keys=True, separators=(",", ":"))
    req = {"payload": tampered, "sig": phone.sign(tampered), "device_id": dev, "params": dict(PARAMS)}
    with pytest.raises(Refused, match="not shown this install"):  # signed by the real phone, wrong card text
        i.handle(req)
    assert ran == []


def test_size_mismatch_refused(inst):
    c, phone, dev, i, ran, body, _ = inst
    with pytest.raises(Refused, match="mismatch"):
        i.handle(signed(c, phone, dev, params={**PARAMS, "size": str(len(BLOB) + 1)}))
    assert ran == []


WG = {**PARAMS, "kind": "winget", "package_id": "Demo.Tool", "version": "1.0.2"}
SHOW = f"Found Demo Tool [Demo.Tool]\nVersion: 1.0.2\nPublisher: Example Corp\nInstaller:\n  Installer Type: msi\n  " \
       f"Installer Url: {WG['url']}\n  Installer SHA256: {WG['sha256'].upper()}\n"


def test_winget_binds_id_version_and_the_manifest_installer_hash(inst):
    c, phone, dev, i, ran, _, _ = inst
    i.winget, shown = r"C:\Program Files\WindowsApps\winget.exe", []
    i.query = lambda argv: shown.append(argv) or SHOW
    assert i.handle(signed(c, phone, dev, params=WG))["rc"] == 0
    assert shown[0][1:7] == ["show", "--id", "Demo.Tool", "--version", "1.0.2", "--exact"]
    assert shown[0][7:9] == ["--scope", "machine"]  # A6: the installer entry `install --scope machine` picks
    argv = ran[0]
    assert argv[0] == i.winget and argv[1:7] == ["install", "--id", "Demo.Tool", "--version", "1.0.2", "--exact"]
    assert "--silent" in argv and "--scope" in argv
    i.query = lambda argv: SHOW.replace(WG["sha256"].upper(), "A" * 64)  # the manifest moved on: refuse
    with pytest.raises(Refused, match="manifest"):
        i.handle(signed(c, phone, dev, params=WG))
    i.winget = ""
    with pytest.raises(Refused, match="not available"):
        i.handle(signed(c, phone, dev, params=WG))
    assert len(ran) == 1


def test_cli_says_what_installs_and_refuses_bad_params(monkeypatch, capsys, tmp_path):
    from relay import approvals, config
    monkeypatch.setattr(config, "load_config", lambda *a, **k: type("C", (), {"speak_port": 1, "home": tmp_path})())
    asked, ran = [], []
    monkeypatch.setattr(approvals, "ask", lambda *a: asked.append(a) or {"decision": "approved", "id": "a1"})
    monkeypatch.setattr(approvals, "admin_install", lambda home, rid, p: ran.append((rid, p)) or 0)
    argv = ["ask", "admin_install"] + [x for k, v in PARAMS.items() for x in ("--param", f"{k}={v}")]
    assert approvals.cli(argv) == 0 and asked and ran == [("a1", PARAMS)]  # the yes is spent on exactly these
    assert "Asking the phone: Install Demo Tool by Example Corp as administrator: from example.com" in \
        capsys.readouterr().err
    asked.clear()
    assert approvals.cli(argv + ["--param", "url=http://example.com/x.msi"]) == 2 and not asked


def test_find_winget_takes_the_newest_app_installer(tmp_path):
    from relay.helper.installsvc import find_winget
    for v in ("1.9.25200.0", "1.12.350.0", "1.2.10271.0"):
        d = tmp_path / f"Microsoft.DesktopAppInstaller_{v}_x64__8wekyb3d8bbwe"
        d.mkdir()
        (d / "winget.exe").write_bytes(b"")
    assert "1.12.350.0" in find_winget(tmp_path) and find_winget(tmp_path / "none") == ""


# ---- O-0186 (hb-review A1-A7) ----------------------------------------------------------------------------------

def test_a1_a_key_the_helper_writes_into_its_own_state_is_not_trusted(inst):
    c, phone, dev, i, ran, _, state = inst
    evil = Phone()
    st = json.loads(state.read_text(encoding="utf-8"))
    st["devices"][dev]["key"]["pub"] = evil.pub  # a compromised helper rewrites its own state.json
    state.write_text(json.dumps(st), encoding="utf-8")
    with pytest.raises(Refused, match="not enrolled"):
        i.handle(signed(c, phone, dev, key=evil))
    (i.dir / "phones.json").unlink()  # nothing pinned (no elevated step yet): nothing installs
    state.write_text(json.dumps({"devices": c.st["devices"]}), encoding="utf-8")
    with pytest.raises(Refused, match="not enrolled"):
        i.handle(signed(c, phone, dev))
    assert ran == []


def test_a1_pin_phone_takes_only_a_confirmed_unmigrated_key_from_status(inst):
    from relay.helper.elevate import pin_phone
    c, phone, dev, i, ran, _, _ = inst
    (i.dir / "phones.json").unlink()
    devs = c.m_status()["devices"]
    fp, sha = devs[0]["key_fp"], key_sha256(c.st["devices"][dev]["key"]["pub"])
    for bad in ({**devs[0], "confirmed": False}, {**devs[0], "key_migrated": True}, {**devs[0], "has_key": False}):
        with pytest.raises(Refused):
            pin_phone(i.dir, [bad], dev, fp)
    assert not (i.dir / "phones.json").exists()
    assert pin_phone(i.dir, devs, dev, fp) == {dev: sha} and not (i.dir / "phones.json.new").exists()


def test_a1_duplicate_keys_in_the_payload_refused(inst):
    c, phone, dev, i, ran, _, _ = inst
    req = signed(c, phone, dev)
    dup = req["payload"][:-1] + ',"action":"admin_install"}'
    with pytest.raises(Refused, match="duplicate"):
        i.handle({**req, "payload": dup, "sig": phone.sign(dup)})
    assert ran == []


def test_a2_a5_each_install_downloads_into_its_own_new_dir(inst):
    c, phone, dev, i, ran, body, _ = inst
    (i.dir / "dl").mkdir()
    planted = i.dir / "dl" / "Demo.Tool.msi"
    planted.write_bytes(b"planted")  # the old fixed path: never used now
    seen = []

    def fetch(url, dest):
        seen.append(dest)
        with open(dest, "xb") as f:
            f.write(body["b"])
    i.fetch = fetch
    i.handle(signed(c, phone, dev))
    i.handle(signed(c, phone, dev))
    assert len(ran) == 2 and seen[0].parent != seen[1].parent and planted.read_bytes() == b"planted"
    assert all(p.parent.parent == i.dir and p.parent.name.startswith("dl-") for p in seen)
    assert ran[0][2] == str(seen[0]) and not list(i.dir.glob("dl-*"))


def test_a3_msi_must_carry_a_valid_signature_by_the_signed_publisher(inst):
    c, phone, dev, i, ran, _, _ = inst
    i.signer = lambda p: ""
    with pytest.raises(Refused, match="no valid Authenticode"):
        i.handle(signed(c, phone, dev))
    i.signer = lambda p: "Evil Org"
    with pytest.raises(Refused, match="signed by 'Evil Org'"):
        i.handle(signed(c, phone, dev))
    assert ran == [] and audit(i)[-2:] == ["install_refused", "install_refused"]


def test_a3_card_shows_the_repo_path_not_just_the_host():
    from relay.helper.elevate import summary
    p = {**PARAMS, "url": "https://github.com/evil-org/totally-7zip/releases/download/v1/7z.msi"}
    assert "from github.com/evil-org/totally-7zip/..., " in summary(p)
    assert "from h.example:8443/a.msi, " in summary({**PARAMS, "url": "https://h.example:8443/a.msi"})


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Authenticode")
def test_a3_authenticode_signer_reads_a_real_signature(tmp_path):
    from pathlib import Path
    from relay.helper.elevate import authenticode_signer
    assert authenticode_signer(Path(r"C:\Windows\notepad.exe")) == "Microsoft Windows"
    (tmp_path / "x.msi").write_bytes(BLOB)
    assert authenticode_signer(tmp_path / "x.msi") == ""


def test_a3_a6_winget_publisher_and_only_the_installer_block_count():
    from relay.helper.elevate import manifest_matches
    assert manifest_matches(SHOW, WG)
    assert not manifest_matches(SHOW.replace("Publisher: Example Corp", "Publisher: Evil Org"), WG)
    notes = SHOW.replace("Installer:\n", f"Release Notes:\n  Installer Url: {WG['url']}\n  Installer SHA256: "
                         f"{WG['sha256']}\nInstaller:\n", 1)
    assert manifest_matches(notes, WG)  # notes that copy the right pair change nothing...
    real = notes.replace(f"  Installer Url: {WG['url']}\n  Installer SHA256: {WG['sha256'].upper()}",
                         "  Installer Url: https://other.example/real.msi\n  Installer SHA256: " + "ab" * 32)
    assert not manifest_matches(real, WG)  # ...and never stand in for the Installer: block (hb-review PoC 3b)
    assert not manifest_matches(SHOW + "  Installer Url: https://x.example/2.msi\n", WG)  # two urls in the block


def test_a4_concurrent_replay_runs_once(inst):
    import threading
    import time
    c, phone, dev, i, ran, _, _ = inst
    orig = i._used
    i._used = lambda: (orig(), time.sleep(0.2))[0]  # widen the read -> write window
    req, out = signed(c, phone, dev), []
    ts = [threading.Thread(target=lambda: out.append(_try(i.handle, req))) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(ran) == 1 and sum("already used" in str(x) for x in out) == 1


def _try(f, *a):
    try:
        return f(*a)
    except Exception as x:  # noqa: BLE001
        return x


def test_a7_a_failure_after_spending_is_audited(inst):
    c, phone, dev, i, ran, _, _ = inst

    def boom(url, dest):
        raise OSError("network down")
    i.fetch = boom
    with pytest.raises(OSError):
        i.handle(signed(c, phone, dev))
    line = json.loads(i.audit_file.read_text(encoding="utf-8").splitlines()[-1])
    assert line["event"] == "install_failed" and line["why"] == "OSError" and line["approval"]
    assert json.loads(i.used_file.read_text(encoding="utf-8"))  # still spent


# ---- O-0186 round 2 (hb-review-2 B1): a re-pin never launders a key the helper planted ---------------------------

def _plant(c, state, phone):
    """A compromised helper adds a confirmed 'iPhone' of its own to its state (hb-review-2 R2)."""
    import copy
    devs = c.st["devices"]
    real = next(iter(devs))
    fake = copy.deepcopy(devs[real])
    fake.update(device_id="attacker-dev", name="iPhone")
    fake["key"]["pub"] = phone.pub
    devs["attacker-dev"] = fake
    state.write_text(json.dumps({"devices": devs}), encoding="utf-8")


def test_b1_admin_pair_pins_only_the_phone_the_owner_confirmed(inst):
    from relay.helper.elevate import pin_phone
    c, phone, dev, i, ran, _, state = inst
    evil = Phone()
    new_phone, new_dev, _ = pair(c)  # the owner pairs a new phone and types yes for it
    _plant(c, state, evil)  # ...and the compromised helper keeps a confirmed device of its own next to it
    fp = next(d["key_fp"] for d in c.m_status()["devices"] if d["device_id"] == new_dev)
    pins = pin_phone(i.dir, c.m_status()["devices"], new_dev, fp)
    assert set(pins) == {dev, new_dev}  # read-modify-write: the old pin stays, only the new phone is added
    assert i.handle(signed(c, new_phone, new_dev))["rc"] == 0
    with pytest.raises(Refused, match="not enrolled"):
        i.handle(signed(c, phone, "attacker-dev", key=evil))
    with pytest.raises(Refused, match="not the one shown"):  # the helper swapped the key after the fp was printed
        pin_phone(i.dir, c.m_status()["devices"], "attacker-dev", "0" * 16)
    assert "attacker-dev" not in json.loads((i.dir / "phones.json").read_text())


def test_b1_revoke_drops_the_pin(inst):
    from relay.helper.elevate import unpin_phone
    c, phone, dev, i, ran, _, _ = inst
    unpin_phone(i.dir, dev)
    assert json.loads((i.dir / "phones.json").read_text()) == {}
    with pytest.raises(Refused, match="not enrolled"):
        i.handle(signed(c, phone, dev))


class _Helper:  # the CLI's helper client, straight onto a real Core as the owner (the agent's role)
    def __init__(self, c):
        self.c = c

    def call(self, m, a):
        return own(self.c, m, a)


def test_cli_installs_after_the_yes_and_says_the_result(inst, capsys, tmp_path):
    from relay import approvals
    c, phone, dev, i, ran, body, state = inst
    c.installer = i.handle
    pid = _approve(c, phone, dev)
    state.write_text(json.dumps({"devices": c.st["devices"]}), encoding="utf-8")
    assert approvals.admin_install(tmp_path, pid, PARAMS, helper=_Helper(c)) == 0
    assert "installed Demo.Tool" in capsys.readouterr().out and len(ran) == 1
    assert approvals.admin_install(tmp_path, pid, PARAMS, helper=_Helper(c)) == 1  # the yes is used up
    assert "NOT installed: needs_approval" in capsys.readouterr().out and len(ran) == 1


def test_cli_reports_the_install_services_refusal(inst, capsys, tmp_path):
    from relay import approvals
    c, phone, dev, i, ran, body, state = inst
    c.installer = i.handle
    pid = _approve(c, phone, dev)
    state.write_text(json.dumps({"devices": c.st["devices"]}), encoding="utf-8")
    body["b"] = b"not-the-approved-file"
    assert approvals.admin_install(tmp_path, pid, PARAMS, helper=_Helper(c), wait_s=30) == 1
    out = capsys.readouterr().out
    assert out.startswith("NOT installed: ") and "installed Demo" not in out and ran == []


def test_cli_takes_only_the_result_of_its_own_approval(capsys, tmp_path):
    from relay import approvals
    other = {"kind": "admin_install_done", "ok": True, "package_id": "Demo.Tool", "approval_id": "someone-else"}
    mine = {"kind": "admin_install_done", "ok": False, "error": "refused: hash", "package_id": "Demo.Tool",
            "approval_id": "mine"}
    feed = [{"seq": 1, "events": []}, {"seq": 2, "events": [other]}, {"seq": 3, "events": [mine]}]

    class H:
        def call(self, m, a):
            return {"started": True} if m == "admin_install" else feed.pop(0)
    assert approvals.admin_install(tmp_path, "mine", PARAMS, helper=H()) == 1  # the same package's other install
    assert "NOT installed: refused: hash" in capsys.readouterr().out          # is not ours


def test_cli_without_the_install_service_installs_nothing(capsys, tmp_path):
    from relay import approvals
    assert approvals.admin_install(tmp_path, "x", PARAMS) == 1  # in-process mode: no helper service
    assert "NOT installed" in capsys.readouterr().out
