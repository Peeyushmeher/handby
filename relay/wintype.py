"""Windows side of `card fill` (relay/card.py): what is in front, its address bar, and typing.

- front window + its exe: ctypes (GetForegroundWindow, QueryFullProcessImageNameW).
- the address: managed UI Automation in a short PowerShell script that only READS. It gets the window handle,
  never the card. It dumps the window's control tree without going inside the page (Document nodes stay empty),
  and Python picks the one Edit under a ToolBar (the browser's own address bar). A text box in the page can't
  stand in for it.
- typing: one SendInput call of KEYEVENTF_UNICODE events, in this process (the number is never on a command line).

Ceiling (docs/approvals.md): this reads the DISPLAYED address-bar text. The Mac reads the page's real address.
A program that edits the bar and clicks back into the page can fool it. Chrome hides https:// unless "Always
show full URLs" is on, and then the check refuses.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import subprocess
from ctypes import wintypes
from typing import Callable

BROWSERS = ("chrome.exe", "msedge.exe", "brave.exe")  # PLAN-REVIEW edit 6: no Firefox

ADDR_PS = r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$CT=[System.Windows.Automation.ControlType]
$W=[System.Windows.Automation.TreeWalker]::ControlViewWalker
$VP=[System.Windows.Automation.ValuePattern]::Pattern
$script:n=0
function D($e,$d){
 $script:n++; $c=$e.Current
 $o=[ordered]@{t=($c.ControlType.ProgrammaticName -replace '^ControlType\.','')}
 if($c.ControlType -eq $CT::Document){return $o}
 if($d -gt 40 -or $script:n -gt 4000){$o.cut=$true; return $o}
 if($c.ControlType -eq $CT::Edit){$o.f=$c.HasKeyboardFocus; try{$o.v=$e.GetCurrentPattern($VP).Current.Value}catch{$o.v=''}}
 $k=@(); $x=$W.GetFirstChild($e)
 while($x -ne $null){$k+=D $x ($d+1); $x=$W.GetNextSibling($x)}
 if($k.Count){$o.k=$k}
 return $o
}
$r=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]__HWND__)
ConvertTo-Json -Compress -Depth 100 (D $r 0)
"""


# SEC-REVIEW W2: by absolute path, never a PATH search (a planted powershell.exe earlier on PATH could fake the bar)
POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")


def address_argv(hwnd: int) -> list[str]:
    script = ADDR_PS.replace("__HWND__", str(int(hwnd)))
    return [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode()]


def pick_address(tree: dict) -> dict | None:
    """The browser's own address bar: the ONE Edit under a ToolBar, never one inside a Document (the page).
    None (refuse) if there is none, more than one, or the tree was cut short."""
    found, cut = [], []

    def walk(n, in_toolbar):
        t = n.get("t")
        if n.get("cut"):
            cut.append(n)
        if t == "Document":
            return
        if t == "Edit" and in_toolbar:
            found.append(n)
        for k in n.get("k") or []:
            walk(k, in_toolbar or t == "ToolBar")
    walk(tree if isinstance(tree, dict) else {}, False)
    return found[0] if len(found) == 1 and not cut else None


# ---------- ctypes ----------

def _user32():
    return ctypes.WinDLL("user32", use_last_error=True)


def front() -> tuple[int, str]:
    """(foreground hwnd, its exe basename, lower case). (0, "") if unknown."""
    u = _user32()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.GetForegroundWindow.restype = wintypes.HWND
    k.OpenProcess.restype = wintypes.HANDLE
    hwnd = u.GetForegroundWindow()
    if not hwnd:
        return 0, ""
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    h = k.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return int(hwnd), ""
    try:
        buf, n = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not k.QueryFullProcessImageNameW(wintypes.HANDLE(h), 0, buf, ctypes.byref(n)):
            return int(hwnd), ""
        return int(hwnd), buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    finally:
        k.CloseHandle(wintypes.HANDLE(h))


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004


def key_events(text: str) -> list[tuple[int, int]]:
    """(UTF-16 code unit, flags) down/up pairs; characters outside the BMP become two surrogate units."""
    b = text.encode("utf-16-le")
    out = []
    for i in range(0, len(b), 2):
        unit = int.from_bytes(b[i:i + 2], "little")
        out += [(unit, KEYEVENTF_UNICODE), (unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)]
    return out


CHUNK = 8  # characters sent between two checks (O-0221 SEC-REVIEW H1)


def input_desktop_ok(user32) -> bool:
    """False while the input desktop is not the normal one: a UAC prompt (secure desktop) or the lock screen, where
    keys can't go to the browser. In this process, right before each chunk (no tasklist gap)."""
    try:
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        h = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS; fails on the secure desktop
        if not h:
            return False
        try:
            buf, n = ctypes.create_unicode_buffer(256), wintypes.DWORD()
            ok = user32.GetUserObjectInformationW(wintypes.HANDLE(h), 2, buf, ctypes.sizeof(buf), ctypes.byref(n))
            return bool(ok) and buf.value.lower() == "default"  # UOI_NAME
        finally:
            user32.CloseDesktop(wintypes.HANDLE(h))
    except (OSError, AttributeError):
        return False


def type_text(hwnd: int, text: str, user32=None, desktop_ok=None) -> str:
    """"" = typed. "refused:" = another window is in front (or a UAC / lock screen) before anything was typed,
    "unsure:" = that happened part way. Before EACH chunk of CHUNK characters: the window is still in front and the
    input desktop is the normal one. OSError = SendInput typed only part (the error never holds the text)."""
    u = user32 or _user32()
    u.GetForegroundWindow.restype = wintypes.HWND
    desktop_ok = desktop_ok or (lambda: input_desktop_ok(u))
    for i in range(0, len(text), CHUNK):
        if int(u.GetForegroundWindow() or 0) != int(hwnd) or not desktop_ok():
            return "refused:another window" if i == 0 else "unsure:another window or a Windows prompt came up"
        ev = key_events(text[i:i + CHUNK])
        arr = (INPUT * len(ev))()
        for j, (unit, flags) in enumerate(ev):
            arr[j].type = 1  # INPUT_KEYBOARD
            arr[j].u.ki = KEYBDINPUT(0, unit, flags, 0, 0)
        sent = u.SendInput(len(ev), arr, ctypes.sizeof(INPUT))  # one batch per chunk: not interleaved
        if sent != len(ev):
            raise OSError(f"SendInput typed {sent} of {len(ev)} key events")
    return ""


class Win:
    """What card.py calls. Tests swap in a fake with the same three methods."""

    def __init__(self, runner: Callable[[list[str]], str]):
        self.runner = runner

    def snapshot(self) -> dict | None:
        """{hwnd, exe, url, focus} of the front window, url None if no single address bar. None on any failure."""
        try:
            hwnd, exe = front()
            if not hwnd:
                return None
            url, focus = None, False
            if exe in BROWSERS:
                bar = pick_address(json.loads(self.runner(address_argv(hwnd)) or "{}"))
                if bar is not None:
                    url, focus = str(bar.get("v") or ""), bool(bar.get("f"))
            return {"hwnd": hwnd, "exe": exe, "url": url, "focus": focus}
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return None

    def type_text(self, hwnd: int, text: str) -> str:
        return type_text(hwnd, text)

    def prompt_up(self) -> bool:
        """O-0221: a UAC / credential box is up (typing would go nowhere or into it)."""
        from relay.uac import secure_prompt_up
        return secure_prompt_up()
