"""O-0139 computer control on a Mac: screen, mouse, keyboard, apps. Native tools only, no new dependencies:
screencapture + sips (screenshots), CGEvent through JXA (mouse, scroll), System Events (keyboard), open -a (apps).

Gates (O-0139, owner's correction: Face ID once, then free use):
  1. OFF by default. Turning it on happens in the PC panel AND needs a Face ID yes from the paired phone
     (desktop_control_on, floor tier 2). Turning it off needs nothing.
  2. While on, the agent uses the screen, mouse, keyboard, apps and browser freely: no more Face ID for that.
     Face ID stays only for payments and big risky actions (passwords, deleting lots, sending money): `handby ask`.
  3. The kill switch (Stop on the phone, "stop stop stop", the panel) halts it at once; resume needs no new yes.
  4. Every action is in the audit log; typed text only as its length.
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
from typing import Callable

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
                 platform: str = sys.platform):
        self.home, self.approvals, self.runner, self.platform = Path(home), approvals, runner, platform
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
        return {"available": self.platform == "darwin", "enabled": self.enabled}

    async def do(self, action: str, args: list[str] | None = None) -> dict:
        args = [str(a) for a in (args or [])]
        shot = str(self.home / "screens" / f"screen-{int(time.time() * 1000)}.png")
        cmds = argv(action, args, shot)  # ValueError before anything runs
        if self.platform != "darwin":
            return {"ok": False, "reason": "computer control works on a Mac only for now"}
        if not self.enabled:
            return {"ok": False, "reason": "computer control is off: turn it on in the panel at the computer"}
        if self.approvals.halted:
            return {"ok": False, "reason": "stopped: resume first"}
        logged = [f"<{len(args[0])} chars>"] if action == "type" else args
        self.approvals.audit.write("desktop", action=action, args=logged)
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
