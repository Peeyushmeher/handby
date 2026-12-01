"""O-0220: the Setup screen's "Allow computer control" step. The Mac calls are ctypes into Apple frameworks and can't
run here: a fake stands in for them. What only a Mac can show is listed in .boss/o0220/BUILD.md."""
import asyncio
import json
import re
import shutil
import socket
import subprocess
import time
import types

import pytest
from aiohttp.test_utils import TestClient, TestServer

from relay import card, macprobe, main, permissions as P, setup
from relay.config import Config, NetworkConfig
from helper_stub import HelperStub


@pytest.fixture(autouse=True)
def clean():
    for d in (P._last, P._busy, P._cache, P._asked_at):
        d.clear()
    yield
    for d in (P._last, P._busy, P._cache, P._asked_at):
        d.clear()


def test_the_browsers_are_the_ones_card_py_scripts():
    """No Finder (nothing scripts it); every browser card.py reads the address of gets its consent box asked."""
    names = set(re.findall(r'"([^"]+)"', card.BROWSER_URL.split("else if a is in")[1].split("then")[0]))
    names |= {"Safari", "Safari Technology Preview"}
    assert names == {n for n, _ in P.BROWSERS}
    assert "Finder" not in str(P.targets())


def test_installed_browsers_safari_always_others_when_present(tmp_path):
    (tmp_path / "Arc.app").mkdir()
    assert [n for n, _ in P.installed_browsers([tmp_path])] == ["Safari", "Arc"]
    assert P.targets([tmp_path])[0] == P.SYSTEM_EVENTS


def fake_probe(ax=False, screen=False, ae=None, calls=None):
    def probe(argv, timeout=10):
        if calls is not None:
            calls.append(argv)
        return {"ax": ax, "screen": screen, "ae": {b: (ae or {}).get(b, -600) for b in argv[1:]}}
    return probe


def test_mac_status_rows_and_ready(tmp_path):
    se, sf = P.SYSTEM_EVENTS[1], "com.apple.Safari"

    def st(*a, **k):
        P._cache.clear()
        return P.mac_status([tmp_path], fake_probe(*a, **k))
    s0 = st()
    assert s0["platform"] == "darwin" and s0["accessibility"] is False and s0["screen"] is False and not s0["ready"]
    assert [a["state"] for a in s0["automation"]] == ["not_running", "not_running"] and "unknown" not in s0
    assert s0["files"] is None and s0["screenshot"] is None and not s0["asked_screen"]
    s1 = st(True, True, {se: 0, sf: -1744})
    assert [a["state"] for a in s1["automation"]] == ["ok", "ask"] and not s1["ready"]
    assert st(True, True, {se: 0, sf: -1743})["automation"][1]["state"] == "denied"
    assert st(True, True, {se: 0, sf: 0})["ready"]
    # a target that isn't running can't be checked: the last Ask's answer stands in for it
    P._last["ae:" + sf] = "ok"
    assert st(True, True, {se: 0})["ready"]
    # files, the screenshot test and App Management never block "ready" (no check exists without prompting)
    P._last["files"] = False
    assert st(True, True, {se: 0})["ready"]


def test_a_failed_probe_reads_unknown_never_crashes(tmp_path):
    """Security review fix 1: no answer from the probe = unknown rows, not ready, no exception."""
    for bad in (None, {"ax": "yes", "screen": 1, "ae": "x"}):
        P._cache.clear()
        st = P.mac_status([tmp_path], lambda argv, timeout=10: bad)
        assert st["accessibility"] is None and st["screen"] is None and not st["ready"]
        assert {a["state"] for a in st["automation"]} == {"unknown"}
    P._cache.clear()
    assert P.mac_status([tmp_path], lambda argv, timeout=10: None)["unknown"] is True


def test_probe_runs_isolated_and_survives_a_native_crash_and_a_hang(tmp_path, monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw["timeout"]))
        return types.SimpleNamespace(returncode=0, stdout='noise\n{"ax": true}\n')
    assert P.probe(["check", "com.apple.Safari"], run=run) == {"ax": True}
    assert seen[0][0][1:] == ["-I", str(P.PROBE), "check", "com.apple.Safari"] and seen[0][1] == 10
    for out in ((-11, ""), (0, ""), (0, "not json"), (0, "[1]")):  # -11: SIGSEGV in the child
        assert P.probe(["check"], run=lambda argv, **kw: types.SimpleNamespace(returncode=out[0], stdout=out[1])) is None

    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    assert P.probe(["check"], run=hang) is None
    # for real: a child that aborts (a native crash) and one that hangs past the timeout
    crash = tmp_path / "crash.py"
    crash.write_text("import os\nos.abort()\n")
    monkeypatch.setattr(P, "PROBE", crash)
    assert P.probe(["check"]) is None
    slow = tmp_path / "slow.py"
    slow.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(P, "PROBE", slow)
    t = time.monotonic()
    assert P.probe(["check"], timeout=1) is None and time.monotonic() - t < 10


def test_mac_status_is_cached_5_s(tmp_path):
    calls = []
    for _ in range(3):
        P.mac_status([tmp_path], fake_probe(calls=calls))
    assert len(calls) == 1
    P._cache["mac"] = (P._cache["mac"][0] - P.MAC_CACHE_S - 1, P._cache["mac"][1])
    P.mac_status([tmp_path], fake_probe(calls=calls))
    assert len(calls) == 2


def test_macprobe_commands():
    class M:
        def ax_trusted(self): return True
        def screen_ok(self): return False
        def ae_state(self, b): return -1743
        def ax_prompt(self): return False
        def screen_request(self): return True
    assert macprobe.run(["check", "com.apple.Safari"], M()) == {"ax": True, "screen": False,
                                                                "ae": {"com.apple.Safari": -1743}}
    assert macprobe.run(["ask", "accessibility"], M()) == {"result": False}
    assert macprobe.run(["ask", "screen"], M()) == {"result": True}
    for bad in (["check", 'x" ; rm'], ["ask", "files"], ["nope"], []):
        with pytest.raises(ValueError):
            macprobe.run(bad, M())
    src = (P.PROBE).read_text(encoding="utf-8")
    assert "from relay" not in src and "import relay" not in src  # -I: stdlib only


def test_status_is_empty_on_linux(monkeypatch):
    monkeypatch.setattr(P.sys, "platform", "linux")
    monkeypatch.setattr(P, "on_mac", lambda: False)
    assert P.status() == {}


def test_win_status():
    def run(out, rc=0):
        return lambda argv, **kw: (argv == ["sc.exe", "query", "HandbyInstaller"] or pytest.fail(argv)) and \
            types.SimpleNamespace(returncode=rc, stdout=out)

    def fresh(mode, r):
        P._cache.clear()
        return P.win_status(mode, r)
    st = fresh("service", run("STATE : 4  RUNNING"))
    assert st["helper"] and st["admin_service"] and st["ready"] and st["pair_cmd"] == "handby admin pair"
    assert "-AdminInstall" in st["install_cmd"]
    assert not fresh("service", run("STATE : 1  STOPPED"))["ready"]
    assert not fresh("service", run("", 1060))["admin_service"]  # 1060: no such service
    st = fresh("inprocess", run("RUNNING"))
    assert not st["helper"] and not st["ready"]


def test_win_status_runs_sc_at_most_every_30_s():
    n = []
    run = lambda argv, **kw: n.append(1) or types.SimpleNamespace(returncode=0, stdout="RUNNING")  # noqa: E731
    for _ in range(5):
        assert P.win_status("service", run)["admin_service"]
    assert len(n) == 1
    P._cache["win"] = (P._cache["win"][0] - P.WIN_CACHE_S - 1, True)
    P.win_status("service", run)
    assert len(n) == 2


def test_panes_are_a_fixed_list():
    assert P.pane_url("screen") == "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
    assert "FullDisk" not in str(P.PANES)  # review edit 12: never asked
    for bad in ("x", "screen;rm", "../", "Privacy_AllFiles"):
        with pytest.raises(ValueError):
            P.pane_url(bad)
    seen = []
    P.open_pane("app_mgmt", lambda argv, **kw: seen.append(argv))
    assert seen == [["open", P.PANE_URL + "Privacy_AppBundles"]]


def test_ask_automation_reads_the_answer():
    se = P.SYSTEM_EVENTS[1]
    seen = []
    assert P.ask_automation(se, lambda s, t: seen.append(s) or (0, "")) == "ok"
    assert seen == [f'tell application id "{se}" to get name'] and P._last["ae:" + se] == "ok"
    assert P.ask_automation(se, lambda s, t: (1, "execution error: Not authorized (-1743)")) == "denied"
    assert P.ask_automation(se, lambda s, t: (1, "other")) == "ask"
    with pytest.raises(ValueError):
        P.ask_automation('x" to do shell script "id', lambda s, t: (0, ""))


def test_ask_files_and_screenshot(tmp_path, monkeypatch):
    (tmp_path / "Desktop").mkdir()
    (tmp_path / "Documents").mkdir()  # Downloads missing: skipped
    assert P.ask_files(tmp_path) is True and P._last["files"] is True
    real = P.os.listdir

    def listdir(p):
        if str(p).endswith("Documents"):
            raise PermissionError("denied")
        return real(p)
    monkeypatch.setattr(P.os, "listdir", listdir)
    assert P.ask_files(tmp_path) is False and P._last["files"] is False

    def cap(argv, **kw):
        assert argv[:2] == ["screencapture", "-x"]
        with open(argv[2], "wb") as f:
            f.write(b"png")
        seen.append(argv[2])
        return types.SimpleNamespace(returncode=0)
    seen = []
    assert P.screenshot_test(cap) is True and P._last["screenshot"] is True
    assert not P.os.path.exists(seen[0])  # deleted at once
    assert P.screenshot_test(lambda argv, **kw: types.SimpleNamespace(returncode=1)) is False


def _wait_idle():
    for _ in range(100):
        if not P._busy:
            return
        time.sleep(0.05)


def test_ask_dispatch(monkeypatch):
    monkeypatch.setattr(P, "on_mac", lambda: False)
    with pytest.raises(ValueError, match="Mac only"):
        P.ask("files")
    monkeypatch.setattr(P, "on_mac", lambda: True)
    for what, bundle in (("nope", ""), ("automation", "com.example.evil")):
        with pytest.raises(ValueError):
            P.ask(what, bundle)
    asked = []
    pr = lambda argv, timeout=10: asked.append(argv) or {"result": True}  # noqa: E731
    assert P.ask("accessibility", probe=pr) == {"started": "accessibility"}
    _wait_idle()
    assert asked == [["ask", "accessibility"]]  # through the probe process, never in the relay
    assert P.ask("screen", probe=pr) == {"started": "screen"}
    _wait_idle()
    assert asked[-1] == ["ask", "screen"] and P._last["screen"] is True  # the row now offers Restart


def test_asks_are_one_at_a_time_and_rate_limited(monkeypatch):
    """Security review fix 3: an agent holding the token can't flood the person with prompts."""
    monkeypatch.setattr(P, "on_mac", lambda: True)
    asked = []

    def slow(argv, timeout=10):
        time.sleep(0.3)
        asked.append(argv)
    assert "skipped" not in P.ask("accessibility", probe=slow)
    assert P.ask("accessibility", probe=slow)["skipped"]  # busy
    _wait_idle()
    assert P.ask("accessibility", probe=slow)["skipped"]  # done, but within 10 s
    assert len(asked) == 1
    P._asked_at["accessibility"] -= P.ASK_EVERY_S + 1
    assert "skipped" not in P.ask("accessibility", probe=slow)
    _wait_idle()
    assert len(asked) == 2
    done = []
    monkeypatch.setattr(P, "ask_files", lambda: (time.sleep(0.2), done.append(1)))
    assert P.ask("files") == {"started": "files"} and P._busy == {"files"}
    assert P.ask("files")["skipped"]
    _wait_idle()
    assert done == [1] and not P._busy


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_routes(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path, speak_port=_port(), network=NetworkConfig(mode="lan", host="192.0.2.10"))
    monkeypatch.setattr(setup, "status", lambda c, devs, last, conn, mode: {})
    monkeypatch.setattr(main, "_agent_exe", lambda preset: None)
    monkeypatch.setattr(P, "status", lambda mode: {"platform": "win32", "ready": mode == "inprocess"})
    asked, opened = [], []
    monkeypatch.setattr(P, "ask", lambda w, b="": asked.append((w, b)) or {"started": w})
    monkeypatch.setattr(P, "open_pane", lambda pane: opened.append(P.pane_url(pane)))

    async def run():
        relay = types.SimpleNamespace(phone_connected=False)
        c = TestClient(TestServer(main.speak_app(cfg, HelperStub(), relay, types.SimpleNamespace(relay=relay)),
                                  port=cfg.speak_port))
        await c.start_server()
        try:
            st = await (await c.get("/setup/status")).json()
            assert st["perms"] == {"platform": "win32", "ready": True}
            monkeypatch.setattr(P, "on_mac", lambda: False)
            assert (await c.post("/setup/perms", json={"ask": "accessibility"})).status == 404
            monkeypatch.setattr(P, "on_mac", lambda: True)
            r = await c.post("/setup/perms", json={"ask": "automation", "bundle": "com.apple.Safari"})
            assert r.status == 200 and asked == [("automation", "com.apple.Safari")]
            assert (await c.post("/setup/perms", json={"open": "screen"})).status == 200 and len(opened) == 1
            assert (await c.post("/setup/perms", json={"open": "nope"})).status == 400
            r = await c.post("/setup/perms", json={"ask": "files"}, headers={"Origin": "https://evil.example"})
            assert r.status == 403 and len(asked) == 1  # another site can't raise a prompt
        finally:
            await c.close()
    asyncio.run(run())


def _page_js():
    return setup.page().split("<script>")[1].split("</script>")[0]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the page's code")
def test_panel_rows(tmp_path):
    js = _page_js()
    helpers = js[js.index("const esc="):js.index("// Plain words")]
    comp = js[js.index("function comp(d)"):js.index("function perms(d)")]
    prog = r"""
const els={};
const el=id=>els[id]||(els[id]={id,hidden:false,textContent:'',innerHTML:'',querySelector:()=>({className:'',textContent:''})});
const $=s=>el(s.slice(1));const row=(id,ok,v)=>{el('row-'+id).v=[ok,v]};
""" + helpers + comp + r"""
const out={};
comp({});out.none=[$('#computer').hidden,$('#row-computer').hidden];
comp({perms:{platform:'darwin',accessibility:false,screen:false,asked_screen:true,busy:['ae:com.google.Chrome'],files:null,screenshot:null,ready:false,
 automation:[{name:'System Events',bundle:'com.apple.systemevents',state:'ask'},{name:'Google Chrome',bundle:'com.google.Chrome',state:'ask'},
  {name:'Safari',bundle:'com.apple.Safari',state:'denied'}]}});
out.mac=$('#comp').innerHTML;out.macrow=el('row-computer').v;out.warn=$('#compwarn').textContent;
comp({perms:{platform:'darwin',accessibility:true,screen:true,automation:[],files:true,screenshot:true,ready:true,busy:[]}});
out.macok=$('#comp').innerHTML;out.macnote=$('#compnote').textContent;
comp({perms:{platform:'win32',helper:true,admin_service:false,ready:false,pair_cmd:'handby admin pair',install_cmd:'X -AdminInstall'}});
out.win=$('#comp').innerHTML;
comp({perms:{platform:'win32',helper:true,admin_service:true,ready:true,pair_cmd:'handby admin pair',install_cmd:'X'}});
out.winok=$('#comp').innerHTML;
console.log(JSON.stringify(out));
"""
    (tmp_path / "c.js").write_text(prog, encoding="utf-8")
    r = subprocess.run(["node", str(tmp_path / "c.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["none"] == [True, True]  # Linux: no step
    mac = o["mac"]
    assert 'data-perm="accessibility"' in mac and 'data-pane="accessibility"' in mac
    assert 'id="permrestart"' in mac and 'data-perm="screen"' not in mac  # asked once: now Restart
    assert 'data-bundle="com.apple.systemevents"' in mac and 'data-bundle="com.google.Chrome"' not in mac  # busy
    assert "Waiting for your answer" in mac and 'data-pane="automation"' in mac  # denied: the pane, not Ask
    assert 'data-pane="app_mgmt"' in mac and "Full Disk" not in mac and o["macrow"] == [False, "Needs you"]
    assert "does not turn computer control on" in o["warn"] and "misbehaving" in o["warn"]
    assert "data-perm" not in o["macok"].replace('data-perm="screenshot"', "").replace('data-perm="files"', "")
    assert 'data-perm="screenshot"' in o["macok"] and o["macnote"].startswith("All set")
    assert "-AdminInstall" in o["win"] and "admin pair" not in o["win"] and "It never clicks Windows admin prompts" in o["win"] and "Mac only" not in o["win"]
    assert "handby admin pair" in o["winok"]
    # nothing on this step turns computer control on: that stays the Face ID switch
    assert "/setup/desktop" not in js[js.index("function comp(d)"):js.index("function perms(d)")]


def test_installers_lead_with_the_step():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    ps = (root / "install.ps1").read_text(encoding="utf-8")
    assert "$fresh -and -not $Yes -and -not $NoHelper -and -not $AdminInstall" in ps  # a person's answer only
    assert ps.count("Say-Done ") == 3 and "admin pair" in ps.split("function Say-Done")[1].split("Say $m")[0]
    assert "Allow computer control" in (root / "install.sh").read_text(encoding="utf-8")
    assert "Allow computer control" in (root / "scripts" / "macpkg" / "postinstall").read_text(encoding="utf-8")
