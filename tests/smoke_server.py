"""Smoke test: LiveKit answers list_rooms on the Tailscale IP."""
import asyncio
import os
from pathlib import Path

import sys

from livekit import api

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dev_lk  # noqa: E402
from relay.config import load_config  # noqa: E402


async def main():
    lk = api.LiveKitAPI(f"http://{os.environ['BV_TAILSCALE_IP']}:7880",
                        *dev_lk.keys(load_config().home))  # P6: the in-process helper's key pair
    try:
        await asyncio.wait_for(lk.room.list_rooms(api.ListRoomsRequest()), 10)
    finally:
        await lk.aclose()
    print("OK")


asyncio.run(main())
