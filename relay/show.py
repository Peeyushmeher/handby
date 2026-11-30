"""`show`: disk outbox of files for the phone, flushed as LiveKit byte streams while it is connected.

stdlib only; relay/main.py supplies `send` (LocalParticipant.send_file) and `connected`.
"""
import asyncio
import itertools
import json
import logging
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("relay.show")

ALLOWED = {".png", ".jpg", ".jpeg", ".heic", ".gif", ".pdf", ".txt", ".md", ".mp4", ".mov"}
SHOW_MAX_BYTES = 100 * 1024 * 1024
TOPIC = "show"
MAX_NAME = 80
_seq = itertools.count()  # ponytail: per-process; ts + exists() check covers restarts


def safe_name(name: str) -> str:
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    stem, ext = os.path.splitext(base)
    return (stem or "file")[: MAX_NAME - len(ext)] + ext.lower()


def validate(path: Path) -> str | None:
    if not path.exists():
        return f"not found: {path}"
    if not path.is_file():
        return f"not a file: {path}"
    if path.suffix.lower() not in ALLOWED:
        return f"file type {path.suffix or '(none)'} not allowed; use one of {' '.join(sorted(ALLOWED))}"
    size = path.stat().st_size
    if size == 0:
        return f"empty file: {path}"
    if size > SHOW_MAX_BYTES:
        return f"too big: {size} B > {SHOW_MAX_BYTES} B"
    return None


def _unique(name: str, folder: Path, now: datetime | None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    ts = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    while True:
        p = folder / f"{ts}-{next(_seq):06d}-{safe_name(name)}"
        if not p.exists():
            return p


def enqueue(src: Path, caption: str, outbox: Path, now: datetime | None = None) -> Path:
    q = _unique(src.name, outbox, now)
    shutil.copy2(src, q)
    Path(str(q) + ".json").write_text(json.dumps({"caption": caption}), encoding="utf-8")
    return q


def pending(outbox: Path) -> list[Path]:
    if not outbox.is_dir():
        return []
    return sorted(p for p in outbox.iterdir() if p.is_file() and p.suffix != ".json")


def caption_of(queued: Path) -> str:
    try:
        return json.loads(Path(str(queued) + ".json").read_text(encoding="utf-8"))["caption"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


SEND_TRIES = 3  # then the item goes to outbox/failed so later shows aren't stuck behind it


class Shower:
    def __init__(self, outbox: Path, send: Callable[[Path, str], Awaitable[None]],
                 connected: Callable[[], bool]):
        self.outbox, self.send, self.connected = outbox, send, connected
        self._lock = asyncio.Lock()
        self._tries: dict[str, int] = {}  # al-fable-2 #13: failed sends per item since this relay started

    async def flush(self) -> int:
        sent = 0
        async with self._lock:
            while self.connected():
                items = pending(self.outbox)
                if not items:
                    break
                q = items[0]
                try:
                    await self.send(q, caption_of(q))
                except Exception as e:
                    log.warning("show send failed %s: %s", q.name, e)
                    if self.connected():  # the phone dropping mid-send is not the file's fault
                        self._tries[q.name] = n = self._tries.get(q.name, 0) + 1
                        if n >= SEND_TRIES:
                            self._move(q, "failed")
                    break
                self._move(q, "sent")
                sent += 1
        return sent

    def _move(self, q: Path, to: str) -> None:
        self._tries.pop(q.name, None)
        done = self.outbox / to
        done.mkdir(exist_ok=True)
        q.replace(done / q.name)
        side = Path(str(q) + ".json")
        if side.exists():
            side.replace(done / side.name)


# --- upload: phone -> PC photos ---

UPLOAD_TOPIC = "upload"
UPLOAD_EXT = {".jpg", ".jpeg", ".png", ".heic", ".gif"}  # tagged [image: ...]; anything else is [file: ...]
TEXT_MAX_BYTES = 1024 * 1024
TEXT_INLINE_CHARS = 4000  # longer pastes go to a .txt in the inbox (keeps the hc send command line short)


def inbox_path(name: str, inbox: Path, now: datetime | None = None) -> Path:
    return _unique(name, inbox, now)


async def _read_text(reader) -> str:
    buf = b""
    async for chunk in reader:
        buf += chunk
        if len(buf) > TEXT_MAX_BYTES:
            raise ValueError(f"over {TEXT_MAX_BYTES} B")
    return buf.decode("utf-8", errors="replace")


async def receive_upload(reader, inbox: Path,
                         on_image: Callable[..., Awaitable[None]],
                         on_text: Callable[[str], Awaitable[None]] | None = None) -> Path | None:
    """Phone -> PC. Attribute kind=text: typed text (inline, or a .txt if long). Else a file for the inbox."""
    name = reader.info.name or ""
    attrs = reader.info.attributes or {}
    if attrs.get("kind") == "text" and on_text:
        try:
            text = await _read_text(reader)
        except Exception as e:
            reader.close()
            log.warning("text dropped: %s", e)
            return None
        if len(text) <= TEXT_INLINE_CHARS:
            await on_text(text)
            return None
        path = inbox_path("text.txt", inbox)
        path.write_text(text, encoding="utf-8")
        log.info("long text saved %s (%d chars)", path, len(text))
        await on_image(str(path), "pasted text", "file")
        return path
    path, size = inbox_path(name, inbox), 0
    try:
        with path.open("wb") as f:
            async for chunk in reader:
                size += len(chunk)
                if size > SHOW_MAX_BYTES:
                    raise ValueError(f"over {SHOW_MAX_BYTES} B")
                f.write(chunk)
    except Exception as e:
        reader.close()
        path.unlink(missing_ok=True)
        log.warning("upload dropped %r: %s", name, e)
        return None
    log.info("upload saved %s (%d B)", path, size)
    await on_image(str(path), attrs.get("caption", ""), "image" if path.suffix in UPLOAD_EXT else "file")
    return path
