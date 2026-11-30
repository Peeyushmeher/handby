"""E2E: live relay -> fake phone (joins as the paired phone, dev_lk). ONLY while the real app is off.

Run: .venv\\Scripts\\python tests\\e2e_show.py   (relay must run the current code)
"""
import asyncio
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from livekit import rtc  # noqa: E402

from relay.main import CFG, OUTBOX  # noqa: E402
import dev_lk  # noqa: E402
from relay.show import TOPIC  # noqa: E402

SHOW = [sys.executable, str(ROOT / "bin" / "show.py")]


def phone_joined_in_log() -> bool:
    lines = re.findall(r"phone (joined|left)", (ROOT / "relay.log").read_text(encoding="utf-8", errors="replace"))
    return bool(lines) and lines[-1] == "joined"


async def main() -> None:
    if phone_joined_in_log():
        sys.exit("ABORT: relay.log says the real phone is joined; run only while the app is off")
    got: asyncio.Queue = asyncio.Queue()

    async def read(reader):
        data = b"".join([c async for c in reader])
        await got.put((reader.info.name, reader.info.attributes.get("caption"), data))

    tasks = set()

    async def join():
        room = rtc.Room()
        room.register_byte_stream_handler(TOPIC, lambda r, _w: tasks.add(asyncio.create_task(read(r))))
        await room.connect(dev_lk.url(CFG), dev_lk.token(dev_lk.phone_identity(CFG), cfg=CFG))
        return room

    with tempfile.TemporaryDirectory() as d:
        png, pdf = Path(d) / "e2e.png", Path(d) / "e2e.pdf"
        png.write_bytes(os.urandom(1024 * 1024))
        pdf.write_bytes(b"%PDF-1.4 e2e " + os.urandom(1000))
        room = await join()
        await asyncio.sleep(2)  # relay sees the join
        subprocess.run([*SHOW, str(png), "e2e caption"], check=True)
        name, cap, data = await asyncio.wait_for(got.get(), 15)
        assert data == png.read_bytes() and cap == "e2e caption", (name, cap)
        await asyncio.sleep(0.5)
        assert (OUTBOX / "sent" / name).exists(), name
        await room.disconnect()
        await asyncio.sleep(2)
        r = subprocess.run([*SHOW, str(pdf), "queued"], capture_output=True, text=True, check=True)
        assert "phone away" in r.stdout, r.stdout
        room = await join()
        name, cap, data = await asyncio.wait_for(got.get(), 15)
        assert data == pdf.read_bytes() and cap == "queued", (name, cap)
        await room.disconnect()
    print("E2E SHOW OK")


asyncio.run(main())
