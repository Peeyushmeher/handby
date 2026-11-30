"""Fresh-install acceptance test (plan-generic Task 0). Red until Task 6 ships the CLI.

For each reply path (R1: fake agent runs `speak --reply`; R2: --stdout-only, relay speaks stdout):
temp BV_HOME -> `<cli> init --non-interactive` (custom agent = tests/fake_agent.py, LAN,
127.0.0.1, ports 17880/18787/18788) -> `<cli> up --foreground` -> `<cli> pair --print-json`
-> POST /pair over HTTPS with the cert pinned to the QR fingerprint -> GET /token (Bearer) ->
join `boss` as the returned identity -> publish Kokoro-rendered "What time is it?" -> the fake
agent gets the utterance and >0 non-silent relay audio frames arrive within 20 s.
Needs DEEPGRAM_API_KEY in the process env (passed by name, never printed) and the Kokoro model
files (BV_MODELS, <home>/models or ./models). No Claude, herdr or Tailscale. Prints FRESH E2E OK.
"""
import asyncio
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:  # the product name lives in one constant
    from relay.naming import APP_SLUG
except ImportError:
    APP_SLUG = "handby"
CLI = ROOT / "bin" / f"{APP_SLUG}.py"
HOST = "127.0.0.1"
LK_PORT, SPEAK_PORT, TOKEN_PORT = 17880, 18787, 18788
RATE = 24000  # Kokoro's native rate
FRAME = RATE // 100  # 10 ms


def cli(home: Path, env: dict, *args: str) -> str:
    r = subprocess.run([sys.executable, str(CLI), *args], env=env, capture_output=True,
                       text=True, encoding="utf-8", timeout=300)
    assert r.returncode == 0, f"{APP_SLUG} {args[0]} exit {r.returncode}: {r.stderr[-2000:]}"
    return r.stdout


def wait_port(port: int, proc: subprocess.Popen, secs: float = 90) -> None:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        assert proc.poll() is None, f"{APP_SLUG} up exited {proc.returncode}"
        try:
            socket.create_connection((HOST, port), 1).close()
            return
        except OSError:
            time.sleep(0.5)
    raise AssertionError(f"port {port} never opened")


def pair_info(out: str) -> tuple[str, str, str]:
    """(https base url, one-time code, cert sha256) from `pair --print-json`."""
    d = json.loads(out)
    link = d.get("link") or next((v for v in d.values()
                                  if isinstance(v, str) and v.startswith(f"{APP_SLUG}://")), "")
    if link:  # <slug>://pair?v=1&m=&u=&c=&n=&fp=
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(link).query).items()}
        d = {"url": q.get("u"), "code": q.get("c"), "fp": q.get("fp"), **d}
    return d["url"].rstrip("/"), d["code"], d["fp"].replace(":", "").lower()


def pinned_context(url: str, fp: str) -> ssl.SSLContext:
    u = urllib.parse.urlsplit(url)
    pem = ssl.get_server_certificate((u.hostname, u.port or 443))
    got = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    assert got == fp, f"cert fingerprint {got} != QR fp {fp}"
    return ssl.create_default_context(cadata=pem)  # trust exactly this cert, hostname checked


def kokoro_pcm(home: Path, text: str) -> bytes:
    import numpy as np
    from kokoro_onnx import Kokoro
    dirs = [Path(p) for p in (os.environ.get("BV_MODELS"), home / "models", ROOT / "models") if p]
    d = next((p for p in dirs if (p / "kokoro-v1.0.onnx").exists()), None)
    assert d, f"Kokoro model not found in {dirs}"
    samples, rate = Kokoro(str(d / "kokoro-v1.0.onnx"), str(d / "voices-v1.0.bin")).create(
        text, voice="af_heart", speed=1.0, lang="en-us")
    assert rate == RATE, rate
    return (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()


async def talk(url: str, ctx: ssl.SSLContext, code: str, speech: bytes, agent_log: Path) -> None:
    import aiohttp
    import numpy as np
    from livekit import rtc
    async with aiohttp.ClientSession() as http:
        async with http.post(f"{url}/pair", json={"code": code, "device_name": "e2e"},
                             ssl=ctx) as r:
            assert r.status == 200, f"/pair {r.status}"
            dev = await r.json()
        async with http.post(f"{url}/pair", json={"code": code, "device_name": "e2e"},
                             ssl=ctx) as r:
            assert r.status == 401, f"reused code got {r.status}, want 401"
        async with http.get(f"{url}/token", ssl=ctx) as r:
            assert r.status == 401, f"/token without secret got {r.status}, want 401"
        async with http.get(f"{url}/token", ssl=ctx,
                            headers={"Authorization": f"Bearer {dev['secret']}"}) as r:
            assert r.status == 200, f"/token {r.status}"
            tok = await r.json()

    room = rtc.Room()
    heard = asyncio.Event()
    tasks: list[asyncio.Task] = []

    async def count(track):
        async for ev in rtc.AudioStream(track):
            if np.frombuffer(bytes(ev.frame.data), dtype=np.int16).any():
                heard.set()

    room.on("track_subscribed", lambda t, pub, p: p.identity == "relay"
            and tasks.append(asyncio.create_task(count(t))))
    await room.connect(tok["serverUrl"], tok["participantToken"])
    assert room.local_participant.identity == dev["identity"], room.local_participant.identity
    src = rtc.AudioSource(RATE, 1)
    await room.local_participant.publish_track(
        rtc.LocalAudioTrack.create_audio_track("mic", src),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
    silence = b"\0" * FRAME * 2

    async def mic():  # 0.5 s silence, the question, then an open mic
        pcm = silence * 50 + speech
        for i in range(0, len(pcm) - FRAME * 2 + 1, FRAME * 2):
            await src.capture_frame(rtc.AudioFrame(pcm[i:i + FRAME * 2], RATE, 1, FRAME))
        while True:
            await src.capture_frame(rtc.AudioFrame(silence, RATE, 1, FRAME))

    tasks.append(asyncio.create_task(mic()))
    try:
        await asyncio.sleep(0.5 + len(speech) / (RATE * 2))
        deadline = time.monotonic() + 20
        while not (agent_log.exists() and "time" in agent_log.read_text(encoding="utf-8").lower()):
            assert time.monotonic() < deadline, "no utterance reached the fake agent in 20 s"
            await asyncio.sleep(0.2)
        print("agent got:", agent_log.read_text(encoding="utf-8").strip())
        await asyncio.wait_for(heard.wait(), max(0.1, deadline - time.monotonic()))
        print("phone heard relay audio")
    finally:
        for t in tasks:
            t.cancel()
        await room.disconnect()


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
    proc.wait(10)


def run(path: str) -> None:
    tmp = Path(tempfile.mkdtemp(prefix=f"{APP_SLUG}-e2e-"))
    home, agent_log = tmp / "home", tmp / "agent_in.txt"
    env = {**os.environ, "BV_HOME": str(home), "FAKE_AGENT_LOG": str(agent_log)}
    agent = [sys.executable, str(ROOT / "tests" / "fake_agent.py")] + ([path] if path else [])
    cli(home, env, "init", "--non-interactive", "--home", str(home), "--agent", "custom",
        "--agent-cmd", json.dumps(agent), "--network", "lan", "--host", HOST,
        "--ports", f"{LK_PORT},{SPEAK_PORT},{TOKEN_PORT}")
    speech = kokoro_pcm(home, "What time is it?")
    up = subprocess.Popen([sys.executable, str(CLI), "up", "--foreground"], env=env)
    try:
        wait_port(TOKEN_PORT, up)
        url, code, fp = pair_info(cli(home, env, "pair", "--print-json"))
        asyncio.run(talk(url, pinned_context(url, fp), code, speech, agent_log))
    finally:
        kill_tree(up)
    print(f"{path or 'R1 speak'} path OK")


def main() -> None:
    if not CLI.exists():
        sys.exit(f"FAIL: {APP_SLUG} missing ({CLI.relative_to(ROOT)})")
    if not os.environ.get("DEEPGRAM_API_KEY"):
        sys.exit("FAIL: set DEEPGRAM_API_KEY in the environment")
    for port in (LK_PORT, SPEAK_PORT, TOKEN_PORT):
        with socket.socket() as s:
            if s.connect_ex((HOST, port)) == 0:
                sys.exit(f"FAIL: port {port} busy; stop whatever holds it")
    run("")
    run("--stdout-only")
    print("FRESH E2E OK")


if __name__ == "__main__":
    main()
