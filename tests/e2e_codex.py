"""ChatGPT (Codex) end to end, without the phone: a temp BV_HOME on ports 17880/18787/18788 (never the live install),
`init --agent codex` (headless `codex exec`, voice rules in AGENTS.md) -> `up --foreground` -> pair -> join as the
phone -> publish Kokoro "What is two plus two? Answer in one word." -> the relay's speech-to-text -> `codex exec`
(the real CLI, signed in with ChatGPT) -> its stdout reply is spoken back: relay audio reaches the "phone".
Uses a little of the ChatGPT account's quota. Needs: codex signed in, Kokoro + Whisper models (BV_MODELS or
~/.handby/models: copied into the temp home), livekit-server (BV_LIVEKIT_SERVER). Prints CODEX E2E OK.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e2e_fresh_install as fi  # noqa: E402


async def talk(url, ctx, code, speech, home: Path) -> None:
    import aiohttp
    import numpy as np
    from livekit import rtc
    async with aiohttp.ClientSession() as http:
        async with http.post(f"{url}/pair", json={"code": code, "device_name": "e2e"}, ssl=ctx) as r:
            assert r.status == 200, f"/pair {r.status}"
            dev = await r.json()
        async with http.get(f"{url}/token", ssl=ctx, headers={"Authorization": f"Bearer {dev['secret']}"}) as r:
            assert r.status == 200, f"/token {r.status}"
            tok = await r.json()
    room, frames, tasks = rtc.Room(), [], []

    async def count(track):
        async for ev in rtc.AudioStream(track):
            if np.frombuffer(bytes(ev.frame.data), dtype=np.int16).any():
                frames.append(time.monotonic())

    room.on("track_subscribed", lambda t, pub, p: p.identity == "relay" and tasks.append(asyncio.create_task(count(t))))
    await room.connect(tok["serverUrl"], tok["participantToken"])
    src = rtc.AudioSource(fi.RATE, 1)
    await room.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("mic", src),
                                               rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
    silence = b"\0" * fi.FRAME * 2

    async def mic():
        pcm = silence * 50 + speech
        for i in range(0, len(pcm) - fi.FRAME * 2 + 1, fi.FRAME * 2):
            await src.capture_frame(rtc.AudioFrame(pcm[i:i + fi.FRAME * 2], fi.RATE, 1, fi.FRAME))
        while True:
            await src.capture_frame(rtc.AudioFrame(silence, fi.RATE, 1, fi.FRAME))

    tasks.append(asyncio.create_task(mic()))
    sess = home / "agent-session.json"
    try:
        t0 = time.monotonic()
        while not sess.exists():  # written only after `codex exec` exits 0 with this preset
            assert time.monotonic() - t0 < 240, "codex exec never finished a turn in 240 s"
            await asyncio.sleep(0.5)
        print(f"codex exec finished a turn after {time.monotonic() - t0:.0f} s:", sess.read_text(encoding="utf-8"))
        while not frames or frames[-1] < t0 + 1:
            assert time.monotonic() - t0 < 270, "no relay audio after the codex turn"
            await asyncio.sleep(0.2)
        await asyncio.sleep(3)  # let the reply finish
        print(f"phone heard relay audio ({len(frames)} non-silent frames)")
    finally:
        for t in tasks:
            t.cancel()
        await room.disconnect()


def main() -> None:
    assert shutil.which("codex"), "codex not on PATH"
    assert subprocess.run([shutil.which("codex"), "login", "status"], capture_output=True).returncode == 0, \
        "codex is not signed in"
    tmp = Path(tempfile.mkdtemp(prefix="handby-codex-e2e-"))
    home = tmp / "home"
    models = Path(os.environ.get("BV_MODELS") or Path.home() / ".handby" / "models")
    shutil.copytree(models, home / "models")  # a copy: the live install's files are only read
    env = {**os.environ, "BV_HOME": str(home)}
    env.pop("BV_CONFIG", None)
    env.pop("DEEPGRAM_API_KEY", None)  # local speech-to-text, like a fresh install without a key
    fi.cli(home, env, "init", "--non-interactive", "--home", str(home), "--agent", "codex", "--network", "lan",
           "--host", fi.HOST, "--ports", f"{fi.LK_PORT},{fi.SPEAK_PORT},{fi.TOKEN_PORT}")
    cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
    assert cfg["agent"]["preset"] == "codex", cfg["agent"]
    rules = home / "agent" / "AGENTS.md"
    assert rules.exists() and "[voice]" in rules.read_text(encoding="utf-8"), "voice rules not in AGENTS.md"
    doc = subprocess.run([sys.executable, str(fi.CLI), "doctor"], env=env, capture_output=True, text=True,
                         encoding="utf-8", timeout=120).stdout
    print("doctor:", *[l for l in doc.splitlines() if "codex" in l.lower()], sep="\n  ")
    assert "OK   ChatGPT (Codex) signed in" in doc, doc
    speech = fi.kokoro_pcm(home, "What is two plus two? Answer in one word.")
    log = open(tmp / "relay.log", "w", encoding="utf-8")
    # The relay itself, in-process helper (this temp home has no helper.json). On a PC where the real safety helper
    # service is installed the relay refuses in-process mode (a deleted helper.json must not downgrade it): this
    # test-only launcher switches that one check off in its own process, so the live install is never used.
    launch = ("import asyncio, relay.main as m; m.helper_service_installed = lambda: False; asyncio.run(m.main())")
    env["PATH"] = str(home / "bin") + os.pathsep + env.get("PATH", "")
    up = subprocess.Popen([sys.executable, "-c", launch], cwd=fi.ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        fi.wait_port(fi.TOKEN_PORT, up, 180)
        url, code, fp = fi.pair_info(fi.cli(home, env, "pair", "--print-json"))
        asyncio.run(talk(url, fi.pinned_context(url, fp), code, speech, home))
    finally:
        fi.kill_tree(up)
        log.close()
    print("relay log:", tmp / "relay.log")
    print("CODEX E2E OK")


if __name__ == "__main__":
    main()
