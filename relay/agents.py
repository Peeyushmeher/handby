"""Agent adapters: hand each utterance to the user's coding agent.

herdr    -> `hc send <terminal> <text>` (the agent answers with speak/show = R1); a dialog blocking the
            terminal is read out and answered with keys (relay/picker.py).
headless -> one non-interactive agent turn per utterance, serialised, text on stdin, the same
            session resumed every turn. R2 (capture_reply): speak the first two sentences of
            the agent's stdout and show the full text as a .txt.
Never shell=True; utterance text never goes into argv of a .cmd/.bat (BatBadBut).
"""
import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Protocol

from relay import picker

log = logging.getLogger("agents")

PRESETS_FILE = Path(__file__).with_name("agent_presets.json")
TURN_TIMEOUT_S = 30 * 60
STREAM_LIMIT = 16 * 1024 * 1024
STILL_WORKING_MSG = "Agent is still working; I'll queue the rest."
FAILED_MSG = "The agent stopped with an error. The details are in the relay log on the computer."

Speak = Callable[[str, bool], Awaitable[int]]
Show = Callable[[Path, str], Awaitable[None]]
Status = Callable[..., Awaitable[None]]  # (state, label="") -> the app's `status` events

# Claude Code tool name -> what the phone shows while it runs ("working" + label)
TOOL_LABELS = {"WebSearch": "Searching the web", "WebFetch": "Reading a web page", "Read": "Reading files",
               "Grep": "Searching files", "Glob": "Looking for files", "Edit": "Writing", "Write": "Writing",
               "MultiEdit": "Writing", "NotebookEdit": "Writing", "Task": "Working with a helper",
               "Agent": "Working with a helper", "TodoWrite": "Planning"}


def tool_label(block: dict) -> str | None:
    """A stream-json tool_use block -> a short label, or None for the agent's own speak/show calls."""
    name, inp = str(block.get("name", "")), block.get("input") or {}
    if name in ("Bash", "PowerShell"):
        if re.match(r"\s*(speak|show)\b", str(inp.get("command", ""))):
            return None  # answering the phone is not "working"
        desc = str(inp.get("description", "")).strip()
        return desc if 0 < len(desc) <= 40 else "Running a command"
    low = name.lower()
    if low.startswith("mcp__"):
        if "mail" in low:
            return "Checking email"
        if "calendar" in low:
            return "Checking the calendar"
    return TOOL_LABELS.get(name, "Working")


class Adapter(Protocol):
    name: str
    async def deliver(self, text: str) -> bool: ...
    async def healthy(self) -> bool: ...
    async def stop(self) -> None: ...


def load_presets() -> dict:
    return json.loads(PRESETS_FILE.read_text(encoding="utf-8"))


def split_sentences(text: str) -> list[str]:
    # same rule as relay.main.split_sentences (kept here so this module stays light)
    return [p for p in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text.strip()) if p]


class HerdrAdapter:
    """`hc send` into the agent's terminal. A dialog blocking it is read out and answered (relay/picker.py)."""
    name = "herdr"

    def __init__(self, terminal_file: Path, hc: list[str] | None = None, speak: Speak | None = None,
                 show: Show | None = None, home: Path | None = None):
        self.terminal_file = Path(terminal_file)
        self.hc = hc or ["hc"]
        self.gate = picker.Gate(self.hc, self._terminal, speak or _no_speak, show, None, home)

    @property
    def approvals(self):
        return self.gate.approvals

    @approvals.setter
    def approvals(self, a) -> None:  # relay/main.py: permission dialogs go through the approval tiers
        self.gate.approvals = a

    def _terminal(self) -> str | None:
        try:  # read fresh each call: the boss terminal changes on shift change
            return str(json.loads(self.terminal_file.read_text(encoding="utf-8"))["terminal"])
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("no agent terminal in %s", self.terminal_file)
            return None

    async def deliver(self, text: str) -> bool:
        return await self.gate.deliver(text)

    async def healthy(self) -> bool:
        return self._terminal() is not None and shutil.which(self.hc[0]) is not None

    async def stop(self) -> None:
        # ponytail: Esc interrupts a Claude Code turn and dismisses its dialog (inferred for other TUIs).
        await self.gate.stop()


async def _no_speak(text: str, reply: bool) -> int:
    log.info("not spoken (no speech wired): %s", text)
    return 0


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if os.name == "nt":
            k = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(proc.pid),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            await k.wait()
        else:
            os.killpg(proc.pid, signal.SIGKILL)  # start_new_session=True made it a group leader
    except (OSError, ProcessLookupError) as e:
        log.warning("kill failed: %s", e)


class HeadlessAdapter:
    def __init__(self, name: str, preset: dict, cwd: Path, home: Path,
                 speak: Speak, show: Show, capture_reply: bool | None = None,
                 status: Status | None = None, spoken: Callable[[], int] | None = None):
        self.name = name
        self.status = status  # None: no `status` events (tests, old callers)
        self.spoken = spoken or (lambda: 0)  # speech count, to spot a turn that ended without a reply
        self.events = preset.get("events") == "claude"  # stream-json: tool calls become "working" labels
        self.preset = preset
        self.cwd, self.home = Path(cwd), Path(home)
        self.speak, self.show = speak, show
        self.capture = preset["capture_reply"] if capture_reply is None else capture_reply
        self.state_file = self.home / "agent-session.json"
        self._q: asyncio.Queue[str] | None = None
        self._worker: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._epoch = 0

    def _exe(self) -> str | None:
        return shutil.which(self.preset["first"][0])

    async def healthy(self) -> bool:
        return self._exe() is not None

    async def deliver(self, text: str) -> bool:
        if self._exe() is None:
            log.warning("agent %s not found: %s", self.name, self.preset["first"][0])
            return False
        if self._q is None:
            self._q = asyncio.Queue()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work())
        self._q.put_nowait(text)
        return True

    async def idle(self) -> None:
        if self._q is not None:
            await self._q.join()

    async def stop(self) -> None:
        self._epoch += 1
        if self._q is not None:
            while not self._q.empty():
                self._q.get_nowait()
                self._q.task_done()
        if self._proc is not None:
            await _kill_tree(self._proc)

    async def _work(self) -> None:
        while True:
            text = await self._q.get()
            before = self.spoken()
            try:
                await self._turn(text)
            except Exception:
                log.exception("agent turn failed")
            finally:
                self._q.task_done()
            if self.status and self.spoken() == before:
                await self.status("idle")  # no reply this turn: the app stops showing "Thinking"

    def _session(self) -> tuple[str, bool]:
        try:
            s = json.loads(self.state_file.read_text(encoding="utf-8"))
            if s.get("preset") == self.name and s.get("session"):
                return s["session"], False
        except (OSError, ValueError, AttributeError):
            pass
        return str(uuid.uuid4()), True

    async def _turn(self, text: str) -> None:
        epoch = self._epoch
        session, fresh = self._session()
        argv = list(self.preset["first" if fresh else "next"])
        exe = shutil.which(argv[0])
        if exe is None:
            log.warning("agent %s vanished", self.name)
            return
        argv[0] = exe  # full path: CreateProcess won't find a .cmd shim by bare name
        msg_file = self.home / "agent-message.txt"
        if not self.preset["stdin"]:
            msg_file.write_text(text, encoding="utf-8")
        argv = [a.replace("{session}", session).replace("{message_file}", str(msg_file)) for a in argv]
        data = text.encode("utf-8") if self.preset["stdin"] else b""
        self._proc = proc = await asyncio.create_subprocess_exec(
            *argv, cwd=self.cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if self.capture or self.events else subprocess.DEVNULL,
            stderr=subprocess.PIPE, start_new_session=os.name != "nt",
            limit=STREAM_LIMIT)  # one stream-json line holds a whole tool result; asyncio's default is 64 KiB
        run = asyncio.ensure_future(self._stream(proc, data) if self.events else proc.communicate(data))
        done, _ = await asyncio.wait({run}, timeout=TURN_TIMEOUT_S)
        if not done:
            await self.speak(STILL_WORKING_MSG, True)
        try:
            out, err = await run
        except Exception:
            await _kill_tree(proc)  # nothing reads its pipes any more: don't leave it blocked on a full one
            raise
        finally:
            self._proc = None
        if epoch != self._epoch:
            return  # stopped: drop this turn's reply
        if proc.returncode != 0:
            log.warning("agent %s exit %s: %s", self.name, proc.returncode,
                        (err or b"").decode("utf-8", "replace")[-500:])
            await self.speak(FAILED_MSG, True)  # signed out, usage limit, crash: never silent
            return
        if fresh:
            self.state_file.write_text(json.dumps({"preset": self.name, "session": session}),
                                       encoding="utf-8")
        if self.capture and out:
            await self._reply(out.decode("utf-8", "replace"))

    async def _stream(self, proc: asyncio.subprocess.Process, data: bytes) -> tuple[bytes, bytes]:
        """stream-json run: tool calls -> status "working" as they happen. Returns (result text, stderr)."""
        async def feed() -> None:
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass

        async def events() -> bytes:
            result = b""
            async for raw in proc.stdout:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "assistant":
                    for b in (ev.get("message") or {}).get("content") or []:
                        if isinstance(b, dict) and b.get("type") == "tool_use" and self.status:
                            if label := tool_label(b):
                                await self.status("working", label)
                elif ev.get("type") == "result":
                    result = str(ev.get("result") or "").encode("utf-8")
            return result

        _, out, err, _ = await asyncio.gather(feed(), events(), proc.stderr.read(), proc.wait())
        return out, err

    async def _reply(self, full: str) -> None:
        sentences = split_sentences(full)
        if not sentences:
            return
        await self.speak(" ".join(sentences[:2]), True)
        if len(sentences) > 2:  # ponytail: short replies are fully spoken, no .txt
            d = self.home / "replies"
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"reply-{datetime.now():%Y%m%d-%H%M%S-%f}.txt"
            p.write_text(full.strip() + "\n", encoding="utf-8")
            await self.show(p, "Full reply")


def make_adapter(cfg, speak: Speak, show: Show, home: Path | None = None,
                 status: Status | None = None, spoken: Callable[[], int] | None = None) -> Adapter:
    """cfg: relay.config.AgentConfig. home: the package home (agent-session.json, replies/)."""
    if cfg.adapter == "herdr":
        if not cfg.terminal_file:
            raise ValueError("herdr adapter needs agent.terminal_file")
        return HerdrAdapter(cfg.terminal_file, speak=speak, show=show, home=home)
    if cfg.adapter != "headless":
        raise ValueError(f"unknown agent adapter: {cfg.adapter!r}")
    presets = load_presets()
    if cfg.preset not in presets:
        raise ValueError(f"unknown agent preset: {cfg.preset!r}")
    preset = dict(presets[cfg.preset])
    if cfg.preset == "custom":
        if not cfg.cmd:
            raise ValueError("custom agent preset needs agent.cmd")
        preset["first"] = preset["next"] = list(cfg.cmd)
    home = Path(home) if home else (Path(cfg.cwd) if cfg.cwd else None)
    if home is None:
        raise ValueError("make_adapter needs home or agent.cwd")
    cwd = Path(cfg.cwd) if cfg.cwd else home / "agent"
    return HeadlessAdapter(cfg.preset, preset, cwd, home, speak, show, cfg.capture_reply, status, spoken)
