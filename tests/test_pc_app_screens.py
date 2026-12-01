"""O-0208: the PC app is one page with screens (#talk, #settings, #settings/<id>, #setup). Structure checks on
setup.page(), plus the router run under node with a fake DOM (review edits 1, 3, 6, 7, 8, 20; D1, D3)."""
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest

from relay import setup
from relay.config import load_config
from test_cli import init

SECTIONS = ["computer", "status", "phones", "agent", "permissions", "claudein", "teach", "calls", "uninstall"]


class Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []

    def handle_starttag(self, tag, attrs):
        self.ids += [v for k, v in attrs if k == "id"]


def ids():
    p = Ids()
    p.feed(setup.page())
    return p.ids


def script():
    return setup.page().split("<script>")[1].split("</script>")[0]


def test_title_stays_the_app_name():  # the Windows shell finds its window by this title (HandbyApp.cs)
    assert "<title>{{app}}</title>" in setup.PAGE and setup.PAGE.count("<title>") == 1
    assert "document.title" not in setup.PAGE


def test_ids_are_unique_and_every_route_target_exists_once():
    found = ids()
    dup = {i for i in found if found.count(i) > 1}
    assert not dup, dup
    secs = json.loads(re.search(r"const SECS=(\[[^\]]*\])", script()).group(1).replace("'", '"'))
    targets = {"talk", "settings", "phones", "claudein", "status", "showall", *secs}
    for t in targets | set(SECTIONS):
        assert found.count(t) == 1, t
    assert set(SECTIONS) - {"claudein"} == set(secs)  # every Settings › X row has its screen
    for s in secs:
        assert f'href="#settings/{s}"' in setup.PAGE


def test_stop_is_on_every_screen_and_never_gated_by_pc_voice():
    page, js = setup.PAGE, script()
    # the header pill is outside every screen; only the talk screen (which has its own round Stop) hides it
    head = page[page.index('<header id="bar">'):page.index("</header>")]
    assert 'id="kpill"' in head
    talk = page[page.index('<div id="talk"'):page.index('<div id="settings"')]
    assert 'id="tstop"' in talk
    assert re.findall(r"[^}]*#kpill[^{]*\{display:none", page) and all(
        "data-scr=talk" in r for r in re.findall(r"[^}]*#kpill[^{]*\{display:none", page))
    for b in ("kpill", "tstop", "stopall"):
        assert f"#{b}').hidden" not in js
    assert "b.id==='stopall'||b.id==='kpill'||b.id==='tstop'" in js
    assert "send({type:'stop'})" not in js  # edit 9: one POST, not also the socket


def test_talk_socket_connects_only_on_a_press():  # D3
    js = script()
    calls = [m.start() for m in re.finditer(r"(?<!function )\bconnect\(\)", js)]
    assert len(calls) == 1 and js[calls[0] - 10:calls[0]] == "pend=true;"
    assert "setTimeout(connect," in js  # the retry after a first press
    assert "getUserMedia" in js[js.index("async function micStart"):js.index("function micStop")]


def test_routes_never_write_the_token():
    js = script()
    for m in re.findall(r"replaceState\(([^;]*)\)|location\.hash=([^;]*)", js):
        assert "t=" not in "".join(m)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the router")
def test_router_runs(tmp_path):
    js = script()
    router = js[js.index("let TOK='';"):js.index("addEventListener('hashchange'")]
    prog = r"""
const els={};
function el(id){if(!els[id]){const cl=new Set();els[id]={id,hidden:false,textContent:'',innerHTML:'',href:'',
 classList:{add:c=>cl.add(c),remove:c=>cl.delete(c),has:c=>cl.has(c)},querySelector:()=>({textContent:'H2 '+id})}}return els[id]}
const loc={pathname:'/setup',hash:''},store={};
globalThis.location=loc;
globalThis.history={replaceState:(_,__,u)=>{if(/t=/.test(u))throw new Error('token in url');loc.hash=u.includes('#')?u.slice(u.indexOf('#')):''}};
globalThis.sessionStorage={setItem:(k,v)=>{store[k]=v},getItem:k=>store[k]??null};
globalThis.scrollTo=()=>{};
const bcl=new Set();
globalThis.document={body:{classList:{add:c=>bcl.add(c)},dataset:{}},getElementById:el,
 querySelectorAll:()=>Object.values(els).filter(e=>e.classList.has('scr-on'))};
const $=s=>el(s.slice(1));
""" + router + r"""
const on=()=>Object.values(els).filter(e=>e.classList.has('scr-on')).map(e=>e.id).sort().join(',');
const out={};
loc.hash='#t=abc';takeHash();route();out.before=on();          // status not known yet: nothing auto-picked
out.tok=[TOK,H['X-Handby-Token'],store.hbt,loc.hash];
devs=0;route();out.unpaired=[loc.hash,on()];                    // edit 1: no phone -> Setup (whatever "stopped" says)
loc.hash='#talk';route();out.talk_unpaired=loc.hash;             // can't sit on Talk with no phone
devs=1;route();out.paired=[loc.hash,on(),document.body.dataset.scr];
loc.hash='#t=xyz&s=phones';takeHash();route();out.late=[loc.hash,TOK,on()];   // edit 6
loc.hash='#t=q&s=nope';takeHash();route();out.badsec=loc.hash;
loc.hash='#settings/__proto__';route();out.proto=loc.hash;
loc.hash='#status';route();out.notaroute=loc.hash;               // a section id alone is not a route
console.log(JSON.stringify(out));
"""
    (tmp_path / "r.js").write_text(prog, encoding="utf-8")
    r = subprocess.run(["node", str(tmp_path / "r.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["before"] == ""
    assert o["tok"] == ["abc", "abc", "abc", ""]
    assert o["unpaired"] == ["#setup", "claudein,computer,phones,showall,status"]  # O-0220: permissions first
    assert o["talk_unpaired"] == "#setup"
    assert o["paired"] == ["#talk", "talk", "talk"]
    assert o["late"] == ["#settings/phones", "xyz", "phones"]
    assert o["badsec"] == "#talk" and o["proto"] == "#talk" and o["notaroute"] == "#talk"


def test_new_installs_talk_on_the_pc_existing_keep_their_value(tmp_path):  # D1
    new = tmp_path / "new"
    assert init(new, "--agent-cmd", '["python","x.py"]', agent="custom") == 0
    assert json.loads((new / "config.json").read_text(encoding="utf-8"))["pc_voice"] is True
    old = tmp_path / "old"
    old.mkdir()
    (old / "config.json").write_text(json.dumps({"user_name": "x"}), encoding="utf-8")
    assert load_config(old / "config.json").pc_voice is True  # no key = on (the Talk screen is the main screen)
    (old / "config.json").write_text(json.dumps({"user_name": "x", "pc_voice": False}), encoding="utf-8")
    assert init(old, "--agent-cmd", '["python","x.py"]', agent="custom") == 0
    assert load_config(old / "config.json").pc_voice is False  # an explicit false is kept


def test_every_colour_is_a_token():  # O-0207: a new palette is a value swap in the :root blocks
    css = setup.PAGE.split("<style>")[1].split("</style>")[0]
    css = re.sub(r":root\{[^}]*\}", "", css)
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b", css)
    assert not re.findall(r"\b(?:rgb|hsl)a?\(|:\s*(?:white|black)\b", css)
    assert "color:#fff" not in setup.PAGE

def test_calls_status_runs_only_after_the_key_is_read():
    """Win test 2026-11-30: callStatus() ran at parse time, before takeHash() stored the key -> 401, blank Calls."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "relay" / "panel.html").read_text(encoding="utf-8")
    assert "\ncallStatus();\n" not in src  # no bare call while the script is still parsing
    boot = src.index("takeHash();route();load();")
    assert src.index("callStatus();", boot) < src.index("\n", boot)  # first run is in the boot line, after takeHash
