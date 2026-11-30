"""Transport spike: byte stream between two throwaway identities in room `boss`, timed.

Never joins as `relay` / the phone identity, so the live relay and phone are untouched.
Run: .venv\\Scripts\\python tests\\smoke_bytestream.py   (needs livekit-server up)
"""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from livekit import rtc  # noqa: E402

from dev_lk import token as mint_token, url as lk_url  # noqa: E402

TX, RX, TOPIC = "show-smoke-tx", "show-smoke-rx", "show"
CAPTION = 'q "x" é\nl2'


async def main() -> None:
    got: dict[str, tuple[int, dict]] = {}
    done = asyncio.Event()

    async def read(reader: rtc.ByteStreamReader) -> None:
        n = 0
        async for chunk in reader:
            n += len(chunk)
        got[reader.info.name] = (n, dict(reader.info.attributes))
        done.set()

    tasks = set()
    rx, tx = rtc.Room(), rtc.Room()
    rx.register_byte_stream_handler(
        TOPIC, lambda r, _who: tasks.add(asyncio.create_task(read(r))))
    await rx.connect(lk_url(), mint_token(RX))
    await tx.connect(lk_url(), mint_token(TX))
    times = []
    try:
        with tempfile.TemporaryDirectory() as d:
            for mb in (1, 20):
                path = Path(d) / f"smoke{mb}.bin"
                path.write_bytes(os.urandom(mb * 1024 * 1024))
                done.clear()
                t0 = time.monotonic()
                await tx.local_participant.send_file(
                    str(path), topic=TOPIC, destination_identities=[RX],
                    attributes={"caption": CAPTION}, compress=False)
                await asyncio.wait_for(done.wait(), 120)
                times.append(time.monotonic() - t0)
                n, attrs = got[path.name]
                assert n == mb * 1024 * 1024, (n, mb)
                assert attrs.get("caption") == CAPTION, attrs
    finally:
        await tx.disconnect()
        await rx.disconnect()
    print(f"SMOKE OK 1MB {times[0]:.1f}s 20MB {times[1]:.1f}s")


asyncio.run(main())
