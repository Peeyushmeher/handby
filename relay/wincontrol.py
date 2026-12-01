"""O-0222 computer control on Windows: the same `handby control` commands and the same gates as the Mac
(relay/desktop.py: off until the panel turns it on with Face ID, Stop halts it, every action audited). Stdlib
ctypes only. desktop.Desktop.do() checks on / halted / audit, then hands the parsed command to Control.run().

Extra Windows rules, checked before every action except `screenshot`:
  - secure prompts are never touched: the input desktop isn't "Default" (UAC secure desktop, lock screen), the
    UAC process consent.exe is running, or the window in front is a credential / logon / lock window. The phone
    is told once per prompt.
  - allow boxes (SmartScreen, Windows Security, known titles like "Open File - Security Warning") are refused,
    except ONE click on that same box within 60 s after a Face ID `handby ask desktop_consent` (the phone sees
    the box's title, its text read by UI Automation, and a picture of it). A plain left click only; never typing
    into it. UAC / credential prompts and the secure desktop: never, not even with Face ID.
  - admin windows: anything above Medium integrity (or unreadable) is refused, even when the relay itself runs as
    admin. Windows (UIPI) would silently drop the input anyway when it doesn't.
  - `type` / `key` are refused when the focused control is a password field, or when that can't be read. The card
    fill (relay/card.py) calls wintype directly and never comes here.
  - typing honesty: typed in batches of 200 characters; Stop and the window in front are checked before each, and
    after the last. A change is reported with how much was typed. Enter and Tab are sent as real keys.
  - DPI: each action runs per-monitor DPI aware on its own thread, so screenshot pixels = click pixels.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import json
import logging
import os
import re
import struct
import subprocess
import time
import zlib
from ctypes import wintypes
from pathlib import Path
from typing import Awaitable, Callable

from relay import uac, wintype
from relay.desktop import MAX_TEXT, _int, prune_screens

log = logging.getLogger(__name__)

NEVER = {"consent.exe", "logonui.exe", "credentialuibroker.exe", "lockapp.exe"}
LOCK = {"logonui.exe", "lockapp.exe"}
# ponytail: a known-names list, not a proof (PLAN §7). Fill out from a real PC (firewall, Defender, camera boxes).
ALLOW_BOX = {"smartscreen.exe", "sechealthui.exe"}
# PLAN-REVIEW edit 5: not every #32770 (that caught Win+R and copy/delete confirmations); known titles only.
ALLOW_TITLES = ("open file - security warning", "windows security", "windows defender firewall",
                "windows security alert")
MEDIUM = 0x2000  # SECURITY_MANDATORY_MEDIUM_RID
CHUNK = 200  # PLAN-REVIEW edit 6: typed in batches; Stop and the front window are checked between them
KEYEVENTF_UNICODE, KEYEVENTF_KEYUP = 0x0004, 0x0002
CREDENTIAL_MSG = ("Your computer is showing a Windows sign-in or credential prompt that needs someone at the PC; "
                  "I can't answer it.")

VK = {"return": 0x0D, "enter": 0x0D, "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x08,  # Mac habits:
      "forwarddelete": 0x2E, "del": 0x2E, "insert": 0x2D, "escape": 0x1B, "esc": 0x1B,  # delete = backspace
      "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "home": 0x24, "end": 0x23,
      "pageup": 0x21, "pagedown": 0x22, "win": 0x5B, **{f"f{i}": 0x6F + i for i in range(1, 13)}}
EXTENDED = {0x2E, 0x2D, 0x25, 0x26, 0x27, 0x28, 0x24, 0x23, 0x21, 0x22, 0x5B}
MODS = {"ctrl": 0x11, "control": 0x11, "cmd": 0x11, "command": 0x11,  # cmd = ctrl, so Mac habits work
        "shift": 0x10, "alt": 0x12, "option": 0x12, "opt": 0x12, "win": 0x5B}
APP_NAME_RE = re.compile(r"[A-Za-z0-9 ._-]{1,64}")

CONSENT_S = 60
ADMIN = ("that window runs as admin (or as another user): Handby doesn't click or type into it (Windows blocks it "
         "too unless Handby itself runs as admin). Someone at the PC has to; for installs use the admin install "
         "route (Face ID).")


def parse(action: str, args: list[str]) -> tuple:
    """The validated command. ValueError on anything malformed, before anything runs."""
    args = [str(a) for a in args]
    if action == "screenshot":
        if args:
            raise ValueError("screenshot takes no arguments")
        return ("screenshot",)
    if action in ("click", "move"):
        flags = [a for a in args if a.startswith("--")]
        nums = [a for a in args if not a.startswith("--")]
        if len(nums) != 2 or set(flags) - {"--right", "--double"} or (action == "move" and flags):
            raise ValueError(f"{action} X Y" + (" [--right] [--double]" if action == "click" else ""))
        x, y = int(_int(nums[0], 0, 20000)), int(_int(nums[1], 0, 20000))
        return ("move", x, y) if action == "move" else ("click", x, y, "--right" in flags, "--double" in flags)
    if action == "scroll":
        if len(args) != 1:
            raise ValueError("scroll N (notches; negative = down)")
        return ("scroll", int(_int(args[0], -100, 100)))
    if action == "type":
        if len(args) != 1 or not args[0] or len(args[0]) > MAX_TEXT:
            raise ValueError(f"type TEXT (1..{MAX_TEXT} characters)")
        return ("type", args[0])
    if action == "key":
        if len(args) != 1:
            raise ValueError("key COMBO, e.g. ctrl+c, return, alt+f4 (cmd means ctrl)")
        *mods, key = args[0].lower().split("+")
        if any(m not in MODS for m in mods) or not key:
            raise ValueError(f"key: modifiers are {sorted(MODS)}, then one key")
        vks = tuple(dict.fromkeys(MODS[m] for m in mods))
        if {0x11, 0x12} <= set(vks) and key in ("delete", "del", "forwarddelete"):
            raise ValueError("Ctrl+Alt+Del can't be sent: Windows only takes it from the real keyboard")
        if key not in VK and len(key) != 1:
            raise ValueError(f"key: one character or one of {sorted(VK)}")
        return ("key", vks, key)
    if action == "open":
        if len(args) != 1 or not APP_NAME_RE.fullmatch(args[0]) or args[0].strip(" .") == "":
            raise ValueError("open APP: its name only (letters, digits, space . _ -), e.g. Notepad")
        return ("open", args[0].strip())
    raise ValueError(f"unknown action {action!r}: screenshot, click, move, scroll, type, key, open")


def png(width: int, height: int, bgra: bytes) -> bytes:
    """32-bit top-down BGRA -> an RGB PNG. Stdlib only."""
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    stride = width * 3
    raw = b"".join(b"\0" + rgb[i * stride:(i + 1) * stride] for i in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def find_app(name: str, dirs: list[Path] | None = None, sysroot: str | None = None, app_paths=None) -> str | None:
    """A Start Menu shortcut whose name matches (case-insensitive), then an App Paths entry, then an exe in the
    Windows folder (notepad, calc, mspaint). Never a path or URL from the agent: the name is only compared.
    ponytail: Store-only apps aren't found; the agent opens Start and types the name."""
    want = name.casefold()
    if dirs is None:
        dirs = [Path(os.environ.get(v, "")) / r"Microsoft\Windows\Start Menu\Programs"
                for v in ("APPDATA", "ProgramData") if os.environ.get(v)]
    for d in dirs:
        try:
            for p in sorted(Path(d).rglob("*.lnk")):
                if p.stem.casefold() == want:
                    return str(p)
        except OSError:
            continue
    exe = want if want.endswith(".exe") else want + ".exe"
    hit = (app_paths or _app_path)(exe)
    if hit:
        return hit
    root = sysroot or os.environ.get("SystemRoot", r"C:\Windows")
    for p in (Path(root) / "System32" / exe, Path(root) / exe):
        if p.is_file():
            return str(p)
    return None


def _app_path(exe: str) -> str | None:
    try:
        import winreg
    except ImportError:
        return None
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                v = winreg.QueryValue(k, None).strip('"')
                if v and Path(v).is_file():
                    return v
        except OSError:
            continue
    return None


class Control:
    """The rules. `win` is the OS (Win below); tests pass a fake. `tell(msg)` = the phone notice."""

    def __init__(self, win=None, tell: Callable[[str], Awaitable[None]] | None = None,
                 halted: Callable[[], bool] = lambda: False):
        self.win, self.tell, self.told, self.halted = win or Win(), tell, "", halted
        self.consent: tuple | None = None  # (monotonic time, hwnd, exe, title) of a Face ID yes for one click
        self._stop_watch: asyncio.Task | None = None

    async def run(self, cmd: tuple, shot: str) -> dict:
        out = await asyncio.to_thread(self._act, cmd, shot)
        if cmd[0] != "screenshot":
            key = out.pop("_tell", None)
            if key and key[0] != self.told and self.tell:
                try:
                    await self.tell(key[1])
                except Exception as e:  # the phone gone must not break the refusal
                    log.warning("prompt not told: %s", e)
            self.told = key[0] if key else ""
        return out

    def guard(self, target: int | None, allow: bool = False) -> dict | None:
        """None = go ahead. target = the window the input lands in (None for move / open). allow = a Face ID yes
        for this allow box was just spent."""
        return self.slow_checks() or self.cheap_checks(target, allow)

    def slow_checks(self) -> dict | None:
        """The checks that take a while (tasklist, desktop). Run BEFORE the target window is sampled."""
        w = self.win
        if w.consent():
            return _secure("an admin (UAC) prompt is up: only someone at the PC can answer it")
        if w.input_desktop().lower() != "default":
            return _no("the PC is locked or showing a secure screen: someone at the PC has to unlock it", "locked")
        return None

    def cheap_checks(self, target: int | None, allow: bool = False) -> dict | None:
        w = self.win
        fexe = w.describe(w.foreground())[0]
        if fexe in LOCK:
            return _no("the PC is locked: someone at the PC has to unlock it", "locked")
        if fexe in NEVER:
            return _secure("a Windows sign-in / credential prompt is up: only someone at the PC can answer it",
                           CREDENTIAL_MSG)
        if target is None:
            return None
        exe, cls = w.describe(target)
        if exe in NEVER:
            return _secure("that is a Windows sign-in / credential prompt: only someone at the PC can answer it",
                           CREDENTIAL_MSG)
        title = w.title(target)
        if not allow and is_allow_box(exe, title):
            r = _no(f'that is a Windows allow / security box ("{title}", {exe}). Handby never answers these by '
                    "itself. The person at the PC can, or ask on the phone for one click on it: handby ask "
                    'desktop_consent --summary "<what the box asks and why you want to click it>"', "allow_box")
            r["_tell"] = (f"box:{target}", f'Your PC is showing a box from {exe}: "{title}". I won\'t answer it by '
                                           "myself. You can at the computer, or allow one click with Face ID.")
            return r
        level = w.integrity(target)
        if level is None or level > MEDIUM:  # PLAN-REVIEW edit 2: not "above ours": an elevated relay gets no pass
            return _no(ADMIN, "uipi")
        return None

    def _act(self, cmd: tuple, shot: str) -> dict:
        w, action = self.win, cmd[0]
        try:
            with w.dpi():
                if action == "screenshot":
                    Path(shot).parent.mkdir(parents=True, exist_ok=True)
                    prune_screens(Path(shot).parent.parent)  # kept 24 hours, then deleted (docs/privacy.md)
                    left, top, width, height = w.virtual()
                    w.grab(shot, left, top, width, height)
                    return {"ok": True, "path": shot, "width": width, "height": height, "left": left, "top": top}
                left, top, _, _ = w.virtual()
                if action == "move":
                    if r := self.guard(None) or self._stopped():
                        return r
                    w.mouse(cmd[1] + left, cmd[2] + top, [])
                    return {"ok": True}
                if action in ("click", "scroll"):
                    # SEC-REVIEW M1: slow checks first, then sample the window under the point, then re-read it
                    # right before SendInput; a window that moved in between gets nothing.
                    if r := self.slow_checks():
                        return r
                    x, y = (cmd[1] + left, cmd[2] + top) if action == "click" else (None, None)
                    target = w.window_at(x, y)
                    r = self.cheap_checks(target)
                    if r and r["blocked"] == "allow_box" and action == "click":
                        if cmd[3] or cmd[4]:  # SEC-REVIEW L2: the Face ID yes is one plain left click
                            r["reason"] += " (an approved click is one left click: no --right or --double)"
                        elif self._spend(target):
                            r = self.cheap_checks(target, allow=True)
                    if r:
                        return r
                    if w.window_at(x, y) != target:
                        return {"ok": False, "reason": f"the window under the pointer changed; nothing was "
                                                       f"{'clicked' if action == 'click' else 'scrolled'}"}
                    if r := self._stopped():
                        return r
                    if action == "scroll":
                        w.wheel(cmd[1] * 120)
                    else:
                        pair = [0x0008, 0x0010] if cmd[3] else [0x0002, 0x0004]  # MOUSEEVENTF_(RIGHT|LEFT)(DOWN|UP)
                        w.mouse(x, y, pair * (2 if cmd[4] else 1))
                    return {"ok": True}
                if action == "open":
                    if r := self.guard(None):
                        return r
                    path = find_app(cmd[1])
                    if not path:
                        return {"ok": False, "reason": f"no app called {cmd[1]!r} in the Start menu; open Start "
                                                        "(key win) and type its name instead"}
                    if r := self._stopped():
                        return r
                    w.launch(path)
                    return {"ok": True, "opened": Path(path).stem}
                # type / key: the window in front gets it
                hwnd = w.foreground()
                if r := self.guard(hwnd):
                    return r
                pw = w.is_password()
                if pw is not False:
                    return _no("the focused box is a password field (or it couldn't be checked): Handby never types "
                               "or presses keys into password boxes; the person types it, or use the saved card",
                               "password")
                if w.foreground() != hwnd:  # the probe took a moment
                    return {"ok": False, "reason": "the window changed before typing; nothing was sent"}
                if action == "type":
                    if r := self._type(hwnd, cmd[1]):
                        return r
                else:
                    ev = _key_events(w, cmd[1], cmd[2])
                    if r := self._stopped():
                        return r
                    try:
                        w.keys(ev)
                    except OSError:
                        with contextlib.suppress(Exception):  # never leave Ctrl / Alt / Win held down
                            w.keys([(vk, KEYEVENTF_KEYUP) for vk, f in ev if not f & KEYEVENTF_KEYUP])
                        raise
                after = w.foreground()
                if after != hwnd:
                    exe = w.describe(after)[0] or "another window"
                    return {"ok": False, "reason": f"the window changed while typing; some of it may have gone to "
                                                   f"{exe}"}
                return {"ok": True}
        except (OSError, RuntimeError, ValueError, ctypes.ArgumentError, subprocess.SubprocessError) as e:
            return {"ok": False, "reason": f"{action} failed: {e}"}
        raise ValueError(action)

    def _stopped(self) -> dict | None:
        """SEC-REVIEW L1: Stop is checked again right before any input is sent."""
        return {"ok": False, "reason": "stopped: resume first; nothing was sent"} if self.halted() else None


    def _type(self, hwnd: int, text: str) -> dict | None:
        """CHUNK characters per SendInput batch; Stop and the window in front are checked before each."""
        w, done = self.win, 0
        for part in [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)]:
            if self.halted():
                return {"ok": False, "reason": f"stopped: {done} of {len(text)} characters were typed"}
            if w.foreground() != hwnd:
                exe = w.describe(w.foreground())[0] or "another window"
                return {"ok": False, "reason": f"the window changed while typing ({exe} is in front now); "
                                               f"{done} of {len(text)} characters were typed"}
            w.keys(text_events(part))
            done += len(part)
        return None

    def _spend(self, hwnd: int) -> bool:
        """One click on the box the phone approved, within CONSENT_S; then it is gone."""
        c, self.consent = self.consent, None
        if not c or time.monotonic() - c[0] > CONSENT_S or c[1] != hwnd:
            return False
        if (self.win.describe(hwnd)[0], self.win.title(hwnd)) != (c[2], c[3]):
            return False  # the same handle now shows something else
        log.info("desktop_consent spent on %s", c[2])
        return True

    def read_box(self, crop: str) -> dict:
        """The allow box in front, for the Face ID card: {hwnd, exe, title, text, crop}. {"error"} if none, or
        if it is a prompt Handby never touches."""
        w = self.win
        with w.dpi():
            if w.consent() or w.input_desktop().lower() != "default":
                return {"error": "an admin (UAC) prompt or the secure screen is up: Handby never clicks those, not "
                                 "even with Face ID; someone at the PC has to"}
            hwnd = w.foreground()
            exe, cls = w.describe(hwnd)
            if exe in NEVER:
                return {"error": "a Windows sign-in / credential prompt is up: Handby never answers those, not "
                                 "even with Face ID"}
            title = w.title(hwnd)
            if not is_allow_box(exe, title):
                return {"error": "no Windows allow / security box is in front"}
            level = w.integrity(hwnd)
            if level is None or level > MEDIUM:  # PLAN-REVIEW edit 17: an admin box can't be read or clicked
                return {"error": ADMIN}
            text = w.box_text(hwnd)
            try:
                Path(crop).parent.mkdir(parents=True, exist_ok=True)
                w.grab(crop, *w.rect(hwnd))
            except (OSError, ValueError) as e:
                log.warning("allow box picture: %s", e)
                crop = ""
        return {"hwnd": hwnd, "exe": exe, "title": title, "text": text, "crop": crop}

    async def ask_consent(self, desk, summary: str, timeout_s: float | None = None) -> dict:
        """`handby ask desktop_consent` on Windows: Face ID for ONE click on the allow box in front now. The phone
        sees the box's own title, text and picture, read here, not only the agent's words."""
        crop = str(Path(desk.home) / "screens" / f"screen-{int(time.time() * 1000)}-box.png")
        try:
            box = await asyncio.to_thread(self.read_box, crop)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            box = {"error": f"couldn't read the box ({e})"}
        if "error" in box:
            return {"id": "", "action": "desktop_consent", "tier": -1, "tier_name": "", "decision": "denied",
                    "by": "relay", "reason": box["error"]}
        words = (box["text"] or "(couldn't read the box)")[:150]
        show = getattr(desk, "show", None)
        if show and box["crop"]:
            try:
                await show(Path(box["crop"]), f'The box on your PC: "{box["title"]}"')
            except Exception as e:  # the card still carries the words
                log.warning("allow box picture not sent: %s", e)
        r = await desk.approvals.request("desktop_consent", {"prompt_from": box["exe"]},
                                         f'One click on the PC\'s box "{box["title"]}" ({box["exe"]}): "{words}". '
                                         f"The agent says: {summary}", timeout_s)
        if r.get("decision") == "approved" and not self.halted():
            self.consent = (time.monotonic(), box["hwnd"], box["exe"], box["title"])
            self._stop_watch = asyncio.create_task(self._clear_on_stop(self.consent))
        return r

    async def _clear_on_stop(self, token: tuple) -> None:
        """PLAN-REVIEW edit 17: Stop voids the one-click yes (Desktop.do never reaches us while halted, so a
        Stop + resume inside the 60 s would otherwise keep it)."""
        while self.consent is token and time.monotonic() - token[0] <= CONSENT_S:
            if self.halted():
                self.consent = None
                return
            await asyncio.sleep(0.2)


def _no(reason: str, blocked: str) -> dict:
    return {"ok": False, "reason": reason, "blocked": blocked}


def _secure(reason: str, msg: str = uac.MSG) -> dict:
    r = _no(reason + ". Handby never answers these, not even with Face ID.", "secure_prompt")
    r["_tell"] = (f"secure:{msg[:20]}", msg)
    return r


def is_allow_box(exe: str, title: str) -> bool:
    return exe in ALLOW_BOX or title.casefold().strip() in ALLOW_TITLES


def text_events(text: str) -> list[tuple[int, int]]:
    """Typed text as (value, flags) key events: Enter and Tab as real keys (a UNICODE 0x0A is not Enter in many
    apps), the rest as UTF-16 KEYEVENTF_UNICODE units."""
    out: list[tuple[int, int]] = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch in "\n\t":
            vk = 0x0D if ch == "\n" else 0x09
            out += [(vk, 0), (vk, KEYEVENTF_KEYUP)]
        else:
            out += wintype.key_events(ch)
    return out


def _key_events(w, mods: tuple, key: str) -> list[tuple[int, int]]:
    """(vk, flags) down/up events: modifiers down, the key, modifiers up in reverse."""
    if key in VK:
        vk, extra = VK[key], ()
    elif key.isascii() and key.isalnum():
        vk, extra = ord(key.upper()), ()
    else:
        scan = w.vk_for(key)  # VkKeyScanW: low byte vk, high byte 1=shift 2=ctrl 4=alt
        if scan == -1 or scan & 0xFF == 0xFF:
            raise ValueError(f"key {key!r} isn't on this keyboard layout")
        vk = scan & 0xFF
        extra = tuple(m for bit, m in ((1, 0x10), (2, 0x11), (4, 0x12)) if scan >> 8 & bit)
    mods = tuple(dict.fromkeys(mods + extra))
    ext = 0x0001 if vk in EXTENDED else 0
    return ([(m, 0) for m in mods] + [(vk, ext), (vk, ext | 0x0002)]
            + [(m, 0x0002) for m in reversed(mods)])


def control(desk) -> Control:
    """The Control for a Desktop, made on first use. main.py sets desk.tell (its _tell_uac) for the phone."""
    if getattr(desk, "wincontrol", None) is None:
        desk.wincontrol = Control(tell=lambda msg: _tell(desk, msg), halted=lambda: bool(desk.approvals.halted))
    return desk.wincontrol


async def _tell(desk, msg: str) -> None:
    """desk.tell(msg): main.py's phone notice (speak + status line), from the O-0221 guard work."""
    if (tell := getattr(desk, "tell", None)) is not None:
        await tell(msg)


# ---------- the OS (ctypes). Untested by the unit tests; checked live on a PC. ----------

# PLAN-REVIEW edit 3: not learn.py's try/catch line (it defaults to false); an explicit marker or we refuse
PASSWORD_PS = ("$ErrorActionPreference='Stop';Add-Type -AssemblyName UIAutomationClient;"
               "'hb-ok:'+[System.Windows.Automation.AutomationElement]::FocusedElement.Current.IsPassword")
BOX_PS = r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$e=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]__HWND__)
$all=$e.FindAll([System.Windows.Automation.TreeScope]::Descendants,[System.Windows.Automation.Condition]::TrueCondition)
$t=@()
foreach($x in $all){$c=$x.Current;$k=$c.ControlType.ProgrammaticName -replace '^ControlType\.',''
 if($c.Name){$t+=$(if($k -match '^(Button|Hyperlink|CheckBox|RadioButton)$'){"${k}: $($c.Name)"}else{$c.Name})}
 if($t.Count -ge 40){break}}
ConvertTo-Json -Compress @($t)
"""


class Win:
    def __init__(self):
        self.u = ctypes.WinDLL("user32", use_last_error=True)
        self.g = ctypes.WinDLL("gdi32", use_last_error=True)
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        H, V = wintypes.HANDLE, ctypes.c_void_p
        for name, res, args in (
                ("GetForegroundWindow", wintypes.HWND, []), ("WindowFromPoint", wintypes.HWND, [wintypes.POINT]),
                ("GetAncestor", wintypes.HWND, [wintypes.HWND, wintypes.UINT]),
                ("GetDC", H, [wintypes.HWND]), ("ReleaseDC", ctypes.c_int, [wintypes.HWND, H]),
                ("SetThreadDpiAwarenessContext", V, [V]), ("OpenInputDesktop", H, [wintypes.DWORD, wintypes.BOOL,
                                                                                   wintypes.DWORD]),
                ("CloseDesktop", wintypes.BOOL, [H]),
                ("GetUserObjectInformationW", wintypes.BOOL, [H, ctypes.c_int, V, wintypes.DWORD,
                                                              ctypes.POINTER(wintypes.DWORD)]),
                ("GetClassNameW", ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
                ("GetWindowTextW", ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
                ("GetWindowRect", wintypes.BOOL, [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]),
                ("GetWindowThreadProcessId", wintypes.DWORD, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]),
                ("VkKeyScanW", ctypes.c_short, [wintypes.WCHAR]), ("GetCursorPos", wintypes.BOOL,
                                                                     [ctypes.POINTER(wintypes.POINT)]),
                ("SetCursorPos", wintypes.BOOL, [ctypes.c_int, ctypes.c_int]),
                ("GetSystemMetrics", ctypes.c_int, [ctypes.c_int])):
            f = getattr(self.u, name, None)
            if f is not None:
                f.restype, f.argtypes = res, args
        for name, res, args in (
                ("CreateCompatibleDC", H, [H]), ("CreateCompatibleBitmap", H, [H, ctypes.c_int, ctypes.c_int]),
                ("SelectObject", H, [H, H]), ("DeleteObject", wintypes.BOOL, [H]), ("DeleteDC", wintypes.BOOL, [H]),
                ("BitBlt", wintypes.BOOL, [H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, H,
                                           ctypes.c_int, ctypes.c_int, wintypes.DWORD]),
                ("GetDIBits", ctypes.c_int, [H, H, wintypes.UINT, wintypes.UINT, V, V, wintypes.UINT])):
            f = getattr(self.g, name)
            f.restype, f.argtypes = res, args
        self.k.OpenProcess.restype, self.k.OpenProcess.argtypes = H, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.k.CloseHandle.argtypes = [H]
        self.k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.k.QueryFullProcessImageNameW.argtypes = [H, wintypes.DWORD, wintypes.LPWSTR,
                                                      ctypes.POINTER(wintypes.DWORD)]
        self.k.GetCurrentProcess.restype = H
        self.a.OpenProcessToken.argtypes = [H, wintypes.DWORD, ctypes.POINTER(H)]
        self.a.GetTokenInformation.argtypes = [H, ctypes.c_int, V, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        self.a.GetSidSubAuthorityCount.restype, self.a.GetSidSubAuthorityCount.argtypes = (
            ctypes.POINTER(ctypes.c_ubyte), [V])
        self.a.GetSidSubAuthority.restype, self.a.GetSidSubAuthority.argtypes = (
            ctypes.POINTER(wintypes.DWORD), [V, wintypes.DWORD])

    @contextlib.contextmanager
    def dpi(self):
        f = getattr(self.u, "SetThreadDpiAwarenessContext", None)
        old = f(ctypes.c_void_p(-4)) if f else None  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, this thread only
        try:
            yield
        finally:
            if old:
                f(old)

    def consent(self) -> bool:
        """consent.exe running. By absolute path (PLAN-REVIEW), and True (refuse) when it can't tell."""
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tasklist.exe")
        try:
            r = subprocess.run([exe, "/FI", "IMAGENAME eq consent.exe", "/NH", "/FO", "CSV"], capture_output=True,
                               text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return True
        return r.returncode != 0 or '"consent.exe"' in r.stdout.lower()

    def input_desktop(self) -> str:
        h = self.u.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not h:
            return ""
        try:
            buf, need = ctypes.create_unicode_buffer(256), wintypes.DWORD()
            if not self.u.GetUserObjectInformationW(h, 2, buf, ctypes.sizeof(buf), ctypes.byref(need)):  # UOI_NAME
                return ""
            return buf.value
        finally:
            self.u.CloseDesktop(h)

    def foreground(self) -> int:
        return int(self.u.GetForegroundWindow() or 0)

    def window_at(self, x: int | None, y: int | None) -> int:
        p = wintypes.POINT()
        if x is None:
            self.u.GetCursorPos(ctypes.byref(p))
        else:
            p.x, p.y = x, y
        h = self.u.WindowFromPoint(p)
        return int(self.u.GetAncestor(h, 2) or 0) if h else 0  # GA_ROOT

    def title(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        self.u.GetWindowTextW(hwnd, buf, 256)
        return " ".join(buf.value.split())[:120]

    def rect(self, hwnd: int) -> tuple[int, int, int, int]:
        r = wintypes.RECT()
        if not self.u.GetWindowRect(hwnd, ctypes.byref(r)):
            raise OSError("GetWindowRect failed")
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def box_text(self, hwnd: int) -> str:
        """The box's texts and buttons by UI Automation (read only), e.g. 'Allow access? | Button: Allow'."""
        enc = base64.b64encode(BOX_PS.replace("__HWND__", str(int(hwnd))).encode("utf-16-le")).decode()
        try:
            r = subprocess.run([wintype.POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                "-EncodedCommand", enc], capture_output=True, text=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            items = json.loads(r.stdout or "[]")
        except (OSError, subprocess.SubprocessError, ValueError):
            return ""
        items = [items] if isinstance(items, str) else items if isinstance(items, list) else []
        return " | ".join(" ".join(str(i).split()) for i in items)[:400]

    def _pid(self, hwnd: int) -> int:
        pid = wintypes.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def describe(self, hwnd: int) -> tuple[str, str]:
        """(exe basename lower case, window class). ("", "") if unknown."""
        if not hwnd:
            return "", ""
        cls = ctypes.create_unicode_buffer(256)
        self.u.GetClassNameW(hwnd, cls, 256)
        h = self.k.OpenProcess(0x1000, False, self._pid(hwnd))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return "", cls.value
        try:
            buf, n = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            if not self.k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return "", cls.value
            return buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower(), cls.value
        finally:
            self.k.CloseHandle(h)

    def _token_rid(self, proc) -> int | None:
        tok = wintypes.HANDLE()
        if not self.a.OpenProcessToken(proc, 0x0008, ctypes.byref(tok)):  # TOKEN_QUERY
            return None
        try:
            n = wintypes.DWORD()
            self.a.GetTokenInformation(tok, 25, None, 0, ctypes.byref(n))  # TokenIntegrityLevel
            buf = ctypes.create_string_buffer(n.value or 64)
            if not self.a.GetTokenInformation(tok, 25, buf, len(buf), ctypes.byref(n)):
                return None
            sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_MANDATORY_LABEL.Label.Sid
            count = self.a.GetSidSubAuthorityCount(sid)[0]
            if count == 0:
                return None
            return int(self.a.GetSidSubAuthority(sid, count - 1)[0])
        finally:
            self.k.CloseHandle(tok)

    def integrity(self, hwnd: int) -> int | None:
        """The window's process integrity RID; None when it can't be read (an elevated process's token can't be
        opened from a normal one, so None also means 'probably admin')."""
        h = self.k.OpenProcess(0x1000, False, self._pid(hwnd)) if hwnd else None
        if not h:
            return None
        try:
            return self._token_rid(h)
        finally:
            self.k.CloseHandle(h)

    def is_password(self) -> bool | None:
        """UIA FocusedElement.IsPassword. None = couldn't tell (callers refuse)."""
        enc = base64.b64encode(PASSWORD_PS.encode("utf-16-le")).decode()
        try:
            r = subprocess.run([wintype.POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                "-EncodedCommand", enc], capture_output=True, text=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return None
        v = r.stdout.strip().lower()
        return {"hb-ok:true": True, "hb-ok:false": False}.get(v) if r.returncode == 0 else None

    def virtual(self) -> tuple[int, int, int, int]:
        m = self.u.GetSystemMetrics
        return m(76), m(77), m(78), m(79)  # SM_[XY]VIRTUALSCREEN, SM_C[XY]VIRTUALSCREEN

    def grab(self, path: str, left: int, top: int, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            raise OSError("no screen to capture")
        sdc = self.u.GetDC(None)
        if not sdc:
            raise OSError("GetDC failed")
        mdc = bmp = old = None
        try:
            mdc = self.g.CreateCompatibleDC(sdc)
            bmp = self.g.CreateCompatibleBitmap(sdc, width, height)
            if not (mdc and bmp):
                raise OSError("no memory for the screenshot")
            old = self.g.SelectObject(mdc, bmp)
            if not self.g.BitBlt(mdc, 0, 0, width, height, sdc, left, top, 0x00CC0020 | 0x40000000):
                raise OSError(f"BitBlt failed ({ctypes.get_last_error()})")  # SRCCOPY | CAPTUREBLT
            self.g.SelectObject(mdc, old)
            old = None
            hdr = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)  # top-down BI_RGB
            bmi = ctypes.create_string_buffer(hdr + b"\0" * 4)
            bits = ctypes.create_string_buffer(width * height * 4)
            if self.g.GetDIBits(mdc, bmp, 0, height, bits, bmi, 0) != height:
                raise OSError("GetDIBits failed")
            Path(path).write_bytes(png(width, height, bits.raw))
        finally:
            if old:
                self.g.SelectObject(mdc, old)
            if bmp:
                self.g.DeleteObject(bmp)
            if mdc:
                self.g.DeleteDC(mdc)
            self.u.ReleaseDC(None, sdc)

    def _send(self, arr) -> None:
        sent = self.u.SendInput(len(arr), arr, ctypes.sizeof(wintype.INPUT))
        if sent != len(arr):
            raise OSError(f"SendInput sent {sent} of {len(arr)} events ({ctypes.get_last_error()})")

    def mouse(self, x: int, y: int, flags: list[int]) -> None:
        if not self.u.SetCursorPos(x, y):
            exe = self.describe(self.foreground())[0] or "unknown"  # seen live: an elevated window in front
            raise OSError(f"Windows refused to move the pointer; the window in front ({exe}) may run as admin, "
                          "which Windows doesn't let Handby drive")
        if flags:
            arr = (wintype.INPUT * len(flags))()
            for i, f in enumerate(flags):
                arr[i].type = 0  # INPUT_MOUSE
                arr[i].u.mi = wintype.MOUSEINPUT(0, 0, 0, f, 0, 0)
            self._send(arr)

    def wheel(self, delta: int) -> None:
        arr = (wintype.INPUT * 1)()
        arr[0].type = 0
        arr[0].u.mi = wintype.MOUSEINPUT(0, 0, delta & 0xFFFFFFFF, 0x0800, 0, 0)  # MOUSEEVENTF_WHEEL
        self._send(arr)

    def keys(self, events: list[tuple[int, int]]) -> None:
        arr = (wintype.INPUT * len(events))()
        for i, (vk, flags) in enumerate(events):
            arr[i].type = 1  # INPUT_KEYBOARD
            arr[i].u.ki = (wintype.KEYBDINPUT(0, vk, flags, 0, 0) if flags & KEYEVENTF_UNICODE
                           else wintype.KEYBDINPUT(vk, 0, flags, 0, 0))
        self._send(arr)

    def vk_for(self, ch: str) -> int:
        return int(self.u.VkKeyScanW(ch))

    def launch(self, path: str) -> None:
        os.startfile(path)  # noqa: S606 (a Start Menu shortcut or an exe we found, never the agent's text)
