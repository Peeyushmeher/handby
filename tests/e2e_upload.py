"""E2E: byte stream on `upload` -> receive_upload -> inbox, between two throwaway identities.

Safe while the real phone is on: never joins as `relay` / the phone identity, never calls `hc`.
Run: .venv\\Scripts\\python tests\\e2e_upload.py   (needs livekit-server up)
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from livekit import rtc  # noqa: E402

from dev_lk import token as mint_token, url as lk_url  # noqa: E402
from relay.show import UPLOAD_TOPIC, receive_upload  # noqa: E402

TX, RX = "upload-smoke-tx", "upload-smoke-rx"


async def main() -> None:
    seen: asyncio.Queue = asyncio.Queue()

    async def record(path, caption, kind="image"):
        await seen.put((path, caption, kind))

    async def text(t):
        await seen.put(("", t, "text"))

    data = os.urandom(200 * 1024)
    with tempfile.TemporaryDirectory() as d:
        inbox, tasks = Path(d) / "inbox", set()
        rx, tx = rtc.Room(), rtc.Room()
        rx.register_byte_stream_handler(
            UPLOAD_TOPIC, lambda r, _w: tasks.add(asyncio.create_task(receive_upload(r, inbox, record, text))))
        await rx.connect(lk_url(), mint_token(RX))
        await tx.connect(lk_url(), mint_token(TX))
        try:
            await tx.local_participant.send_bytes(
                data, topic=UPLOAD_TOPIC, name="photo.jpg", destination_identities=[RX],
                attributes={"caption": "e2e cap"})
            path, caption, kind = await asyncio.wait_for(seen.get(), 15)
            await tx.local_participant.send_bytes(
                b"%PDF-1.4", topic=UPLOAD_TOPIC, name="Q3 report.pdf", destination_identities=[RX],
                attributes={"caption": ""})
            pdf, _, pdf_kind = await asyncio.wait_for(seen.get(), 15)
            await tx.local_participant.send_bytes(
                "see https://example.com".encode(), topic=UPLOAD_TOPIC, name="text.txt",
                destination_identities=[RX], attributes={"kind": "text"})
            typed = await asyncio.wait_for(seen.get(), 15)
        finally:
            await tx.disconnect()
            await rx.disconnect()
        assert caption == "e2e cap" and kind == "image", (caption, kind)
        assert pdf_kind == "file" and Path(pdf).name.endswith("Q3_report.pdf"), pdf
        assert typed == ("", "see https://example.com", "text"), typed
        assert Path(path).parent == inbox and Path(path).read_bytes() == data
    print("E2E UPLOAD OK")


asyncio.run(main())
