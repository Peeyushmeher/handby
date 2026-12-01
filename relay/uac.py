"""A UAC prompt that something the relay or the agent started can't be clicked from the phone. Say so on the phone,
in plain words, instead of hanging silently. Never clicks it: only a person at the PC can.

Detection: consent.exe (Windows' UAC prompt process) is running. ponytail: no secure-desktop check, because
OpenInputDesktop also fails on the lock screen, which would say "admin prompt" for a locked PC."""
from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from typing import Awaitable, Callable

MSG = "Your computer is showing an admin prompt that needs someone at the PC; I can't click it."
LABEL = "Admin prompt on the PC: needs someone there"
EVERY_S = 3.0
log = logging.getLogger(__name__)
PENDING_S = 600  # ponytail: "the agent is busy" = Handby activity in the last 10 min; a turn-end signal is the upgrade


def consent_running() -> bool:
    if sys.platform != "win32":
        return False
    try:  # a process's image name is listed without admin, also for SYSTEM's consent.exe
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq consent.exe", "/NH", "/FO", "CSV"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return '"consent.exe"' in out.lower()


SECURE_PROMPTS = ('"consent.exe"', '"credentialuibroker.exe"')  # UAC; Windows Security / credential boxes


def secure_prompt_up() -> bool:
    """O-0221, for typing a card: a UAC or Windows credential box is up. Fails closed: True when it can't tell."""
    try:
        out = subprocess.run(["tasklist", "/NH", "/FO", "CSV"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return True
    return not out or any(n in out for n in SECURE_PROMPTS)


async def watch(pending: Callable[[], bool], tell: Callable[[], Awaitable[None]],
                prompt_up: Callable[[], bool] = consent_running, every: float = EVERY_S) -> None:
    """Tell once per prompt (rising edge), only while a Handby action / agent command is pending."""
    shown = False
    while True:
        try:
            up = pending() and await asyncio.to_thread(prompt_up)
            if up and not shown:
                await tell()
            shown = up
        except asyncio.CancelledError:
            raise
        except Exception as e:  # one bad pass (phone gone mid-send) must not end the watcher
            log.warning("uac watcher: %s", e)
        await asyncio.sleep(every)
