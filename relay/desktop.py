"""O-0139 computer control on a Mac: screen, mouse, keyboard, apps. Native tools only, no new dependencies:
screencapture + sips (screenshots), CGEvent through JXA (mouse, scroll), System Events (keyboard), open -a (apps).

Gates (O-0139, owner's correction: Face ID once, then free use):
  1. OFF by default. Turning it on happens in the PC panel AND needs a Face ID yes from the paired phone
     (desktop_control_on, floor tier 2). Turning it off needs nothing.
  2. While on, the agent uses the screen, mouse, keyboard, apps and browser freely: no more Face ID for that.
     Face ID stays only for payments and big risky actions (passwords, deleting lots, sending money): `handby ask`.
  3. The kill switch (Stop on the phone, "stop stop stop", the panel) halts it at once; resume needs no new yes.
  4. Every action is in the audit log; typed text only as its length.
  5. O-0221: never answers a macOS security / consent / password prompt. While one is up, click / move / type / key
     are refused and the phone is told what the box asks. One click on that box only after Face ID on the phone
     (`handby ask desktop_consent`, floor tier 2), within 60 s. Typing is reported ok only if the same app is
     still in front afterwards and no prompt came up ("keys may not have arrived" otherwise).
macOS asks once for Screen Recording and Accessibility for the relay's Python (System Settings > Privacy & Security).

ponytail: like all of P4a, these gates hold for an agent that asks; the agent runs as you with full access, so a
hostile one could post events itself. Preventing that is the P6 helper (another user).

CLI for the agent:
  python -m relay.desktop screenshot | click X Y [--right] [--double] | move X Y | type TEXT | key cmd+c |
                          scroll N | open APP
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

MAX_TEXT = 5000
SCREENS_KEEP_S = 24 * 3600
# Key codes for keys that have no character (System Events `key code`).
KEY_CODES = {"return": 36, "enter": 76, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "escape": 53,
             "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119,
             "pageup": 116, "pagedown": 121, "forwarddelete": 117,
             **{f"f{i}": c for i, c in enumerate((122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111), 1)}}
MODS = {"cmd": "command", "command": "command", "shift": "shift", "option": "option", "alt": "option",
        "opt": "option", "ctrl": "control", "control": "control"}

# Inputs arrive as argv, never pasted into the script text.
JS_CLICK = """ObjC.import('CoreGraphics');
function run(a){var p=$.CGPointMake(+a[0],+a[1]),n=+a[2],r=a[3]==='1';
var dn=r?$.kCGEventRightMouseDown:$.kCGEventLeftMouseDown,up=r?$.kCGEventRightMouseUp:$.kCGEventLeftMouseUp,
b=r?$.kCGMouseButtonRight:$.kCGMouseButtonLeft;
$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,$.kCGEventMouseMoved,p,b));
for(var i=1;i<=n;i++){[dn,up].forEach(function(t){var e=$.CGEventCreateMouseEvent(null,t,p,b);
$.CGEventSetIntegerValueField(e,$.kCGMouseEventClickState,i);$.CGEventPost($.kCGHIDEventTap,e);});}}"""
JS_MOVE = """ObjC.import('CoreGraphics');
function run(a){$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,$.kCGEventMouseMoved,
$.CGPointMake(+a[0],+a[1]),$.kCGMouseButtonLeft));}"""
JS_SCROLL = """ObjC.import('CoreGraphics');
function run(a){$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateScrollWheelEvent(null,1,1,+a[0]));}"""
JS_WIDTH = "ObjC.import('AppKit'); function run(){return String($.NSScreen.mainScreen.frame.size.width);}"
# O-0221 (SEC-REVIEW H1): the prompt check and the input post run in ONE osascript (JXA) call, the check again
# right before each posted chunk, so nothing can raise a prompt in a gap between "checked" and "clicked".
# JS_RULES is pure JavaScript (tests run it in node against fixtures). Fields of a window: o owner, l layer, n title,
# id window number, pid owner pid, b bounds [x, y, w, h] in the same points as clicks.
JS_RULES = r"""function sane(o,R){return o.wins.length>0&&o.wins.some(function(w){return R.must.indexOf(w.o)>=0;});}
function inPageField(ch){return Array.isArray(ch)&&ch.length>1&&R_FIELD.indexOf(ch[0])>=0&&
ch.slice(1).indexOf('AXWebArea')>=0;}
var R_FIELD=['AXTextField','AXComboBox','AXTextArea'];
function onSite(u,site){var m=/^https:\/\/([^\/?#]*)/i.exec(String(u||''));
if(!m||!site||m[1].indexOf('@')>=0)return false;
var h=m[1].replace(/:\d*$/,'').toLowerCase();return h===site||h.slice(-site.length-1)==='.'+site;}
function inside(b,x,y){return !!b&&x>=b[0]&&x<b[0]+b[2]&&y>=b[1]&&y<b[1]+b[3];}
function overlap(a,b){var w=Math.min(a[0]+a[2],b[0]+b[2])-Math.max(a[0],b[0]),
h=Math.min(a[1]+a[3],b[1]+b[3])-Math.max(a[1],b[1]);return w>0&&h>0?w*h:0;}
function overlay(w,R){return R.overlays.some(function(a){return a.owner===w.o&&String(w.bid||'')===a.bundle;});}
function promptIn(o,R,q){q=q||{};for(var i=0;i<o.wins.length;i++){var w=o.wins[i],lo=w.o.toLowerCase();
if(R.owners.indexOf(lo)>=0)return {owner:w.o,id:w.id,n:w.n,b:w.b};
if(!(w.l>0&&w.pid!==o.pid&&R.sys_layers.indexOf(w.l)<0&&R.sys_owners.indexOf(lo)<0)||overlay(w,R))continue;
var hit=R.modal_layers.indexOf(w.l)>=0;
if(!hit&&(q.act==='click'||q.act==='move')){hit=inside(w.b,q.x,q.y);
for(var j=0;!hit&&j<o.wins.length;j++){var t=o.wins[j];if(t.l===0&&inside(t.b,q.x,q.y)){
hit=overlap(w.b,t.b)>0.5*t.b[2]*t.b[3];break;}}}
else if(!hit)hit=!(o.fpid>0)||o.fpid===w.pid;
if(hit)return {owner:w.o,id:w.id,n:w.n,b:w.b};}
var a=o.app.toLowerCase();
if(R.owners.indexOf(a)>=0||R.front_only.indexOf(a)>=0)return {owner:o.app,id:0,n:'',b:null};
return null;}
"""
# UNTESTED ON MAC: everything below JS_RULES (window list, System Events, CGEvent).
# Verified on a Mac: System Events keystrokes are LOST if this osascript process lives on for more than ~100 ms
# after the keystroke. So a posting call checks, posts ONE thing and ends at once: no delay or after-check in it.
# The after-check (and the readback of the focused field) is a separate short read call.
JS_GUARD = JS_RULES + r"""ObjC.import('AppKit');ObjC.import('CoreGraphics');ObjC.import('ApplicationServices');
function look(){var o={app:'',bundle:'',pid:0,wins:[]},f=$.NSWorkspace.sharedWorkspace.frontmostApplication;
if(!f.isNil()){o.app=ObjC.unwrap(f.localizedName)||'';o.bundle=ObjC.unwrap(f.bundleIdentifier)||'';
o.pid=f.processIdentifier;}
var l=ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(17,0)));
if(!Array.isArray(l))throw new Error('no window list');
var bids={};function bid(pid){if(!(pid in bids)){try{var ra=$.NSRunningApplication
.runningApplicationWithProcessIdentifier(pid);bids[pid]=ra.isNil()?'':ObjC.unwrap(ra.bundleIdentifier)||'';}
catch(e){bids[pid]='';}}return bids[pid];}
l.forEach(function(w){var b=w.kCGWindowBounds||{},pid=w.kCGWindowOwnerPID||0;
o.wins.push({o:String(w.kCGWindowOwnerName||''),l:w.kCGWindowLayer||0,n:String(w.kCGWindowName||''),
id:w.kCGWindowNumber||0,pid:pid,bid:bid(pid),b:[b.X||0,b.Y||0,b.Width||0,b.Height||0]});});
try{var r=Ref(),pr=Ref();
if($.AXUIElementCopyAttributeValue($.AXUIElementCreateSystemWide(),$('AXFocusedApplication'),r)===0
&&$.AXUIElementGetPid(r[0],pr)===0)o.fpid=pr[0];}catch(e){}
return o;}
function axWin(p){try{var ws=Application('System Events').processes.byName(p.owner).windows();
for(var i=0;i<ws.length;i++){if(p.n&&ws[i].name()===p.n)return ws[i];}return ws[0]||null;}catch(e){return null;}}
function boxText(p){try{var w=axWin(p);return w?w.staticTexts.value().join(' ').replace(/\s+/g,' ').slice(0,300):'';}
catch(e){return '';}}
function buttonAt(p,x,y){try{var bs=axWin(p).buttons();for(var i=0;i<bs.length;i++){var q=bs[i].position(),
z=bs[i].size();if(inside([q[0],q[1],z[0],z[1]],x,y))return String(bs[i].name()||'');}}catch(e){}return '';}
function J(v){return JSON.stringify(v);}
function focusChain(app){var ch=[],t0=Date.now();try{var fe=Application('System Events').processes.byName(app)
.attributes.byName('AXFocusedUIElement').value();for(var i=0;fe&&i<25&&Date.now()-t0<3000;i++){
ch.push(String(fe.attributes.byName('AXRole').value()||''));fe=fe.attributes.byName('AXParent').value();}}catch(e){}
return ch;}
function frontURL(app){try{var a=Application(app);
return String(/^Safari/.test(app)?a.documents[0].url():a.windows[0].activeTab.url());}catch(e){return '';}}
function run(a){var c=JSON.parse(a[0]),R=c.rules,o,p,
q={act:c.act==='read'?(c.x!=null?'click':'type'):c.act,x:+c.x,y:+c.y};
function check(){o=look();if(!sane(o,R))throw new Error('the window list looks wrong (no '+R.must.join(' / ')+')');
p=promptIn(o,R,q);if(p)p.text=boxText(p);return p;}
try{check();}catch(e){return J({err:String(e)});}
if(c.act==='read'){if(p&&c.x!=null)p.button=buttonAt(p,+c.x,+c.y);try{o.ax=!!$.AXIsProcessTrusted();}catch(e){}
if(c.focus)o.fchain=focusChain(o.app);
if(c.fval){try{var fe=Application('System Events').processes.byName(o.app).attributes.byName('AXFocusedUIElement')
.value();o.frole=String(fe.attributes.byName('AXRole').value()||'');
var v=fe.attributes.byName('AXValue').value();if(typeof v==='string')o.fval=v;}catch(e){}}
return J({front:o,prompt:p});}
if(c.act==='card'){if(p)return J({refused:p});var fc=focusChain(o.app);
if(!inPageField(fc))return J({nofield:fc});if(!onSite(frontURL(o.app),c.site))return J({offsite:o.app});
try{Application('System Events').keystroke(CARD_TEXT);}catch(e){return J({failed:String(e)});}return J({ok:true});}
var k=c.consent,used=false;
if(p){used=c.act==='click'&&!!k&&p.owner===k.owner&&p.id===k.id&&p.n===k.n&&p.text===k.text&&
Math.abs(c.x-k.x)<=4&&Math.abs(c.y-k.y)<=4&&inside(p.b,+c.x,+c.y);if(!used)return J({refused:p});}
if(c.pid0!=null&&o.pid!==+c.pid0)return J({moved:o.app});
try{if(c.act==='click'||c.act==='move'){var pt=$.CGPointMake(+c.x,+c.y),r=c.right==='1',
dn=r?$.kCGEventRightMouseDown:$.kCGEventLeftMouseDown,up=r?$.kCGEventRightMouseUp:$.kCGEventLeftMouseUp,
bt=r?$.kCGMouseButtonRight:$.kCGMouseButtonLeft;
$.CGEventPost($.kCGHIDEventTap,$.CGEventCreateMouseEvent(null,$.kCGEventMouseMoved,pt,bt));
if(c.act==='click'){for(var n=1;n<=+c.n;n++){[dn,up].forEach(function(t){var e=$.CGEventCreateMouseEvent(null,t,pt,bt);
$.CGEventSetIntegerValueField(e,$.kCGMouseEventClickState,n);$.CGEventPost($.kCGHIDEventTap,e);});}}}
else{var se=Application('System Events'),using=(c.ms?c.ms.split(','):[]).map(function(m){return m+' down';});
if(c.act==='key'){if(c.kc!=='')se.keyCode(+c.kc,{using:using});else se.keystroke(c.ch,{using:using});}
else if(c.kc)se.keyCode(+c.kc);else se.keystroke(c.text);}}
catch(e){return J({failed:String(e),consent_used:used});}
return J({ok:true,consent_used:used,pid:o.pid});}
"""
# Processes that only show a window to ask for consent, a password or Touch ID, and the settings app that grants
# permissions (all of it, not just its privacy panes). SEC-REVIEW M2: also ANY window above the normal layer from
# another app than the front one, unless it is the menu bar / status items / Dock layer or a known system process.
# ponytail: that refuses while e.g. a floating video window of another app is up; better than missing a box.
RULES = {"owners": ["usernotificationcenter", "securityagent", "coreservicesuiagent", "coreautha",
                    "localauthenticationremoteservice", "universalaccessauthwarn", "system settings",
                    "system preferences"],
         "front_only": ["loginwindow"],  # the lock / login screen in front
         "sys_owners": ["window server", "dock", "control center", "controlcenter", "systemuiserver",
                        "notification center", "notificationcenter", "spotlight", "windowmanager",
                        "textinputmenuagent", "loginwindow"],
         "sys_layers": [20, 24, 25],  # Dock, main menu, status items (every menu bar app has one)
         # Another app's raised window that is not on the lists above (an overlay: a dictation pill, a call bubble)
         # counts as a prompt only if it is at the modal-panel level, or, for a click, it is under the point or
         # covers most of the window under the point, or, for typing, it holds the keyboard focus (AX
         # AXFocusedApplication; if that can't be read, every such window counts, as before).
         "modal_layers": [8],  # kCGModalPanelWindowLevel
         # Known benign overlays, matched by window owner AND the exact bundle id of the owner process (verified on
         # a Mac: the pill's owner is com.electron.wispr-flow; its helpers have other ids and are not exempt).
         # Never a process from "owners": that list is checked first and always refuses.
         "overlays": [{"owner": "Wispr Flow", "bundle": "com.electron.wispr-flow"}],
         "must": ["Window Server", "Dock"]}  # SEC-REVIEW H2: always on screen; missing = the read is broken
assert not {a["owner"].lower() for a in RULES["overlays"]} & set(RULES["owners"])
GUARDED = ("click", "move", "type", "key")
CONSENT_S = 60
CHUNK = 20  # letters typed between two checks
LONE = "\r\n\t "  # keys that can answer a box (Return, Tab, space): each sent alone, right after a check


# Verified on a Mac: System Events `keystroke "\n"` (and Return / Tab) types nothing; key codes work.
# O-0221 (real Mac): typing goes only into a focused text element. A read-only document's focus is its window
# (no value to read back), so the keys went nowhere and the guard said ok. A secure (password) field is a text
# target that can't be read back.
TEXT_ROLES = ("AXTextArea", "AXTextField", "AXComboBox", "AXSearchField", "AXWebArea", "AXSecureTextField")
TYPE_KEY_CODES = {"\r": 36, "\n": 36, "\t": 48}


def landed(before: str, after: str, text: str) -> str:
    """"" = the typed text looks to be in the field (read back with AX), else why not. Tolerant of what fields do
    to text (auto-capitalising, autocorrect): case-insensitive, most letters and about the typed length, plus every
    line break. Tab is not checked (it moves the focus to another field)."""
    from collections import Counter
    if "\t" in text:
        return ""

    def letters(v: str) -> Counter:
        return Counter(ch for ch in v.lower() if ch.isalnum())

    def breaks(v: str) -> int:
        return v.count("\n") + v.count("\r") - v.count("\r\n")
    want = letters(text)
    got = letters(after) - letters(before)
    if sum((got & want).values()) < 0.8 * sum(want.values()) or len(after) - len(before) < 0.8 * len(text) - 1:
        return "the text isn't in the field after typing"
    if breaks(after) - breaks(before) < breaks(text):
        return ("a Return / line break isn't in the field (in a one-line field Return may have submitted it: take a "
                "screenshot)")
    return ""


def segments(text: str) -> list[str]:
    """SEC-REVIEW H1 (type): what JS_GUARD types between two checks. Letters in runs of up to CHUNK; every Return,
    newline, Tab and space on its own, so a box that comes up mid-run can get letters, never the key that answers
    it."""
    out: list[str] = []
    text = text.replace("\r\n", "\n")  # CRLF is one line break, not two Returns
    for ch in text:
        if ch in LONE or not out or out[-1][-1:] in LONE or len(out[-1]) >= CHUNK:
            out.append(ch)
        else:
            out[-1] += ch
    return out


AS_TYPE = ['on run argv', 'tell application "System Events" to keystroke (item 1 of argv)', 'end run']
AS_KEY = ['on run argv', 'set ch to item 1 of argv', 'set kc to item 2 of argv', 'set ms to item 3 of argv',
          'set mods to {}', 'if ms contains "command" then set end of mods to command down',
          'if ms contains "shift" then set end of mods to shift down',
          'if ms contains "option" then set end of mods to option down',
          'if ms contains "control" then set end of mods to control down',
          'tell application "System Events"',
          'if kc is "" then', 'keystroke ch using mods', 'else', 'key code (kc as integer) using mods', 'end if',
          'end tell', 'end run']


def _js(script: str, *args: str) -> list[str]:
    return ["osascript", "-l", "JavaScript", "-e", script, *args]


def _as(lines: list[str], *args: str) -> list[str]:
    out = ["osascript"]
    for ln in lines:
        out += ["-e", ln]
    return out + list(args)


def _int(s: str, lo: int, hi: int) -> str:
    if not re.fullmatch(r"-?\d{1,6}", str(s)) or not lo <= int(s) <= hi:
        raise ValueError(f"want a whole number {lo}..{hi}, got {s!r}")
    return str(int(s))


def argv(action: str, args: list[str], shot: str = "") -> list[list[str]]:
    """The commands for one action. ValueError on anything malformed."""
    args = [str(a) for a in args]
    if action == "screenshot":
        return [["screencapture", "-x", "-t", "png", shot]]
    if action in ("click", "move"):
        flags = [a for a in args if a.startswith("--")]
        nums = [a for a in args if not a.startswith("--")]
        if len(nums) != 2 or set(flags) - {"--right", "--double"} or (action == "move" and flags):
            raise ValueError(f"{action} X Y" + (" [--right] [--double]" if action == "click" else ""))
        x, y = _int(nums[0], 0, 20000), _int(nums[1], 0, 20000)
        if action == "move":
            return [_js(JS_MOVE, x, y)]
        return [_js(JS_CLICK, x, y, "2" if "--double" in flags else "1", "1" if "--right" in flags else "0")]
    if action == "scroll":
        if len(args) != 1:
            raise ValueError("scroll N (lines; negative = down)")
        return [_js(JS_SCROLL, _int(args[0], -100, 100))]
    if action == "type":
        if len(args) != 1 or not args[0] or len(args[0]) > MAX_TEXT:
            raise ValueError(f"type TEXT (1..{MAX_TEXT} characters)")
        if any((ord(c) < 0x20 and c not in "\t\n\r") or ord(c) == 0x7f for c in args[0]):
            # A control character such as ETX 0x03 (the Mac Enter key code) could press a dialog's default button from
            # inside a letter run: refused; Return/Tab/newline go through the one-by-one checked path.
            raise ValueError("type TEXT: no control characters (use key COMBO for special keys)")
        return [_as(AS_TYPE, args[0])]
    if action == "key":
        if len(args) != 1:
            raise ValueError("key COMBO, e.g. cmd+c, return, cmd+shift+4")
        *mods, key = args[0].lower().split("+")
        if any(m not in MODS for m in mods) or not key:
            raise ValueError(f"key: modifiers are {sorted(set(MODS))}, then one key")
        ms = ",".join(dict.fromkeys(MODS[m] for m in mods))
        if key in KEY_CODES:
            return [_as(AS_KEY, "", str(KEY_CODES[key]), ms)]
        if len(key) != 1:
            raise ValueError(f"key: one character or one of {sorted(KEY_CODES)}")
        return [_as(AS_KEY, key, "", ms)]
    if action == "open":
        if len(args) != 1 or not args[0] or args[0].startswith("-") or len(args[0]) > 200:
            raise ValueError("open APP (its name, e.g. Safari)")
        return [["open", "-a", args[0]]]
    raise ValueError(f"unknown action {action!r}: screenshot, click, move, scroll, type, key, open")


def _run(cmd: list[str]) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or f"{cmd[0]} exited {r.returncode}")
    return r.stdout


def guard(runner: Callable[[list[str]], str], act: str, **cfg) -> dict:
    """One JS_GUARD call. Raises (callers refuse: fail closed) on a broken answer or a failed window read."""
    d = json.loads(runner(_js(JS_GUARD, json.dumps({"rules": RULES, "act": act, **cfg}))))
    if not isinstance(d, dict):
        raise ValueError("unexpected answer")
    if d.get("err"):
        raise RuntimeError(str(d["err"])[:200])
    return d


def read_front(runner: Callable[[list[str]], str] = _run, **point) -> dict:
    """{"front": the front app and windows, "prompt": the security prompt that is up or None}. Raises if unsure."""
    d = guard(runner, "read", **point)
    if not isinstance(d.get("front"), dict):
        raise ValueError("unexpected window list")
    return d


PAGE_FIELD_ROLES = ("AXTextField", "AXComboBox", "AXTextArea")


def in_page_field(chain) -> bool:
    """O-0221 (security review): the focused element (its AX role, then its parents' roles) is a text field INSIDE
    the web page, not the browser's own address bar (a text field in the toolbar, no AXWebArea above it)."""
    return (isinstance(chain, list) and len(chain) > 1 and chain[0] in PAGE_FIELD_ROLES
            and "AXWebArea" in chain[1:])


def box(p: dict | None) -> dict | None:
    """A prompt from JS_GUARD in plain fields: owner, key (owner + window number), text, title, bounds, button."""
    if not isinstance(p, dict):
        return None
    clean = lambda v: " ".join(str(v or "").split())[:200]  # noqa: E731
    return {"owner": clean(p.get("owner")) or "an unknown app", "id": p.get("id"), "n": str(p.get("n") or ""),
            "b": p.get("b"), "key": f"{p.get('owner')}:{p.get('id')}", "text": clean(p.get("text") or p.get("n")),
            "button": clean(p.get("button"))}


def prompt_words(p: dict) -> str:
    return f"a macOS security prompt from {p['owner']} is up" + (f' ("{p["text"]}")' if p["text"] else "")


def prune_screens(home: Path) -> int:
    """O-0138 M5/F5: screenshots older than 24 hours are deleted (at relay start and every 15 s by its watch loop,
    not only when the next screenshot is taken)."""
    n, cutoff = 0, time.time() - SCREENS_KEEP_S
    for old in (Path(home) / "screens").glob("screen-*"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
                n += 1
        except OSError:
            pass
    return n


DESKTOP_ASK = ("Turn on computer control: the agent can then use this computer's screen, mouse, keyboard and apps "
               "until you turn it off")


class Desktop:
    def __init__(self, home: Path, approvals, runner: Callable[[list[str]], str] = _run,
                 platform: str = sys.platform, tell: Callable[[str], Awaitable[None]] | None = None):
        self.home, self.approvals, self.runner, self.platform = Path(home), approvals, runner, platform
        self.tell = tell  # O-0221: speak + status line on the phone
        self._told = ""  # the prompt the phone was last told about (once per prompt)
        self._consent: tuple[float, str] | None = None  # (monotonic time, prompt key) of a Face ID yes
        self.state_path = self.home / "desktop.json"
        prune_screens(self.home)

    def _state(self) -> dict:
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, **change) -> None:
        from relay.tls import write_private
        write_private(self.state_path, (json.dumps({**self._state(), **change}) + "\n").encode("utf-8"))

    @property
    def enabled(self) -> bool:
        """O-0138 final B3: on only through the Face ID turn-on, recorded in the OS store; desktop.json is just a
        copy for people reading the folder (editing it turns nothing on)."""
        if getattr(self.approvals, "helper", None) is not None:  # P6: the helper's flag
            return bool(self.approvals.helper.call("status", {}).get("desktop_enabled"))
        return self.approvals.state_store.get("desktop_enabled") == "1"

    async def turn_on(self, by: str = "pc-panel") -> dict:
        """PC panel only (its loopback guard), then Face ID on the phone. Blocks until the phone answers."""
        if getattr(self.approvals, "helper", None) is not None:
            try:
                await self.approvals.gated("desktop_set", {"enabled": True}, "desktop_control_on", {}, DESKTOP_ASK)
                decision, reason = "approved", ""
            except ValueError as e:
                decision, reason = "denied", str(e)
            return {**self.view(), "decision": decision, "reason": reason}
        r = await self.approvals.request(
            "desktop_control_on", {}, "Turn on computer control: the agent can then use this computer's screen, "
            "mouse, keyboard and apps until you turn it off")
        if r["decision"] == "approved":
            self.approvals.state_store.set("desktop_enabled", "1")
            self._save(enabled=True)
            self.approvals.audit.write("desktop_enabled", on=True, by=by)
        return {**self.view(), "decision": r["decision"], "reason": r.get("reason", "")}

    def turn_off(self, by: str = "pc-panel") -> None:
        if getattr(self.approvals, "helper", None) is not None:
            self.approvals.helper.call("desktop_set", {"enabled": False})
            return
        self.approvals.state_store.delete("desktop_enabled")
        self._save(enabled=False)
        self.approvals.audit.write("desktop_enabled", on=False, by=by)

    def view(self) -> dict:
        return {"available": self.platform in ("darwin", "win32"), "enabled": self.enabled}

    async def do(self, action: str, args: list[str] | None = None) -> dict:
        args = [str(a) for a in (args or [])]
        shot = str(self.home / "screens" / f"screen-{int(time.time() * 1000)}.png")
        if self.platform == "win32":  # O-0222: relay/wincontrol.py
            from relay import wincontrol
            cmds = wincontrol.parse(action, args)  # ValueError before anything runs
        else:
            cmds = argv(action, args, shot)
        if self.platform not in ("darwin", "win32"):
            return {"ok": False, "reason": "computer control works on a Mac or a Windows PC only for now"}
        if not self.enabled:
            return {"ok": False, "reason": "computer control is off: turn it on in the panel at the computer"}
        if self.approvals.halted:
            return {"ok": False, "reason": "stopped: resume first"}
        logged = [f"<{len(args[0])} chars>"] if action == "type" else args
        self.approvals.audit.write("desktop", action=action, args=logged)
        if self.platform == "win32":
            return await wincontrol.control(self).run(cmds, shot)
        if action in GUARDED and self.platform == "darwin":
            return await self._guarded(action, cmds[0])
        try:
            if action == "screenshot":
                Path(shot).parent.mkdir(parents=True, exist_ok=True)
                prune_screens(self.home)  # O-0138 M5: kept 24 hours, then deleted (docs/privacy.md)
            for c in cmds:
                await asyncio.to_thread(self.runner, c)
            if action != "screenshot":
                return {"ok": True}
            # Clicks use screen points; a Retina capture is 2x pixels. Resize so image pixels = click points.
            width = int(float((await asyncio.to_thread(self.runner, _js(JS_WIDTH))).strip()))
            await asyncio.to_thread(self.runner, ["sips", "--resampleWidth", str(width), shot])
            return {"ok": True, "path": shot, "width": width}
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "reason": f"{action} failed: {e} (macOS may need Screen Recording / "
                                           "Accessibility for Python: System Settings > Privacy & Security)"}

    async def _call(self, act: str, **cfg) -> dict:
        return await asyncio.to_thread(guard, self.runner, act, **cfg)

    async def _guarded(self, action: str, cmd: list[str]) -> dict:
        """Check + post in one JS_GUARD call that ends right after the post; the after-check is a separate call.
        (The trailing arguments argv() validated are the inputs.)"""
        spec = {"click": lambda: dict(zip(("x", "y", "n", "right"), cmd[-4:])),
                "move": lambda: dict(zip(("x", "y"), cmd[-2:])),
                "type": lambda: {"text": cmd[-1]},
                "key": lambda: dict(zip(("ch", "kc", "ms"), cmd[-3:]))}[action]()
        consent = None
        if action == "click" and self._consent:
            (t, consent), self._consent = self._consent, None  # one attempt, whatever happens
            if time.monotonic() - t > CONSENT_S:
                consent = None
        if action in ("click", "move"):
            spec["x"], spec["y"] = int(spec["x"]), int(spec["y"])
        try:
            if action == "type":
                return await self._type(spec["text"])
            r = await self._call(action, consent=consent, **spec)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "reason": f"nothing done: couldn't check for a macOS security prompt ({e}); "
                                           "macOS may need Screen Recording / Accessibility for Python"}
        if r.get("refused"):
            return await self._refuse(action, box(r["refused"]))
        if r.get("consent_used"):
            self.approvals.audit.write("desktop_consent_used", prompt=str(consent.get("owner"))[:60])
        if r.get("failed"):
            return self._failed(action, r["failed"])
        point = {"x": spec["x"], "y": spec["y"]} if action in ("click", "move") else {}
        try:
            a = await self._call("read", **point)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return await self._unsure(action, "couldn't check what is in front afterwards")
        p = box(a.get("prompt"))
        if action == "key":
            if p or a["front"].get("pid") != r.get("pid"):
                return await self._unsure(action, None, p, a["front"].get("app"))
            return {"ok": True}
        if p and not (r.get("consent_used") and p["id"] == consent.get("id")):  # never answered: say so
            await self._tell_once(p)
            return {"ok": True, "prompt": p["text"], "note": f"after the {action} {prompt_words(p)}: Handby won't "
                                                             "answer it"}
        return {"ok": True}

    async def _type(self, text: str) -> dict:
        """One osascript call per segment (check, then type it, then end), then a separate after-check that also
        reads the focused field back where macOS allows it: text that didn't land = ok false."""
        b = await self._call("read", fval=True)  # raises: nothing done
        if p := box(b.get("prompt")):
            return await self._refuse("type", p)
        pid0, v0, role = b["front"].get("pid"), b["front"].get("fval"), b["front"].get("frole")
        if role not in TEXT_ROLES:
            self.approvals.audit.write("desktop_refused", action="type", focus=str(role or "")[:40])
            return {"ok": False, "reason": "type: nothing typed: no text field has the focus ("
                                           + (f"the focus is on {role}" if role else "couldn't read what has it")
                                           + "). Click into a text field first; use key for shortcuts"}
        segs = segments(text)
        for i, seg in enumerate(segs):
            try:
                r = await self._call("type", text=seg, pid0=pid0, **({"kc": TYPE_KEY_CODES[seg]}
                                                                    if seg in TYPE_KEY_CODES else {}))
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
                return await self._unsure("type", "the keys may or may not have arrived")
            if r.get("failed"):
                return self._failed("type", r["failed"])
            if r.get("refused") or r.get("moved"):
                p = box(r.get("refused"))
                if i == 0 and p:
                    return await self._refuse("type", p)
                return await self._unsure("type", None, p, r.get("moved"), typed=i > 0)
        try:
            a = await self._call("read", fval=True)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return await self._unsure("type", "couldn't check what is in front afterwards")
        p = box(a.get("prompt"))
        if p or a["front"].get("pid") != pid0:
            return await self._unsure("type", None, p, a["front"].get("app"))
        v1 = a["front"].get("fval")
        if isinstance(v0, str) and isinstance(v1, str):
            if why := landed(v0, v1, text):
                return await self._unsure("type", why)
            return {"ok": True, "checked": "\t" not in text}
        return {"ok": True, "checked": False}  # a password field or a web text area with no value: not read back

    def _failed(self, action: str, err) -> dict:
        return {"ok": False, "reason": f"{action} failed: {str(err)[:200]} (macOS may need Accessibility for "
                                       "Python: System Settings > Privacy & Security)"}

    async def _unsure(self, action: str, what: str | None, p: dict | None = None, app=None, typed=True) -> dict:
        what = what or (prompt_words(p) if p else f"{app or 'another app'} came to the front")
        self.approvals.audit.write("desktop_unsure", action=action, front=str(app or "")[:60])
        if p:
            await self._tell_once(p)
        if not typed:
            return {"ok": False, "reason": f"{action}: nothing typed: {what}"}
        return {"ok": False, "reason": f"{action}: keys may not have arrived: {what}. Take a screenshot; "
                                       "don't just type again"}

    async def _tell_once(self, p: dict) -> None:
        if self.tell and self._told != p["key"]:
            self._told = p["key"]
            try:
                await self.tell(f"Your Mac is showing a security prompt from {p['owner']}"
                                + (f': "{p["text"]}"' if p["text"] else "")
                                + ". I won't answer it. You can at the computer, or allow one click with Face ID.")
            except Exception:  # the phone gone: the refusal still stands
                pass

    async def _refuse(self, action: str, p: dict) -> dict:
        self.approvals.audit.write("desktop_refused", action=action, prompt=p["owner"])
        await self._tell_once(p)
        return {"ok": False, "prompt": p["text"], "reason": (
            f"nothing done: {prompt_words(p)}. Handby never answers these by itself. The person at the computer can, "
            "or ask on the phone for one click on it: handby ask desktop_consent --param x=X --param y=Y "
            "--summary \"<what the box asks and why you want to click it>\"")}

    async def ask_consent(self, summary: str, timeout_s: float | None = None, params: dict | None = None) -> dict:
        """`handby ask desktop_consent --param x=X --param y=Y`: Face ID for ONE click at that point on the prompt
        that is up now. SEC-REVIEW M1/L1: bound to that box (owner, window number, title, its text) and point; the
        phone sees the box's own text and the button under the point, read here, not only the agent's words."""
        if self.platform == "win32":  # Windows reads and binds the box itself (wincontrol)
            from relay import wincontrol
            return await wincontrol.control(self).ask_consent(self, summary, timeout_s)
        def no(reason: str) -> dict:
            return {"id": "", "action": "desktop_consent", "tier": -1, "tier_name": "", "decision": "denied",
                    "by": "relay", "reason": reason}
        try:
            x, y = (int(_int(str((params or {}).get(k, "")), 0, 20000)) for k in ("x", "y"))
        except ValueError:
            return no("say where you will click: --param x=X --param y=Y (screen points, as for click)")
        raw = None
        if self.platform == "darwin":
            try:
                raw = (await asyncio.to_thread(read_front, self.runner, x=x, y=y)).get("prompt")
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
                raw = None
        p = box(raw)
        if p is None:
            return no("no macOS security prompt is up")
        b = p["b"]
        if not (isinstance(b, list) and len(b) == 4 and b[0] <= x < b[0] + b[2] and b[1] <= y < b[1] + b[3]):
            return no(f"({x}, {y}) is not on the prompt from {p['owner']}")
        where = f'the button "{p["button"]}"' if p["button"] else "a spot with no readable button"
        text = (p["text"] or "(couldn't read the box)")[:120]
        r = await self.approvals.request(
            "desktop_consent", {"prompt_from": p["owner"], "click": f"{x},{y}", "button": p["button"] or "?"},
            f'One click at ({x}, {y}) on {where} of the security prompt from {p["owner"]} on the Mac: "{text}". '
            f"The agent says: {summary}", timeout_s)
        if r.get("decision") == "approved":  # what JS_GUARD compares at click time, exactly as it read it
            self._consent = (time.monotonic(), {**{k: raw.get(k) for k in ("owner", "id", "n", "text")},
                                                "x": x, "y": y})
        return r

def cli(argv_: list[str] | None = None) -> int:
    import urllib.error
    import urllib.request
    a = list(sys.argv[1:] if argv_ is None else argv_)
    if not a or a[0] in ("-h", "--help"):
        print(__doc__.split("CLI for the agent")[1].strip())
        return 0
    from relay.config import load_config
    port = load_config().speak_port
    req = urllib.request.Request(f"http://127.0.0.1:{port}/desktop/do", method="POST",
                                 data=json.dumps({"action": a[0], "args": a[1:]}).encode(),
                                 headers=__import__("relay.config", fromlist=["x"]).local_headers(load_config().home))
    try:
        with urllib.request.urlopen(req, timeout=200) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(e.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except OSError as e:
        print(json.dumps({"ok": False, "reason": f"relay not reachable: {e}"}), file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(cli())
