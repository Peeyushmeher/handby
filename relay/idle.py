"""O-0192 (CONTRACT section 4): seconds since the last keyboard/mouse input on this computer, or None,
and the parsed `tailscale status --json`, or None.

None means "unknown", and unknown means the switch suggestion never fires. Nothing here raises. Stdlib only.
Windows: GetLastInputInfo + GetTickCount64. Mac: `ioreg -c IOHIDSystem` HIDIdleTime (ns). Other systems: None.

The agent's own desktop control (relay/desktop.py) posts CGEvents, and those reset HIDIdleTime on a Mac
(checked live: 701 s -> 1 s after one synthetic mouse move). So the caller of those posts calls
note_synthetic(), and a reading whose last input could be that post is reported as None.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

SYNTHETIC_SLACK_S = 2.0  # last input this close after an agent post may be the post itself
_HID = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')
_synthetic_at: float | None = None  # time.monotonic() when the agent last posted input


def note_synthetic(now: float | None = None) -> None:
    """Call right after the agent posts mouse/keyboard events."""
    global _synthetic_at
    _synthetic_at = time.monotonic() if now is None else now


def parse_ioreg(text: str) -> float | None:
    m = _HID.search(text or "")
    return int(m.group(1)) / 1e9 if m else None


def _mac(run=subprocess.run) -> float | None:
    r = run(["ioreg", "-c", "IOHIDSystem", "-r", "-k", "HIDIdleTime", "-d", "1"],
            capture_output=True, text=True, timeout=5)
    return parse_ioreg(r.stdout) if r.returncode == 0 else None


def _windows(ctypes_mod=None) -> float | None:
    if ctypes_mod is None:
        import ctypes as ctypes_mod

    class LASTINPUTINFO(ctypes_mod.Structure):
        _fields_ = [("cbSize", ctypes_mod.c_uint), ("dwTime", ctypes_mod.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes_mod.sizeof(LASTINPUTINFO)
    if not ctypes_mod.windll.user32.GetLastInputInfo(ctypes_mod.byref(info)):
        return None
    k32 = ctypes_mod.windll.kernel32
    k32.GetTickCount64.restype = ctypes_mod.c_uint64
    tick = int(k32.GetTickCount64())
    # dwTime is the low 32 bits of the same ms clock: mod 2**32 is right while idle < 49.7 days
    return ((tick - info.dwTime) & 0xFFFFFFFF) / 1000.0


def idle_seconds(platform: str = sys.platform, now: float | None = None, **probe) -> float | None:
    try:
        if platform == "darwin":
            s = _mac(**probe)
        elif platform == "win32":
            s = _windows(**probe)
        else:
            return None
        if s is None or not 0 <= s < 10 * 365 * 86400:
            return None
        if _synthetic_at is not None:
            last_input = (time.monotonic() if now is None else now) - s
            if last_input <= _synthetic_at + SYNTHETIC_SLACK_S:
                return None  # the latest input may be the agent's own: unknown
        return float(s)
    except Exception:  # noqa: BLE001 - any failure is "unknown", never an error
        return None


TAILSCALE_MAC = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def tailscale_status(run=subprocess.run, which=shutil.which, exists=None) -> dict | None:
    """Parsed `tailscale status --json` (3 s timeout), or None if Tailscale is missing or the call fails."""
    try:
        exe = which("tailscale") or (TAILSCALE_MAC if (exists or os.path.exists)(TAILSCALE_MAC) else None)
        if not exe:
            return None
        r = run([exe, "status", "--json"], capture_output=True, text=True, timeout=3)
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout)
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None
