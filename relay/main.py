"""Relay process: LiveKit room `boss` <-> Deepgram STT / local Kokoro TTS <-> the agent adapter.

Run: .venv\\Scripts\\python -m relay.main   (start-voice.cmd does this)
"""
import asyncio
import dataclasses
import hmac
import json
import math
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import aiohttp
import numpy as np
from aiohttp import web
from dotenv import load_dotenv
from livekit import rtc

from relay import learn, voices
from relay import approvals as approvals_mod, buy as buy_mod, card as card_mod, secret as secret_mod, desktop as desktop_mod, local_stt, permissions, setup
from relay import handoff, helper_api, idle, recovery, uac
from relay.handoff import PC, PHONE
from relay.naming import APP_NAME
from relay.helper_api import HelperError
from relay.agents import make_adapter
from relay.config import Config, env_path, load_config, save_config
from relay.config import TOKEN_HEADER, local_headers, local_token  # noqa: E402
from relay.core import Relay
from relay.pairing import pair_link
from relay.show import TOPIC, UPLOAD_TOPIC, Shower, enqueue, pending, receive_upload, validate

CFG = load_config()  # $BV_CONFIG, else <home>/config.json; start-voice.cmd: a gitignored config.<name>.json

OUTBOX = CFG.home / "outbox"
INBOX = CFG.home / "inbox"
ROOM, RELAY_ID = "boss", "relay"
# livekit-server hands every client Google/Twilio STUN by default, and the SDK uses that list when
# ours is empty. A loopback-only list keeps the relay's STUN on the PC (host candidates still work:
# tailnet/LAN/loopback need no server-reflexive address).
ROOM_OPTIONS = rtc.RoomOptions(rtc_config=rtc.RtcConfiguration(
    ice_servers=[rtc.IceServer(urls=["stun:127.0.0.1:3478"])]))
CONTROL_TOPIC = "control"
REPLY_TOPIC = "reply"  # spoken text as a LiveKit text stream (the app's "Last reply")
HANDOFF_TOPIC = "handoff"  # O-0192: {"live", "pc_ready", "suggest"} to the phone (CONTRACT.md 1)
STATUS_TOPIC = "status"  # {"state": heard|thinking|working|didnt_catch|idle, "label": str} to the phone (O-0108)
STATUS_STATES = {"heard", "thinking", "working", "didnt_catch", "idle"}
STOP_PHRASE = re.compile(r"\bstop\W+stop\W+stop\b", re.I)  # matched here; never reaches the agent
LOCAL_TOKEN_REQUIRED = True  # O-0138 final A2 (tests that predate it switch it off in conftest)
SPEAK_HOST, SPEAK_PORT = "127.0.0.1", CFG.speak_port
# P6: the phone-facing /pair /token (token_port), the LiveKit secret and livekit-server live in the safety helper
# (relay/helper/web.py, lk.py); the relay asks it for its own room token and never sees a phone's secret.
TTS_RATE = 24000  # Kokoro's native rate
MODELS = Path(os.environ.get("BV_MODELS") or CFG.home / "models")
KOKORO_MODEL = MODELS / "kokoro-v1.0.onnx"  # Kokoro-82M, Apache-2.0, via kokoro-onnx (MIT)
KOKORO_VOICES = MODELS / "voices-v1.0.bin"
KOKORO_VOICE = CFG.tts_voice
STT_RATE = 16000


def deepgram_url(cfg: Config) -> str:
    return "wss://api.deepgram.com/v1/listen?" + urllib.parse.urlencode({
        "model": cfg.stt_model, "language": cfg.stt_language, "encoding": "linear16",
        "sample_rate": STT_RATE, "channels": 1, "interim_results": "true", "punctuate": "true",
        "smart_format": "true", "endpointing": cfg.stt_endpointing_ms,
    })


DEEPGRAM_URL = deepgram_url(CFG)
VOICE_AUTH_S = 3  # O-0153: the PC window's socket proves the local token within this, else it's closed
PC_ECHO_TAIL_S = 0.3  # PC mic frames are dropped while the PC plays, and this long after (its own voice)
_KOKORO_LOCK = threading.Lock()  # replies and a switch announcement may synthesize at once: one ONNX session
_BG: set = set()  # background tasks kept alive
LOCAL_SETTLE_S = 0.25  # local STT on mute: this long with no mic frames = the last words have arrived

log = logging.getLogger("relay")
LAST_HEARD = [0.0]  # when the phone last reached this PC (join, leave): the setup page shows it


class KeepAwake:
    """macOS: `caffeinate -i` while a phone is connected. A Mac idle-sleeps and drops the call.

    -i stops idle sleep only: the display may sleep, and closing the lid on battery still sleeps.
    -w <pid> makes caffeinate exit with the relay, so a crash never leaves the Mac awake.
    """

    def __init__(self, on: bool = sys.platform == "darwin"):
        self.on, self.proc = on, None

    def set(self, connected: bool) -> None:
        if not self.on:
            return
        if connected and (self.proc is None or self.proc.poll() is not None):
            try:
                self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            except OSError as e:
                log.warning("caffeinate: %s", e)
        elif not connected and self.proc is not None:
            self.proc.terminate()
            self.proc = None


AWAKE = KeepAwake()


class TrackEnded(Exception):
    pass


class _PcFrame:
    """PC window audio shaped like LiveKit's AudioFrameEvent (ev.frame.data = int16 samples), for the same STT."""
    __slots__ = ("frame", "data")

    def __init__(self, pcm: bytes):
        self.frame = self
        self.data = memoryview(pcm).cast("h")


# A subscribed track yields ~100 frames/s even when the phone is muted, so 0 frames means a dead media
# path. Seen after a livekit-server restart; only a new process healed it (.boss/bv-debug-2.md).
STALL_WINDOWS = 3  # x 10 s ticker windows


def next_empty_windows(prev: int, frames: int, expecting: bool) -> int:
    return prev + 1 if expecting and frames == 0 else 0


def split_sentences(text: str) -> list[str]:
    """Sentence-sized TTS chunks so the first one plays while the rest synthesize."""
    return [p for p in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text.strip()) if p]


def to_pcm16(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()


async def hcall(helper, method: str, args: dict | None = None):
    """A helper call off the event loop (the client is sync and may block on the socket/pipe)."""
    return await asyncio.to_thread(helper.call, method, args or {})


class Wiring:
    approvals: approvals_mod.Approvals | None = None  # P4a; tests build Wiring without it
    devices: list = []  # the helper's status()["devices"], refreshed on device events
    helper_mode = "inprocess"
    # O-0153 (pc_voice): which side is live, and the PC window. Off = always the phone, no window.
    active = PHONE
    pc_ws = None
    pc_muted = True
    pc_stt_task: asyncio.Task | None = None
    _pc_q: asyncio.Queue | None = None
    _pc_play_end = 0.0  # loop time when the audio sent to the PC window ends playing
    _phone_track = None
    _switch_lock: asyncio.Lock | None = None
    # O-0192: the switch prompt (pc_voice_suggest). It only offers; it can't call switch().
    suggester = None
    _suggest: str | None = None
    _pc_heard_at = 0.0  # monotonic time speech was last heard on the PC mic; 0 = never
    _desktop_at = -math.inf  # monotonic time of the agent's last desktop-control action (fakes PC input)
    # O-0196: bring the agent back after a restart (herdr + `handby agent start` only)
    recovery = None
    _recovery_say: str | None = None

    def __init__(self, http: aiohttp.ClientSession, cfg: Config, helper, helper_mode: str = "inprocess"):
        self.http = http
        self.cfg, self.helper, self.helper_mode = cfg, helper, helper_mode
        self.paused = False  # kill switch: nothing reaches the agent until the phone resumes
        self.phone_identity: str | None = None  # the phone in the room now (show destination)
        self.source = rtc.AudioSource(TTS_RATE, 1)
        self.relay = Relay(self._deliver, self.play, stop=self._clear_audio,
                           log_transcripts=cfg.log_transcripts, status=self.send_status)
        self.adapter = make_adapter(cfg.agent, self.relay.speak, self._show, home=cfg.home,
                                    status=self.send_status, spoken=lambda: self.relay.spoken)
        self.mic_frames = 0
        self.mic_peak = 0  # debug: max |sample| in the window (0 = silence)
        self.local_stt_on = False  # True once Deepgram failed (or there is no key): faster-whisper on this PC
        self.local = local_stt.LocalSTT(cfg.home / "models")
        self._seg: local_stt.Segmenter | None = None
        self._local_pending: set[asyncio.Task] = set()
        self.stt_task: asyncio.Task | None = None
        self.room: rtc.Room | None = None
        from kokoro_onnx import Kokoro
        self.kokoro = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
        self.voice_id = voices.current(cfg.home, KOKORO_VOICE)  # O-0146: the phone's pick; None = config voice
        self.preview_styles: dict = {}  # snippet text -> its voice, for one preview
        self.shower = Shower(OUTBOX, self._send_show, lambda: self.relay.phone_connected and not self.relay.paused
                             and (self.active == PHONE or bool(self.phone_identity)))
        self._uploads: set[asyncio.Task] = set()
        self.approvals = approvals_mod.Approvals(cfg.home, lambda t: self.relay.speak(t, True),
                                                 self._send_approval, pc_name=platform.node(), helper=helper)
        if hasattr(self.adapter, "approvals"):  # O-0170: a permission dialog in the terminal -> the approval tiers
            self.adapter.approvals = self.approvals
        self.desktop = desktop_mod.Desktop(cfg.home, self.approvals,  # O-0139: off until the panel turns it on
                                           tell=self._tell_prompt)
        self.buying = buy_mod.Buying(cfg.home, self.approvals, self._show_file)  # O-0144
        self.cards = card_mod.Cards(cfg.home, self.approvals, self.buying)  # fallback card in the OS store
        self.secrets = secret_mod.Secrets(self.cards)  # P3: phone-typed password / code / cvv; profile ask
        self.desktop.show = self._show_file  # O-0222: the allow box's picture on the phone before its Face ID card
        self.learner = learn.Learner(cfg.home, None, self.adapter.deliver, self._recording_status,  # O-0145
                                     user=cfg.user_name, interval=learn.INTERVAL_S, screen_factory=learn.native_screen)
        self.restore_stop()  # re-test F3: a restart must not clear Stop

    def restore_stop(self) -> None:
        """P6: Stop and the paired phones live in the helper; a relay that starts while it says stopped starts
        stopped (re-test F3). Helper unreachable: start stopped too (fail closed); its events resume us."""
        try:
            st = self.helper.call("status", {})
        except (HelperError, OSError) as e:
            log.warning("safety helper not reachable at start (%s): starting stopped", e)
            st = {"stopped": True, "devices": []}
        self.devices = st.get("devices") or []
        if st.get("stopped"):
            self.paused = True
            if self.approvals:
                self.approvals.halted = True

    async def _recording_status(self, text: str) -> None:
        """The visible 'recording' indicator: the phone's status line (and Lock Screen bar) while it watches."""
        await (self.send_status("working", text) if text else self.send_status("idle"))

    async def _show_file(self, path, caption: str) -> None:
        """A picture or receipt to the phone, through the same outbox as `show`."""
        from relay.show import enqueue
        await asyncio.to_thread(enqueue, Path(path), caption, OUTBOX)
        await self.shower.flush()

    def is_phone(self, identity: str) -> bool:
        """The currently paired phone (the helper's list). P6: legacy_phone_id is gone (the helper never mints it)."""
        return bool(identity) and any(identity == f"phone-{d['device_id']}" for d in self.devices)

    def has_phone_key(self) -> bool:
        return any(d.get("has_key") for d in self.devices)

    async def _deliver(self, text: str) -> bool:
        """Relay -> agent. False = the existing "offline" speech."""
        if STOP_PHRASE.search(text):
            log.info("spoken stop")
            await self.stop()
            return True
        if self.cfg.pc_voice and (to := handoff.phrase(text)):  # O-0153: never reaches the agent
            self._bg(self.switch(to, "voice"))  # its own task: switching mutes, which flushes the Relay
            return True
        if self.approvals and await self.approvals.on_voice(text):
            return True  # "yes <word>" / "no" answered a waiting approval; the agent never sees it
        if getattr(self, "learner", None) and await self.learner.heard(text):
            return True  # O-0145: narration while it watches goes to the recording, not to the agent
        if self.paused:
            log.info("paused: utterance dropped (%d chars)", len(text))
            await self.relay.speak("Paused. Tap resume first.", True)
            return True
        ok = await self.adapter.deliver(text)
        if self.recovery:  # e3: learn the live terminal + session (at most once a minute, off the loop)
            self._bg(asyncio.to_thread(self.recovery.refresh))
        if self.cfg.log_transcripts:
            log.info("utterance sent=%s: %s", ok, text)
        else:
            log.info("utterance sent=%s (%d chars)", ok, len(text))
        return ok

    async def stop(self, why: str = "stop") -> None:
        """Kill switch: no agent cooperation needed. Stays stopped (in the helper, across restarts) until resume."""
        self.paused = True
        try:
            if self.approvals:
                await asyncio.to_thread(self.approvals.kill)  # helper `stop` + every waiting approval denied
            else:
                await hcall(self.helper, "stop", {"why": why})
        except (HelperError, OSError) as e:  # still stop everything here
            log.warning("helper stop failed: %s", e)
        await self._halt_local()

    async def _halt_local(self) -> None:
        """What Stop does in this process; also run when the phone stopped through the helper's /stop (an event:
        approvals.on_event then updates its own Stop cache)."""
        self.paused = True
        if getattr(self, "learner", None) and self.learner.active:
            await self.learner.stop("kill switch", hand_off=False)  # the screen recording ends too
        self._clear_audio()
        await self.adapter.stop()
        await self.relay.speak("Stopped.", True)
        await self._pc_state()

    async def _on_control(self, packet) -> None:
        """Data topic `control`, paired phone only: {"cmd": "stop" | "resume"} = kill switch for the agent;
    {"action": "pause" | "resume"} = hold / release speech and shown files (O-0078)."""
        sender = packet.participant.identity if packet.participant else ""
        if not self.is_phone(sender):
            return
        if packet.topic == approvals_mod.TOPIC and self.approvals:
            await self.approvals.on_phone_message(sender.removeprefix("phone-"), packet.data)
            return
        if packet.topic != CONTROL_TOPIC:
            return
        try:
            msg = json.loads(packet.data)
            cmd, action = msg.get("cmd"), msg.get("action")
        except (ValueError, AttributeError):
            return
        log.info("control %s", cmd or action)
        if action == "learn":  # O-0145 Teach on the phone: {"name": str} starts, {"stop": true} stops
            try:
                await (self.learner.stop() if msg.get("stop") else self.learner.start(str(msg.get("name") or "a task")))
            except ValueError as e:
                await self.relay.speak(str(e), True)
        elif action == "voice":  # O-0146 voice picker: {"voice": id, "preview": bool}
            await self._on_voice_pick(msg.get("voice"), bool(msg.get("preview")))
        elif action == "pause":  # O-0078: hold speech + show files; nothing lost
            self.relay.pause()
        elif action == "resume":
            self.relay.resume()
            await self.shower.flush()
        elif action == "handoff" and self.cfg.pc_voice:  # O-0192 the app's switch button / accepted prompt
            via, to = msg.get("via", "button"), msg.get("to")
            by = {"button": "phone button", "suggest": "phone suggest"}.get(via) if isinstance(via, str) else None
            if by and to in (PC, PHONE) and await self.switch(to, by) and to == PHONE and self._phone_mic_on():
                await self.relay.on_unmute()  # review edit 1: else "Use phone" leaves the phone live but deaf
        elif action == "suggest_dismiss":
            if self.suggester:
                self.suggester.dismiss()  # quiet for DISMISS_S; the banner goes now, not on its next publish
                await self._publish_suggest(None)
        elif cmd == "stop":
            await self.stop()
        elif cmd == "resume":  # P6: unsigned and relayed, so no proof: the phone POSTs /resume to the helper
            log.info("data-channel resume ignored (the phone resumes over HTTPS with its own secret)")

    async def _on_voice_pick(self, vid, preview: bool) -> None:
        if vid not in voices.BY_ID:
            return
        if preview:  # this one snippet in that voice; the saved voice stays
            text = voices.snippet(vid)
            self.preview_styles[text] = voices.style(self.kokoro, vid)
            await self.relay.speak(text, True)
            return
        voices.choose(self.cfg.home, vid)
        self.voice_id = vid
        await self.relay.speak(f"Okay, I'm {voices.BY_ID[vid]['label']} now.", True)

    def resume_local(self) -> None:
        """The helper says resumed (an event, or our own proven `resume` call): the agent hears again."""
        self.paused = False
        if self.approvals:
            self.approvals.resume()  # no id: re-reads the helper's flag

    async def _send_approval(self, msg: dict) -> bool:
        """Approval cards etc. to the phone only, topic `approval` (docs/approvals.md)."""
        if not (self.room and self.phone_identity):
            return False
        await self.room.local_participant.publish_data(json.dumps(msg).encode(), reliable=True,
                                                       topic=approvals_mod.TOPIC,
                                                       destination_identities=[self.phone_identity])
        return True

    def _agent_pending(self) -> bool:
        """A Face ID card waiting, or the agent busy with a command (recent status), for the UAC watcher."""
        return bool(self.approvals and self.approvals.pending) or (
            time.monotonic() - getattr(self, "_active_at", -math.inf) < uac.PENDING_S)

    async def _tell_uac(self) -> None:
        log.warning("a UAC prompt is up while the agent works: told the phone")
        await self.send_status("working", uac.LABEL)
        await self.relay.speak(uac.MSG, False)

    async def _tell_prompt(self, msg: str) -> None:
        """O-0221: computer control refused because a macOS security prompt is up: say what it asks."""
        log.warning("a macOS security prompt is up while the agent works: told the phone")
        await self.send_status("working", "Security prompt on the Mac: needs you")
        await self.relay.speak(msg, False)

    async def send_status(self, state: str, label: str = "") -> None:
        """The app's status line (heard / thinking / working + label / didnt_catch / idle). Best effort."""
        await self._pc_json({"type": "status", "state": state, "label": label[:60]})
        if label != uac.LABEL:  # our own notice is not the agent being busy
            self._active_at = time.monotonic() if state != "idle" else -math.inf  # the agent is busy (uac watcher)
        if not (self.room and self.phone_identity):
            return
        try:
            await self.room.local_participant.publish_data(
                json.dumps({"state": state, "label": label[:60]}).encode(), reliable=True,
                topic=STATUS_TOPIC, destination_identities=[self.phone_identity])
        except Exception as e:  # a dropped phone must not break the turn
            log.warning("status not sent: %s", e)

    async def cut_off(self, identity: str) -> None:
        """After a revoke: out of the room now (O-0138 S4), and stop transcribing it. Its token can't be renewed."""
        try:
            await hcall(self.helper, "kick", {"identity": identity})
        except Exception as e:  # not in the room right now, or LiveKit down: the token can't be renewed anyway
            log.info("kick %s: %s", identity, e)
        if self.phone_identity != identity:
            return
        self.limit_subscribers(None)
        if self.stt_task and not self.stt_task.done():
            self.stt_task.cancel()
        self.phone_identity = None
        await self.relay.on_phone_left()

    async def _show(self, path: Path, caption: str) -> None:
        """The adapter's `show` (R2 full replies): the same queue as POST /show."""
        await asyncio.to_thread(enqueue, path, caption, OUTBOX)  # al-fable-2 #12: a copy of up to 100 MB
        await self.shower.flush()

    def _on_upload(self, reader, sender: str) -> None:
        """SDK calls this sync on a new `upload` stream; only the phone may upload."""
        if not self.is_phone(sender):
            reader.close()
            log.warning("upload dropped from %s: not the phone", sender)
            return
        t = asyncio.create_task(receive_upload(reader, INBOX, self.relay.on_image, self.relay.on_text))
        self._uploads.add(t)
        t.add_done_callback(self._uploads.discard)

    async def _send_show(self, path: Path, caption: str) -> None:
        loop = asyncio.get_running_loop()
        t0, size = loop.time(), path.stat().st_size
        await self.room.local_participant.send_file(
            str(path), topic=TOPIC, destination_identities=[self.phone_identity],
            attributes={"caption": caption}, compress=path.suffix in {".txt", ".md"})
        log.info("show sent %s (%d B, %.1fs)", path.name, size, loop.time() - t0)

    # --- TTS out ---
    async def play(self, text: str) -> None:
        log.info("speak: %s", text if CFG.log_transcripts else f"{len(text)} chars")
        if self.approvals:
            self.approvals.speaking = True  # echo guard (relay/approvals.py hearing())
        try:
            await self._play(text)
        finally:
            if self.approvals:
                self.approvals.speaking = False

    async def _play(self, text: str) -> None:
        await self._send_reply_text(text)
        frame_bytes = TTS_RATE // 100 * 2  # 10 ms mono s16
        buf = b""
        loop = asyncio.get_running_loop()
        t0, nbytes, first = loop.time(), 0, None
        async for chunk in self._kokoro_pcm(text, self.preview_styles.pop(text, None)):
            if first is None:
                first = loop.time() - t0
            nbytes += len(chunk)
            buf = await self._pcm_out(buf + chunk)
        if buf:
            await self._pcm_out(buf + b"\0" * (frame_bytes - len(buf)))
        if self.active == PC:
            await asyncio.sleep(max(0.0, self._pc_play_end - loop.time()))
        else:
            await self.source.wait_for_playout()
        log.info("played %d bytes (%.1fs audio) in %.1fs, first audio %.2fs", nbytes,
                 nbytes / 2 / TTS_RATE, loop.time() - t0, first or 0)

    async def _send_reply_text(self, text: str) -> None:
        """The app shows the latest spoken text ("Last reply") from text stream topic `reply`. Never blocks speech."""
        await self._pc_json({"type": "reply", "text": text})
        if not (self.room and self.phone_identity):
            return
        try:
            await self.room.local_participant.send_text(text, topic=REPLY_TOPIC,
                                                         destination_identities=[self.phone_identity])
        except Exception as e:  # a dropped phone must not cost the spoken reply
            log.warning("reply text not sent: %s", e)

    def _voice_style(self):
        return voices.style(self.kokoro, self.voice_id) if self.voice_id else KOKORO_VOICE

    def _kokoro_synth(self, sentence: str, style=None) -> bytes:
        with _KOKORO_LOCK:
            samples, _rate = self.kokoro.create(sentence, voice=self._voice_style() if style is None else style,
                                                speed=1.0, lang="en-us")
        return to_pcm16(samples)

    async def _kokoro_pcm(self, text: str, style=None):
        """Synthesize sentence n+1 in a thread while sentence n plays (one at a time: one ONNX session)."""
        parts = split_sentences(text)
        nxt = asyncio.ensure_future(asyncio.to_thread(self._kokoro_synth, parts[0], style)) if parts else None
        for i in range(len(parts)):
            pcm = await nxt
            if i + 1 < len(parts):
                nxt = asyncio.ensure_future(asyncio.to_thread(self._kokoro_synth, parts[i + 1], style))
            yield pcm

    async def _push(self, pcm: bytes) -> None:
        await self.source.capture_frame(rtc.AudioFrame(pcm, TTS_RATE, 1, len(pcm) // 2))

    async def _pcm_out(self, pcm: bytes, side: str | None = None) -> bytes:
        """TTS audio to the live side (or `side`): the phone gets 10 ms LiveKit frames, the PC window the whole
        chunk. Returns what is left over (under one frame, phone only)."""
        if (side or self.active) == PC:
            if self.pc_ws is not None:
                now = asyncio.get_running_loop().time()
                self._pc_play_end = max(self._pc_play_end, now) + len(pcm) / 2 / TTS_RATE
                try:
                    await self.pc_ws.send_bytes(pcm)
                except Exception as e:  # the window went away: pc_detach hands back to the phone
                    log.info("pc audio not sent: %s", e)
            return b""
        frame_bytes = TTS_RATE // 100 * 2
        while len(pcm) >= frame_bytes:
            await self._push(pcm[:frame_bytes])
            pcm = pcm[frame_bytes:]
        return pcm

    # --- O-0153: the PC window (pc_voice) ---
    def _clear_audio(self) -> None:
        """Barge-in / Stop / a switch: drop what is buffered for the speaker, on the phone and in the PC window."""
        self.source.clear_queue()
        if self.pc_ws is not None:
            self._pc_play_end = 0.0
            self._bg(self._pc_json({"type": "clear"}))

    @staticmethod
    def _bg(coro) -> None:
        t = asyncio.create_task(coro)
        _BG.add(t)
        t.add_done_callback(_BG.discard)

    async def _pc_json(self, msg: dict) -> None:
        if self.pc_ws is None:
            return
        try:
            await self.pc_ws.send_json(msg)
        except Exception as e:
            log.info("pc window message not sent: %s", e)

    async def _pc_state(self) -> None:
        await self._pc_json({"type": "state", "active": self.active, "muted": self.pc_muted,
                             "paused": bool(self.paused)})

    async def _send_handoff(self) -> None:
        """O-0192: which side is live, to the paired phone only (never broadcast; nothing with pc_voice off)."""
        if not (self.cfg.pc_voice and self.room and self.phone_identity):
            return
        msg = {"live": self.active, "pc_ready": self.pc_ws is not None, "suggest": self._suggest}
        try:
            await self.room.local_participant.publish_data(
                json.dumps(msg).encode(), reliable=True, topic=HANDOFF_TOPIC,
                destination_identities=[self.phone_identity])
        except Exception as e:
            log.warning("handoff state not sent: %s", e)

    def _phone_mic_on(self) -> bool:
        p = self.room.remote_participants.get(self.phone_identity or "") if self.room else None
        return bool(p) and any(pub.kind == rtc.TrackKind.KIND_AUDIO and not pub.muted
                               for pub in p.track_publications.values())

    def _heard(self, text: str) -> None:
        if text.strip() and self.active == PC:  # with the PC live only the PC mic is transcribed
            self._pc_heard_at = time.monotonic()

    def _suggest_state(self) -> dict:
        loop_now = asyncio.get_running_loop().time()
        busy = bool(self.paused or (self.approvals and (self.approvals.pending or self.approvals.speaking))
                    or time.monotonic() - self._desktop_at < handoff.DESKTOP_S or self._pc_play_end > loop_now)
        return {"live": self.active, "pc_ready": self.pc_ws is not None, "busy": busy}

    async def _publish_suggest(self, to: str | None) -> None:
        self._suggest = to
        await self._send_handoff()  # the phone's banner only: the PC page has no suggestion row (review edit 8)

    def _start_suggester(self) -> None:
        """O-0192: both flags on. Idle time and the Tailscale check never leave this computer."""
        mode = self.cfg.network.mode
        self.suggester = handoff.Suggester(
            self._suggest_state, idle.idle_seconds,
            lambda: handoff.at_home(mode, idle.tailscale_status() if mode == "tailscale" else None),
            lambda: time.monotonic() - self._pc_heard_at if self._pc_heard_at else math.inf,
            self._publish_suggest)
        self._bg(self.suggester.run())

    async def _say_on(self, side: str, text: str) -> None:
        """A switch announcement on one side only, outside the reply queue."""
        if (side == PC and self.pc_ws is None) or (side == PHONE and not (self.room and self.phone_identity)):
            return
        try:
            buf = b""
            async for pcm in self._kokoro_pcm(text):
                buf = await self._pcm_out(buf + pcm, side)
        except Exception as e:
            log.warning("switch announcement not played: %s", e)

    def _start_phone_stt(self) -> None:
        if self.stt_task and not self.stt_task.done():
            self.stt_task.cancel()
        if self._phone_track is not None:
            self.stt_task = asyncio.create_task(self.stt(self._phone_track))

    def _start_pc_stt(self) -> None:
        if self.pc_stt_task and not self.pc_stt_task.done():
            self.pc_stt_task.cancel()
        self.pc_stt_task = asyncio.create_task(self._stt_loop(self._pc_frames()))

    async def _pc_frames(self):
        q = self._pc_q
        while True:
            yield _PcFrame(await q.get())

    def pc_audio(self, pcm: bytes) -> bool:
        """16 kHz mono PCM16 from the window. Only while the PC is live, its mic on, and it isn't speaking (echo)."""
        if self.active != PC or self.pc_muted or self.pc_ws is None or self._pc_q is None or len(pcm) % 2:
            return False
        if asyncio.get_running_loop().time() < self._pc_play_end + PC_ECHO_TAIL_S:
            return False
        try:
            self._pc_q.put_nowait(bytes(pcm))
        except asyncio.QueueFull:
            return False
        self._last_frame = time.monotonic()
        return True

    async def switch(self, to: str, by: str) -> bool:
        """Make `to` the live side. The PC mic always starts muted (only a click at the PC turns it on)."""
        if not self.cfg.pc_voice or to not in (PC, PHONE):
            return False
        if self._switch_lock is None:
            self._switch_lock = asyncio.Lock()
        async with self._switch_lock:
            if to == self.active:
                return False
            if to == PC and self.pc_ws is None:
                await self._say_on(PHONE, f"Press Talk here in the {APP_NAME} window first.")
                return False
            old = self.active
            if not self.relay.muted:
                await self._muted()  # words said so far go out; nothing more is heard until someone unmutes
            self.active, self.pc_muted = to, True
            self._suggest = None  # a prompt for the old side is moot now (the Suggester clears on its next tick)
            self._clear_audio()
            if to == PC:
                if self.stt_task and not self.stt_task.done():
                    self.stt_task.cancel()
                self._start_pc_stt()
                self.relay.set_hold(False)  # the phone's "other audio playing" hold is about the phone's speaker
                await self.relay.on_phone_joined()  # replies may play with no phone in the room
            else:
                if self.pc_stt_task and not self.pc_stt_task.done():
                    self.pc_stt_task.cancel()
                self._start_phone_stt()
                if not self.phone_identity:
                    await self.relay.on_phone_left()
            log.info("live on the %s now (%s)", to, by)
            try:
                await hcall(self.helper, "audit_write",
                            {"event": "handoff", "fields": {"to": to, "from": old, "by": by}})
            except Exception as e:
                log.warning("handoff not audited: %s", e)
            await self._pc_state()
            await self._send_handoff()
            if old == PC and self.pc_ws is None:
                await self._say_on(PHONE, "Back on your phone.")
            else:
                await self._say_on(old, "Moved to your computer." if to == PC else "Moved to your phone.")
            return True

    async def pc_mic(self, on: bool) -> None:
        """The window's mic button: on = take over (if needed) and listen; off = mute."""
        if on:
            if self.active != PC and not await self.switch(PC, "pc mic"):
                return await self._pc_state()
            self.pc_muted = False
            await self.relay.on_unmute()
        elif not self.pc_muted:
            self.pc_muted = True
            if self.active == PC:
                await self._muted()
        await self._pc_state()

    async def pc_command(self, msg) -> None:
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "mic":
            await self.pc_mic(msg.get("on") is True)
        elif kind == "take_over":
            await self.switch(PC, "pc button")
        elif kind == "to_phone":
            await self.switch(PHONE, "pc button")
        elif kind == "stop":
            await self.stop("pc window")

    async def pc_attach(self, ws) -> None:
        """One window at a time: a new one replaces the old (which is closed); the phone stays live."""
        old = self.pc_ws
        if old is not None and self.active == PC:
            await self.switch(PHONE, "new pc window")
        self.pc_ws, self._pc_q, self.pc_muted = ws, asyncio.Queue(maxsize=500), True
        if old is not None:
            try:
                await old.close(code=4000, message=b"replaced")
            except Exception:
                pass
        await self._pc_state()
        await self._send_handoff()

    async def pc_detach(self, ws) -> None:
        """The window closed, crashed, slept (heartbeat) or was replaced: the phone is live again at once."""
        if ws is not self.pc_ws:
            return
        self.pc_ws = None
        if self.pc_stt_task and not self.pc_stt_task.done():
            self.pc_stt_task.cancel()
        if self.active == PC:
            await self.switch(PHONE, "pc window closed")
        await self._send_handoff()  # pc_ready false

    # --- STT in ---
    async def stt(self, track: rtc.Track) -> None:
        """Phone mic -> Deepgram -> Relay. Reconnects to Deepgram until the track goes away. With no key, or
        once Deepgram refuses the key (credit used up) or can't be reached 3 times, local Whisper instead."""
        stream = rtc.AudioStream(track, sample_rate=STT_RATE, num_channels=1)
        try:
            await self._stt_loop(stream.__aiter__())
        finally:
            await stream.aclose()

    async def _stt_loop(self, frames) -> None:
        """The phone's track or the PC window's frames -> Deepgram (or local Whisper) -> Relay."""
        net_fails = 0
        try:
            while True:
                key = os.environ.get("DEEPGRAM_API_KEY")
                if not key or self.local_stt_on:
                    await self._local_session(frames)
                    return
                try:
                    async with self.http.ws_connect(DEEPGRAM_URL, headers={"Authorization": f"Token {key}"}) as ws:
                        log.info("deepgram connected")
                        net_fails = 0
                        await self._stt_session(ws, frames)
                except TrackEnded:
                    return
                except aiohttp.WSServerHandshakeError as e:
                    log.warning("deepgram refused: %s", e.status)
                    if e.status in (401, 402, 403):  # bad key, or the credit is used up
                        await self._go_local(f"Deepgram said {e.status}")
                    else:
                        net_fails += 1
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    log.warning("deepgram error: %s", e)
                    net_fails += 1
                if net_fails >= 3:
                    await self._go_local("Deepgram can't be reached")
                log.info("deepgram closed, reconnecting")
                await asyncio.sleep(1)
        except TrackEnded:
            return

    async def _go_local(self, why: str) -> None:
        if self.local_stt_on:
            return
        self.local_stt_on = True
        log.warning("speech-to-text: %s; using local Whisper from now on", why)
        await self.relay.speak("Deepgram isn't working, so I'm using this computer's own speech recognition. "
                               "It's a little slower.", True)

    async def _local_session(self, frames) -> None:
        log.info("speech-to-text: local Whisper (%s)", local_stt.MODEL)
        self._seg = local_stt.Segmenter()
        async for ev in frames:
            self.mic_frames += 1
            d = ev.frame.data
            if len(d):
                self.mic_peak = max(self.mic_peak, max(d), -min(d))
            self._last_frame = time.monotonic()
            if (u := self._seg.feed(bytes(d))) is not None:
                self._local_hear(u)
        raise TrackEnded

    def _local_hear(self, pcm: bytes) -> None:
        async def go():
            text = await self.local.transcribe(pcm)  # in order: LocalSTT runs one at a time
            if text and not (self.approvals and not self.approvals.hearing()):
                self._heard(text)
                await self.relay.on_transcript(text, True)
        t = asyncio.create_task(go())
        self._local_pending.add(t)
        t.add_done_callback(self._local_pending.discard)

    async def _local_drain(self) -> None:
        """On mute: what was said up to the mute is transcribed before the turn goes out. The mute signal
        beats the last audio frames (still in transit), so first wait until the audio stops (at most 1.5 s)."""
        t0 = time.monotonic()
        quiet = lambda: time.monotonic() - getattr(self, "_last_frame", 0) >= LOCAL_SETTLE_S  # noqa: E731
        while self._seg and not quiet() and time.monotonic() - t0 < 1.5:
            await asyncio.sleep(0.05)
        if self._seg and (u := self._seg.flush()) is not None:
            self._local_hear(u)
        if self._local_pending:
            await asyncio.gather(*self._local_pending, return_exceptions=True)

    async def _stt_session(self, ws, frames) -> None:
        async def pump():
            async for ev in frames:
                self.mic_frames += 1
                d = ev.frame.data
                if len(d):
                    self.mic_peak = max(self.mic_peak, max(d), -min(d))
                await ws.send_bytes(bytes(ev.frame.data))
            raise TrackEnded

        async def keepalive():  # muted phone sends no frames; Deepgram drops idle sockets at ~10 s
            while True:
                await asyncio.sleep(5)
                await ws.send_str('{"type": "KeepAlive"}')

        async def recv():
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                if data.get("type") != "Results":
                    continue
                text = data["channel"]["alternatives"][0]["transcript"]
                if self.approvals and not self.approvals.hearing():
                    continue  # our own approval question coming back through the phone speaker
                # speech_final is ignored: push-to-talk ends a turn on mute or SILENCE_S (relay/core.py)
                self._heard(text)
                await self.relay.on_transcript(text, bool(data.get("is_final")))

        tasks = [asyncio.create_task(c()) for c in (pump, keepalive, recv)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
        for t in done:
            if not t.cancelled() and isinstance(t.exception(), TrackEnded):
                raise TrackEnded

    # --- room ---
    def _watch_phone_track(self, track: rtc.Track, pub, participant) -> None:
        if not self.is_phone(participant.identity) or track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        self._phone_track = track
        if self.active == PHONE:  # PC live: the phone isn't transcribed (O-0153)
            self._start_phone_stt()
        if pub is not None and isinstance(getattr(pub, "muted", None), bool):
            # A (re)joined phone whose mic is already open sends no 'unmuted' event, and the mute state from its
            # last visit would drop every word: take the state from the track itself (and, if unmuted while the
            # PC is live, the phone takes over as an unmute would).
            self._on_muted(participant, pub, pub.muted)

    async def _muted(self) -> None:
        await self._local_drain()
        await self.relay.on_mute()

    def _on_muted(self, participant, pub, muted: bool) -> None:
        if self.is_phone(participant.identity) and pub.kind == rtc.TrackKind.KIND_AUDIO:
            log.info("phone %s", "muted" if muted else "unmuted")
            if self.active == PC:  # O-0153: the PC is live; unmuting on the phone takes it back
                if not muted:
                    self._bg(self._phone_takes_back())
                return
            asyncio.create_task(self._muted() if muted else self.relay.on_unmute())

    async def _phone_takes_back(self) -> None:
        if await self.switch(PHONE, "phone unmute"):
            await self.relay.on_unmute()

    def _on_phone(self, participant, joined: bool) -> None:
        if self.is_phone(participant.identity):
            log.info("phone %s", "joined" if joined else "left")
            LAST_HEARD[0] = time.time()
            AWAKE.set(joined)
            if joined:
                self.phone_identity = participant.identity
                self.limit_subscribers(participant.identity)
                self._on_attrs(participant)
            else:
                self._phone_track = None
                if self.stt_task and not self.stt_task.done():
                    self.stt_task.cancel()  # dead track; else the watchdog fires on rejoin (O-0015)
            asyncio.create_task(self._phone_joined() if joined else self._phone_gone())

    async def _phone_gone(self) -> None:
        if self.active == PHONE:  # O-0153: with the PC live, replies keep playing there
            await self.relay.on_phone_left()

    def limit_subscribers(self, phone_identity: str | None) -> None:
        """O-0138 S4: only the paired phone may subscribe to the relay's voice (a stray or revoked participant in
        the room hears nothing)."""
        if not getattr(self, "room", None):
            return
        allowed = [rtc.ParticipantTrackPermission(participant_identity=phone_identity, allow_all=True)] \
            if phone_identity else []
        try:
            self.room.local_participant.set_track_subscription_permissions(
                allow_all_participants=False, participant_permissions=allowed)
        except Exception as e:
            log.warning("subscription permissions not set: %s", e)

    def _on_attrs(self, participant) -> None:
        """Phone attribute `hold` = "1" while talk-over is OFF and another app plays audio."""
        if self.is_phone(participant.identity) and self.active == PHONE:
            self.relay.set_hold(participant.attributes.get("hold") == "1")

    def start_recovery(self) -> None:
        """O-0196: after restore_stop (in __init__) and the port bind (main()): e13, e18, e26. Once per process."""
        if self.recovery is None and recovery.enabled(self.cfg):
            self.recovery = recovery.Recovery(self.cfg)
            self._bg(self._recover())

    async def _recover(self) -> None:
        res = await asyncio.to_thread(self.recovery.run, lambda: self.paused)  # F2: read live, not once
        if res["result"] == "none":
            return
        try:
            await hcall(self.helper, "audit_write", {"event": "agent_recovery", "fields": res})
        except Exception as e:
            log.warning("agent recovery not audited: %s", e)
        self._recovery_say = recovery.say_text(res)
        if self.relay.phone_connected:
            await self._say_recovery()

    async def _say_recovery(self) -> None:
        text, self._recovery_say = self._recovery_say, None
        if text:
            await self.relay.speak(text, True)

    async def _phone_joined(self) -> None:
        await self.relay.on_phone_joined()  # sets phone_connected before the flush checks it
        await self._say_recovery()  # O-0196: once, the first time the phone is back
        await self.shower.flush()
        if self.approvals:
            await self.approvals.resend()
        await self._send_handoff()  # review edit 3: a (re)joined phone learns which side is live

    async def on_event(self, ev: dict) -> None:
        """One helper event (the phone's /stop or /resume, a pairing, a revoke, a policy change...)."""
        kind = ev.get("kind")
        if kind == "stopped" and not self.paused:
            await self._halt_local()
        elif kind == "resumed":
            self.resume_local()
        if kind in ("device_paired", "device_revoked", "key_added"):
            self.devices = (await hcall(self.helper, "status")).get("devices") or []
            self._scan_room()  # al-fable-2 #9: the new phone may have joined before this event
        if kind == "device_revoked" and ev.get("device_id"):
            await self.cut_off(f"phone-{ev['device_id']}")
        if self.approvals:
            self.approvals.on_event(ev)  # keeps its Stop cache in step

    def _scan_room(self, rejoin: bool = False) -> None:
        """The paired phone already in the room (we joined after it, or it was paired after it joined).
        rejoin: we just (re)joined the room, so a phone we knew before counts as new too."""
        room = getattr(self, "room", None)
        for p in (room.remote_participants.values() if room else ()):
            if self.is_phone(p.identity) and (rejoin or p.identity != self.phone_identity):
                self._on_phone(p, True)
                for pub in p.track_publications.values():
                    if pub.kind == rtc.TrackKind.KIND_AUDIO and pub.muted:
                        self._on_muted(p, pub, True)

    async def _resync(self) -> None:
        """The helper restarted (new boot id): events from before are gone, so re-read what they would have said."""
        st = await hcall(self.helper, "status")
        self.devices = st.get("devices") or []
        if st.get("stopped") and not self.paused:
            await self._halt_local()
        elif not st.get("stopped") and self.paused:
            self.resume_local()
        self._scan_room()

    async def watch_events(self, backoff: float = 2.0, poll_s: float = helper_api.EVENTS_MAX_WAIT_S) -> None:
        """Replaces the O-0138 file watch: the helper long-polls its own changes to us (plan §1)."""
        seq = boot = None
        while True:
            try:
                desktop_mod.prune_screens(self.cfg.home)  # re-test F5: old screenshots go even when unused
                if seq is None:  # start from now: the state at start came from status()
                    r = await hcall(self.helper, "events", {"after": 1 << 62, "timeout_s": 0})
                    seq, boot = r["seq"], r.get("boot")
                r = await hcall(self.helper, "events", {"after": seq, "timeout_s": poll_s})
                seq = r["seq"]
                if r.get("boot") != boot:  # restarted: its old events are gone, and `after` may have skipped new ones
                    boot = r.get("boot")
                    await self._resync()
                for ev in r["events"]:
                    try:
                        await self.on_event(ev)
                    except Exception as e:
                        log.warning("helper event %s: %s", ev.get("kind"), e)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # helper restarting: the client reconnects; keep asking
                log.warning("helper events: %s", e)
                await asyncio.sleep(backoff)

    async def run_room(self) -> None:
        """Stay in room `boss` forever; reconnect if LiveKit goes away."""
        if not getattr(self, "_watching", None):
            self._watching = asyncio.create_task(self.watch_events())
            if sys.platform == "win32":
                self._uac = asyncio.create_task(uac.watch(self._agent_pending, self._tell_uac))
        if self.cfg.pc_voice and self.cfg.pc_voice_suggest and self.suggester is None:
            self._start_suggester()
        while True:
            room = rtc.Room()
            gone = asyncio.Event()
            room.on("track_subscribed", self._watch_phone_track)
            room.on("track_muted", lambda p, pub: self._on_muted(p, pub, True))
            room.on("track_unmuted", lambda p, pub: self._on_muted(p, pub, False))
            room.on("participant_connected", lambda p: self._on_phone(p, True))
            room.on("participant_attributes_changed", lambda _changed, p: self._on_attrs(p))
            room.on("participant_disconnected", lambda p: self._on_phone(p, False))
            room.on("data_received", lambda pkt: asyncio.create_task(self._on_control(pkt)))
            room.on("disconnected", lambda *_: gone.set())
            room.on("local_track_subscribed", lambda t: log.info("relay-voice subscribed"))
            room.register_byte_stream_handler(UPLOAD_TOPIC, self._on_upload)
            try:
                rt = await hcall(self.helper, "room_token")  # identity "relay" only; the secret stays there
                await room.connect(rt["url"], rt["token"], ROOM_OPTIONS)
                self.room = room
                track = rtc.LocalAudioTrack.create_audio_track("relay-voice", self.source)
                await room.local_participant.publish_track(
                    track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
                self.limit_subscribers(None)  # nobody until the paired phone joins (S4)
                log.info("joined room %s", ROOM)
                self._scan_room(rejoin=True)
                await gone.wait()
                log.warning("room disconnected")
            except Exception as e:
                log.warning("room connect failed: %s", e)
            await self._phone_gone()
            AWAKE.set(False)
            try:
                await room.disconnect()
            except Exception:
                pass
            await asyncio.sleep(3)

    async def mic_ticker(self) -> None:
        empty = 0
        while True:
            await asyncio.sleep(10)
            if self.mic_frames:
                log.info("mic frames last 10s: %d, peak %d", self.mic_frames, self.mic_peak)
            expecting = bool(self.stt_task and not self.stt_task.done() and self.relay.phone_connected)
            empty = next_empty_windows(empty, self.mic_frames, expecting)
            if empty >= STALL_WINDOWS:
                # ponytail: exit and let start-voice.cmd's loop restart us; queued speech is lost.
                log.error("no mic frames for %ds with phone track subscribed; exiting for restart",
                          STALL_WINDOWS * 10)
                logging.shutdown()
                os._exit(1)
            self.mic_frames = self.mic_peak = 0


async def handle_speak(request: web.Request) -> web.Response:
    try:
        body = await request.json()
        text, reply = body["text"], body.get("reply", False)
        assert isinstance(text, str) and text.strip() and isinstance(reply, bool)
    except Exception:
        return web.json_response({"error": 'want {"text": str, "reply": bool}'}, status=400)
    n = await request.app["relay"].speak(text, reply)
    return web.json_response({"queued": n}, status=202)


async def handle_status(request: web.Request) -> web.Response:
    """POST /status {"state": "working", "label": "Searching 3 sites"}: lets any agent or hook (herdr,
    Codex, a Claude Code PreToolUse hook) drive the phone's status line. 127.0.0.1 only, like /speak."""
    try:
        body = await request.json()
        state, label = body["state"], body.get("label", "")
        assert state in STATUS_STATES and isinstance(label, str)
    except Exception:
        return web.json_response({"error": f'want {{"state": one of {sorted(STATUS_STATES)}, "label": str}}'},
                                 status=400)
    await request.app["wiring"].send_status(state, label)
    return web.json_response({"sent": True}, status=202)


def accept_show(body: object, outbox: Path) -> tuple[int, dict]:
    if not (isinstance(body, dict) and isinstance(body.get("path"), str)
            and isinstance(body.get("caption", ""), str)):
        return 400, {"error": 'want {"path": str, "caption": str}'}
    path = Path(body["path"])
    if err := validate(path):
        return 400, {"error": err}
    enqueue(path, body.get("caption", ""), outbox)
    return 202, {"queued": len(pending(outbox))}


async def handle_show(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = None
    code, out = await asyncio.to_thread(accept_show, body, OUTBOX)  # al-fable-2 #12: it copies the file
    if code == 202:
        w = request.app["wiring"]
        out["phone"] = w.relay.phone_connected
        asyncio.create_task(w.shower.flush())
    return web.json_response(out, status=code)


NEW_PHONE_ASK = "Pair a new phone with this computer? This phone will then be removed."


async def _pair_code(request: web.Request) -> tuple[dict | None, web.Response | None]:
    """O-0138 M1, now enforced by the helper: with a phone paired, a new code needs that phone's Face ID
    (pair_new_device). The relay only carries the question to the phone. -> ({url, code, fp, mode}, None)."""
    w = request.app["wiring"]
    try:
        if w and getattr(w, "approvals", None):
            r = await w.approvals.gated("pair_code", {}, "pair_new_device", {"computer": platform.node()},
                                        NEW_PHONE_ASK)
        else:
            r = await hcall(request.app["helper"], "pair_code")
    except (ValueError, HelperError) as e:
        return None, web.json_response({"error": f"a new phone needs Face ID on the phone paired now ({e}). Lost "
                                                 "that phone, or it has no Face ID? Pair at the computer with "
                                                 f"`{setup.APP_SLUG} admin pair` (needs admin)."}, status=403)
    request.app["code_at"] = time.time()  # `pair --wait-paired`: the page did make a code
    return r, None


async def handle_pair_code(request: web.Request) -> web.Response:
    """The CLI's `pair`: a fresh one-time code + where the phone redeems it. Same guard as the panel (O-0138)."""
    if bad := _setup_guard(request):
        return bad
    r, bad = await _pair_code(request)
    return bad or web.json_response({"url": r["url"], "code": r["code"], "fp": r.get("fp") or ""})


async def handle_revoke(request: web.Request) -> web.Response:
    """Loopback only (the CLI's `revoke`): POST {device_id} -> {revoked}. Cuts the phone off now."""
    if request.remote not in ("127.0.0.1", "::1"):
        return web.json_response({"error": "loopback only"}, status=403)
    try:
        device_id = (await request.json())["device_id"]
        assert isinstance(device_id, str) and device_id
    except Exception:
        return web.json_response({"error": 'want {"device_id": str}'}, status=400)
    ok = await _revoke(request, device_id, "cli")
    if ok == "no_key":
        return web.json_response({"revoked": False, "error": NO_KEY_REMOVAL.replace("<id>", device_id)}, status=403)
    if ok == "pending":
        return web.json_response({"revoked": False, "pending": True, "message": PENDING_REMOVAL.replace("<id>", device_id)}, status=202)
    return web.json_response({"revoked": ok})


# (card + notification), so an agent can't pick a quiet 10 minutes. ponytail: still not a proof of presence at the PC.
REMOVE_ASK_S = 600
# review M2: no 24 h lost-phone timer (it removed a phone on the agent's word alone). The phone says yes, or admin.
PENDING_REMOVAL = ("The phone was asked to confirm with Face ID: yes removes it now, no keeps it. Lost the phone? "
                   f"Remove it at the computer with `{setup.APP_SLUG} admin revoke <id>` (needs admin).")
NO_KEY_REMOVAL = ("This phone has no Face ID key, so only the computer's administrator can remove it: run "
                  f"`{setup.APP_SLUG} admin revoke <id>`.")


async def _revoke(request: web.Request, device_id: str, by: str) -> bool | str:
    """O-0138 M1, enforced by the helper (review M1/M2): an owner can't remove a phone without its Face ID yes. The
    relay asks it once ("remove_phone"); a lost phone, or one with no key, is removed by admin at the computer.
    Returns True (removed now), "pending" (asked), "no_key" (admin only), or False (no such phone)."""
    w, helper = request.app["wiring"], request.app["helper"]
    try:
        r = await hcall(helper, "revoke", {"device_id": device_id})
    except HelperError as e:
        if e.code == "not_found":
            return False
        if e.code == "forbidden":
            return "no_key"
        if e.code != "needs_approval":
            raise
        r = {}
    if r.get("revoked"):
        await _revoked_now(request, device_id, by)
        return True
    if w and getattr(w, "approvals", None):
        async def ask():
            a = await w.approvals.request("remove_phone", {"computer": platform.node()}, "", REMOVE_ASK_S)
            if a["decision"] == "approved":
                await hcall(helper, "revoke", {"device_id": device_id, "approval_id": a["id"]})
                await _revoked_now(request, device_id, by)
        request.app.setdefault("removals", set()).add(asyncio.ensure_future(ask()))
    return "pending"


async def _revoked_now(request: web.Request, device_id: str, by: str) -> None:
    w = request.app["wiring"]
    log.info("revoked device %s (%s)", device_id, by)
    if not w:
        return
    try:
        await w.relay.speak(f"This phone is being removed from {platform.node()}. "
                            "If you didn't do this, check the computer.", True)
    except Exception as e:  # a phone that's away must not block a revoke
        log.warning("revoke notice not spoken: %s", e)
    w.devices = [d for d in getattr(w, "devices", []) if d["device_id"] != device_id]
    await w.cut_off(f"phone-{device_id}")


def _setup_guard(request: web.Request) -> web.Response | None:
    """The page is for this PC's browser only: loopback peer, loopback Host (no DNS rebinding), same Origin."""
    if request.remote not in ("127.0.0.1", "::1") or not setup.local_request_ok(
            request.headers.get("Host", ""), request.headers.get("Origin"), request.app["cfg"].speak_port):
        return web.json_response({"error": "open this page on this computer"}, status=403)
    return None


async def handle_voice_page(request: web.Request) -> web.Response:
    """O-0153 talk page, merged into the panel by O-0208: the talk screen is /setup#talk now (same guard)."""
    if not request.app["cfg"].pc_voice:
        raise web.HTTPNotFound()
    raise web.HTTPFound("/setup#talk")


async def handle_voice_ws(request: web.Request) -> web.StreamResponse:
    """O-0153: mic PCM16 16 kHz in (binary), TTS PCM16 24 kHz out (binary), JSON both ways. The first message must
    be {"token": <the install's local token>} within VOICE_AUTH_S; nothing is heard or played before it."""
    w = request.app["wiring"]
    if not request.app["cfg"].pc_voice or w is None:
        raise web.HTTPNotFound()
    ws = web.WebSocketResponse(heartbeat=10, max_msg_size=1 << 16)
    await ws.prepare(request)
    want = (request.app["token"] or local_token(request.app["cfg"].home)).encode()  # always a real token here
    tok = b""
    try:
        m = await ws.receive(timeout=VOICE_AUTH_S)
        if m.type == aiohttp.WSMsgType.TEXT:
            t = json.loads(m.data).get("token")
            tok = t.encode() if isinstance(t, str) else b""
    except (asyncio.TimeoutError, ValueError, AttributeError, UnicodeError):
        pass
    if not tok or not hmac.compare_digest(tok, want):
        log.warning("pc window refused: missing or wrong local token")
        await ws.close(code=4401, message=b"token")
        return ws
    await w.pc_attach(ws)
    try:
        async for m in ws:
            if m.type == aiohttp.WSMsgType.BINARY:
                w.pc_audio(m.data)
            elif m.type == aiohttp.WSMsgType.TEXT:
                try:
                    msg = json.loads(m.data)
                except ValueError:
                    continue
                await w.pc_command(msg)
    finally:
        await w.pc_detach(ws)
    return ws


async def handle_setup_page(request: web.Request) -> web.Response:
    return _setup_guard(request) or web.Response(text=setup.page(), content_type="text/html",
                                                 headers={"Cache-Control": "no-store"})


async def handle_setup_status(request: web.Request) -> web.Response:
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    hst = await hcall(request.app["helper"], "status")
    st = await asyncio.to_thread(setup.status, request.app["cfg"], hst.get("devices") or [], LAST_HEARD[0],
                                 bool(w and w.relay.phone_connected), request.app["helper_mode"])
    st["paused"] = bool(w and getattr(w.relay, "paused", False))
    if request.app["cfg"].pc_voice:  # O-0153/O-0208: the talk screen's mic; off = the same payload
        st["pc_voice"] = True
    st["stopped"] = bool(hst.get("stopped"))
    st["phone_key"] = any(d.get("has_key") for d in hst.get("devices") or [])
    if st["stopped"] and not st["phone_key"]:  # boss decision: no keyless owner resume (the hole P6 closes)
        st["resume_hint"] = f"Resume from your phone, or run {setup.APP_SLUG} admin resume (needs admin)."
    st["code_at"] = request.app.get("code_at", 0)
    if w and getattr(w, "approvals", None):
        st["approvals"] = await asyncio.to_thread(w.approvals.view)
    # al-fable-2 #4: these call the helper synchronously; keep the event loop (audio, Stop) free
    if w and getattr(w, "desktop", None):
        st["desktop"] = await asyncio.to_thread(w.desktop.view)
    if w and getattr(w, "buying", None):
        st["buy_caps"] = await asyncio.to_thread(w.buying.caps)
    if w and getattr(w, "cards", None):
        st["cards"] = await asyncio.to_thread(w.cards.list)
    if w and getattr(w, "learner", None):
        st["learn"] = w.learner.view()
    perms = await asyncio.to_thread(permissions.status, request.app["helper_mode"])
    if perms:  # O-0220: the Setup screen's Permissions rows (Mac, Windows); none on Linux
        st["perms"] = perms
    signed = await agent_signed_in_cached(request.app["cfg"].agent.preset)
    if signed is not None:  # only for an agent with a browser sign-in (Claude Code, Codex) installed here
        st["agent_signed_in"], st["agent_label"] = signed, _signin(request.app["cfg"].agent.preset)[0]
    return web.json_response(st, headers={"Cache-Control": "no-store"})


async def handle_setup_pair(request: web.Request) -> web.Response:
    """A fresh one-time code as a QR (SVG). Same link as `pair` prints. The current phone stays paired
    until a new one redeems the code."""
    if bad := _setup_guard(request):
        return bad
    r, bad = await _pair_code(request)
    if bad:
        return bad
    link = pair_link(r.get("mode") or request.app["cfg"].network.mode, r["url"], r["code"], r.get("fp") or "",
                     platform.node())
    return web.json_response({"svg": setup.qr_svg(link)}, headers={"Cache-Control": "no-store"})


async def _setup_json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        body = {}
    return body if isinstance(body, dict) else {}


async def handle_setup_revoke(request: web.Request) -> web.Response:
    """Phones › Remove: same as the CLI's revoke (cuts the phone off now)."""
    if bad := _setup_guard(request):
        return bad
    device_id = (await _setup_json(request)).get("device_id")
    ok = await _revoke(request, device_id, "setup page") if isinstance(device_id, str) else False
    if ok == "no_key":
        return web.json_response({"error": NO_KEY_REMOVAL.replace("<id>", device_id)}, status=403)
    if ok == "pending":
        return web.json_response({"revoked": False, "pending": True, "message": PENDING_REMOVAL.replace("<id>", device_id)}, status=202)
    if not ok:
        return web.json_response({"error": "no such phone"}, status=404)
    return web.json_response({"revoked": True})


async def handle_setup_agent(request: web.Request) -> web.Response:
    """Agent › Use this: `init --non-interactive --agent X` (keeps every other answer), then the relay exits and
    `up` restarts it with the new config."""
    if bad := _setup_guard(request):
        return bad
    from relay.agents import load_presets
    preset = (await _setup_json(request)).get("preset")
    if preset not in load_presets() or preset == "custom":
        return web.json_response({"error": "unknown agent"}, status=400)
    cfg: Config = request.app["cfg"]
    r = await asyncio.to_thread(subprocess.run, [sys.executable, str(setup.ROOT / "bin" / f"{setup.APP_SLUG}.py"), "init", "--non-interactive", "--home", str(cfg.home), "--agent", preset],
                                capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return web.json_response({"error": (r.stderr or r.stdout).strip()[-300:]}, status=500)
    log.info("agent switched to %s (setup page); restarting", preset)
    asyncio.get_running_loop().call_later(1, os._exit, 0)  # ponytail: `up` restarts the relay in 3 s
    return web.json_response({"agent": preset})


async def handle_approval_request(request: web.Request) -> web.Response:
    """The agent asks (relay/approvals.py CLI). Blocks until approved / denied / timed out.
    Same guard as the panel: loopback peer, loopback Host, no other site's Origin."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    if not (w and getattr(w, "approvals", None)):
        return web.json_response({"decision": "denied", "reason": "approvals not running"}, status=503)
    b = await _setup_json(request)
    params, timeout = b.get("params") or {}, b.get("timeout_s")
    if not isinstance(params, dict) or not (timeout is None or isinstance(timeout, (int, float)) and timeout > 0):
        return web.json_response({"error": 'want {"action": str, "params": {str: str}, "summary": str}'}, status=400)
    try:
        if b.get("action") == "desktop_consent" and getattr(w, "desktop", None):  # O-0221: bound to the box up now
            out = await w.desktop.ask_consent(str(b.get("summary", "")), timeout, params)
        else:
            out = await w.approvals.request(b.get("action"), params, b.get("summary", ""), timeout)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response(out)


async def handle_desktop_do(request: web.Request) -> web.Response:
    """O-0139: the agent's screen / mouse / keyboard action (relay/desktop.py CLI). Same guard as the panel."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    if not (w and getattr(w, "desktop", None)):
        return web.json_response({"ok": False, "reason": "computer control not running"}, status=503)
    b = await _setup_json(request)
    args = b.get("args") or []
    if not isinstance(b.get("action"), str) or not isinstance(args, list):
        return web.json_response({"error": 'want {"action": str, "args": [str]}'}, status=400)
    w._desktop_at = time.monotonic()  # O-0192: the agent's input must not count as you at the PC (edit 5d)
    try:
        return web.json_response(await w.desktop.do(b["action"], args))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    finally:
        if b["action"] != "screenshot":  # its mouse/keyboard posts reset the OS idle time (verified on the Mac)
            idle.note_synthetic()


async def handle_buy(request: web.Request) -> web.Response:
    """O-0144 `handby buy item|pay|receipt`. Same guard as the panel; blocks while the phone is asked."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    if not (w and getattr(w, "buying", None)):
        return web.json_response({"decision": "denied", "reason": "buying not running"}, status=503)
    b, step = await _setup_json(request), request.match_info["step"]
    s = lambda k: str(b.get(k) or "")  # noqa: E731
    try:
        if step == "item":
            out = await w.buying.item(s("title"), s("image"), s("url"))
        elif step == "pay":
            out = await w.buying.pay(s("total"), s("currency"), s("merchant"), s("card"), s("item"), s("site"))
        elif step == "receipt":
            out = await w.buying.receipt(s("path"), s("payment_id"))
        else:
            return web.json_response({"error": "item, pay or receipt"}, status=404)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response(out)


async def handle_card_fill(request: web.Request) -> web.Response:
    """`handby card fill FIELD --payment ID`: the relay types the saved card; the value never comes back."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    b = await _setup_json(request)
    if not (w and getattr(w, "cards", None)):
        return web.json_response({"ok": False, "reason": "cards not running"}, status=503)
    try:
        if b.get("list"):  # `handby card list`: last 4 + expiry only
            return web.json_response({"ok": True, "cards": await asyncio.to_thread(w.cards.list)})
        return web.json_response(await w.cards.fill(str(b.get("field") or ""), str(b.get("payment_id") or "")))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_secret(request: web.Request) -> web.Response:
    """`handby secret fill KIND` / `handby profile ask KIND`: the relay types the phone's value (never returned),
    or returns the profile text. Blocks while the phone is asked."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    b = await _setup_json(request)
    if not (w and getattr(w, "secrets", None)):
        return web.json_response({"ok": False, "reason": "secrets not running"}, status=503)
    kind, site = str(b.get("kind") or ""), str(b.get("site") or "")
    try:
        if request.path == "/profile/ask":
            return web.json_response(await w.secrets.ask(kind, site))
        return web.json_response(await w.secrets.fill(kind, site, str(b.get("payment_id") or "")))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_setup_card(request: web.Request) -> web.Response:
    """Permissions > Saved card: add {number, exp, name} or remove {remove: last4}. PC panel only."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    b = await _setup_json(request)
    if not (w and getattr(w, "cards", None)):
        return web.json_response({"error": "cards not running"}, status=503)
    try:
        if b.get("remove"):
            await asyncio.to_thread(w.cards.remove, str(b["remove"]))
        else:
            await asyncio.to_thread(w.cards.add, b.get("number", ""), b.get("exp", ""), b.get("name", ""))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    except Exception as e:  # no OS store available (e.g. a Linux box without a keyring)
        return web.json_response({"error": f"couldn't use this computer's password store: {e.__class__.__name__}"},
                                 status=500)
    await w.relay.speak("Heads up: the saved cards on the computer were changed.", True)
    return web.json_response({"cards": w.cards.list()})


async def handle_learn(request: web.Request) -> web.Response:
    """O-0145 `handby learn start NAME | stop`, and the panel's Teach / Delete. Same loopback guard as the panel."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    if not (w and getattr(w, "learner", None)):
        return web.json_response({"error": "not running"}, status=503)
    b = await _setup_json(request)
    try:
        if b.get("action") == "start":
            out = await w.learner.start(str(b.get("name") or ""), str(b.get("only") or ""))
        elif b.get("action") == "stop":
            out = await w.learner.stop()
        elif b.get("action") == "forget":
            await asyncio.to_thread(w.learner.forget, str(b.get("skill") or ""))
            out = {"deleted": b.get("skill")}
        else:
            return web.json_response({"error": "action: start, stop or forget"}, status=400)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response(out)


async def handle_setup_buy(request: web.Request) -> web.Response:
    """Permissions › Spending caps (optional, off by default). PC panel only."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    b = await _setup_json(request)
    if not (w and getattr(w, "buying", None)):
        return web.json_response({"error": "buying not running"}, status=503)
    try:
        caps = await asyncio.to_thread(w.buying.set_caps, b.get("per_order"), b.get("per_day"))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    await w.relay.speak("Heads up: the spending caps were changed at the computer.", True)
    return web.json_response(caps)


async def handle_setup_desktop(request: web.Request) -> web.Response:
    """Permissions › Computer control on/off. PC panel only; on also needs Face ID on the phone (once)."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    on = (await _setup_json(request)).get("enabled")
    if not (w and getattr(w, "desktop", None)) or not isinstance(on, bool):
        return web.json_response({"error": 'want {"enabled": true|false}'}, status=400)
    if not on:
        await asyncio.to_thread(w.desktop.turn_off)
        await w.relay.speak("Computer control was turned off at the computer.", True)
        return web.json_response(w.desktop.view())
    return web.json_response(await w.desktop.turn_on())  # waits for Face ID on the phone


async def handle_setup_approvals(request: web.Request) -> web.Response:
    """Permissions › Save: the tier per action. PC only (this guard); no phone or voice route writes it."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    actions = (await _setup_json(request)).get("actions")
    if not (w and getattr(w, "approvals", None)) or not isinstance(actions, dict):
        return web.json_response({"error": 'want {"actions": {name: tier}}'}, status=400)
    # O-0138 M2: lowering a tier needs Face ID on the paired phone; P6: save() gets that proof for the helper
    try:
        pol = await w.approvals.save(actions)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"actions": pol["actions"]})


async def handle_setup_deny(request: web.Request) -> web.Response:
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    rid = (await _setup_json(request)).get("id")
    ok = bool(w and getattr(w, "approvals", None) and isinstance(rid, str) and w.approvals.deny(rid))
    return web.json_response({"denied": ok}, status=200 if ok else 404)


async def handle_setup_stop(request: web.Request) -> web.Response:
    """Kill switch from the panel: same as the phone's Stop / "stop stop stop"."""
    if bad := _setup_guard(request):
        return bad
    w = request.app["wiring"]
    if not w:
        return web.json_response({"error": "not running"}, status=503)
    if (await _setup_json(request)).get("resume"):
        # O-0138 M2, enforced by the helper: the agent must not undo its own Stop. From the panel, resume needs
        # Face ID on the phone; the phone's own Resume goes to the helper with its secret; else `admin resume`.
        if not w.has_phone_key():
            return web.json_response({"error": f"Resume from your phone, or run {setup.APP_SLUG} admin resume "
                                               "(needs admin)."}, status=403)
        try:
            await w.approvals.gated("resume", {}, "resume_agent", {}, "Resume the agent after Stop?")
        except (ValueError, HelperError) as e:
            return web.json_response({"error": f"resuming needs Face ID on the phone: {e}"}, status=403)
        w.resume_local()
        return web.json_response({"stopped": False})
    await w.stop()
    return web.json_response({"stopped": True})


async def handle_setup_perms(request: web.Request) -> web.Response:
    """O-0220 Setup › Permissions, a person's click: {"ask": accessibility|screen|screenshot|files|automation,
    "bundle"} raises that OS prompt, {"open": pane} opens its System Settings pane. Fixed lists only (400 otherwise).
    The worst an agent holding the local token can do here is open a pane or a prompt only a person can answer."""
    if bad := _setup_guard(request):
        return bad
    if not permissions.on_mac():
        return web.json_response({"error": "these permissions are Mac only"}, status=404)
    b = await _setup_json(request)
    try:
        if "open" in b:
            await asyncio.to_thread(permissions.open_pane, str(b["open"]))
            return web.json_response({"opened": b["open"]})
        return web.json_response(await asyncio.to_thread(permissions.ask, str(b.get("ask")), str(b.get("bundle") or "")))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)


def _restart_soon() -> None:
    asyncio.get_running_loop().call_later(0.5, os._exit, 0)  # ponytail: `up` restarts the relay in 3 s


async def handle_setup_restart(request: web.Request) -> web.Response:
    """`handby restart`: exit so `up` starts a relay that reads config and keys again."""
    if bad := _setup_guard(request):
        return bad
    if (await hcall(request.app["helper"], "status")).get("stopped"):  # re-test F3: no way round Stop
        return web.json_response({"error": "stopped: resume first (the phone's Resume, or the panel with Face ID)"},
                                 status=403)
    log.info("restart asked (setup page / CLI)")
    _restart_soon()
    return web.json_response({"restarting": True})


async def handle_setup_pc_voice(request: web.Request) -> web.Response:
    """Talk screen > Turn on talking here: pc_voice true in config.json, then a restart so every part reads it."""
    if bad := _setup_guard(request):
        return bad
    if (await hcall(request.app["helper"], "status")).get("stopped"):  # same rule as restart: no way round Stop
        return web.json_response({"error": "stopped: resume first (the phone's Resume, or the panel with Face ID)"},
                                 status=403)
    cfg: Config = request.app["cfg"]
    path = Path(os.environ.get("BV_CONFIG") or cfg.home / "config.json")
    await asyncio.to_thread(lambda: save_config(dataclasses.replace(load_config(path), pc_voice=True), path))
    log.info("talking on this computer turned on (setup page); restarting")
    _restart_soon()
    return web.json_response({"pc_voice": True})


def uninstall_argv(root: Path, py: str, win: bool) -> list[str]:
    """`uninstall --purge`, then (Mac) the program folder too, but only an installed one, never a checkout."""
    cli = str(root / "bin" / f"{setup.APP_SLUG}.py")
    if win:  # ponytail: Windows can't delete the running Python's folder; uninstall prints that last step
        return [py, cli, "uninstall", "--purge"]
    installed = root.name == setup.APP_NAME and root.parent.name == "Application Support"
    tail = '; cd / && rm -rf "$3"' if installed else ""
    return ["/bin/sh", "-c", 'sleep 1; "$1" "$2" uninstall --purge' + tail, "sh", py, cli] + (
        [str(root)] if installed else [])


async def handle_setup_uninstall(request: web.Request) -> web.Response:
    """O-0135: uninstall with no Terminal. Runs in its own session: it stops `up`, and with it this relay."""
    if bad := _setup_guard(request):
        return bad
    if (await _setup_json(request)).get("confirm") != "uninstall":
        return web.json_response({"error": "confirm first"}, status=400)
    win = os.name == "nt"
    kw = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if win
          else {"start_new_session": True})
    subprocess.Popen(uninstall_argv(setup.ROOT, sys.executable, win), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    log.info("uninstall asked (setup page)")
    return web.json_response({"uninstalling": True})


# O-0135: is the agent (Claude Code, Codex) signed in? The setup page polls every 3 s; the check runs at most every 30 s.
_SIGNED_IN: dict = {}


def _signin(preset: str) -> tuple[str, dict | None]:
    """(its name for people, its sign-in commands from agent_presets.json); None = no browser sign-in."""
    from relay.agents import load_presets
    p = load_presets().get(preset) or {}
    return p.get("name", preset), p.get("signin")


def _agent_exe(preset: str) -> str | None:
    if preset == "codex":
        return shutil.which("codex")
    if preset != "claude":
        return None
    exe = shutil.which("claude")
    native = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return exe or (str(native) if native.exists() else None)


async def _agent_signed_in(argv: list[str]) -> bool:
    """`claude auth status` / `codex login status`: exit 0 = signed in. Output dropped (it can show the email)."""
    try:
        p = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await asyncio.wait_for(p.wait(), 10) == 0
    except (OSError, asyncio.TimeoutError):
        return False


def _start_detached(argv: list[str]) -> None:
    """Its own session: the browser sign-in outlives this request (and a relay restart)."""
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     **({"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}))


async def agent_signed_in_cached(preset: str) -> bool | None:
    """None = the agent has no browser sign-in or isn't installed here; else signed in or not."""
    si, exe = _signin(preset)[1], _agent_exe(preset)
    if not si or not exe:
        return None
    now = time.monotonic()
    if _SIGNED_IN.get("exe") != exe or now - _SIGNED_IN.get("t", -1e9) > 30:
        _SIGNED_IN.update(exe=exe, t=now, ok=await _agent_signed_in([exe, *si["status"]]))
    return _SIGNED_IN["ok"]


async def handle_setup_agent_login(request: web.Request) -> web.Response:
    """Setup page > Sign in (O-0135): `claude auth login` / `codex login` opens the browser. For installs with no
    terminal (the Mac pkg). UNTESTED ON MAC."""
    if bad := _setup_guard(request):
        return bad
    preset = request.app["cfg"].agent.preset
    (label, si), exe = _signin(preset), _agent_exe(preset)
    if not si or not exe:
        return web.json_response({"error": f"{label} isn't installed on this computer"}, status=404)
    _start_detached([exe, *si["login"]])
    _SIGNED_IN.clear()
    return web.json_response({"started": True})


async def handle_setup_key(request: web.Request) -> web.Response:
    """Setup page › Deepgram key: the person pastes it here, so it never goes through an agent's chat.
    Written owner-only to <home>/.env; never echoed back."""
    if bad := _setup_guard(request):
        return bad
    key = (await _setup_json(request)).get("deepgram")
    if not isinstance(key, str) or not (8 <= len(key.strip()) <= 200) or any(c.isspace() for c in key.strip()):
        return web.json_response({"error": "paste the Deepgram API key (one line, no spaces)"}, status=400)
    await asyncio.to_thread(setup._cli().set_env_key, env_path(request.app["cfg"]), "DEEPGRAM_API_KEY", key.strip())
    log.info("Deepgram key saved (setup page); restarting")
    _restart_soon()
    return web.json_response({"saved": True})


async def handle_setup_calls(request: web.Request) -> web.Response:
    """Setup page › Phone calls (O-0146): the invite code from the calls service + this person's mobile. Saves the
    invite owner-only in <home>/.env (never echoed), then the service has Twilio ring the mobile: show the code."""
    if bad := _setup_guard(request):
        return bad
    from relay import calls_client
    b = await _setup_json(request)
    invite, mobile = str(b.get("invite") or "").strip(), str(b.get("mobile") or "").strip()
    try:
        calls_client.parse_invite(invite)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    if not calls_client.E164.match(mobile):
        return web.json_response({"error": "your mobile like +14165550123 (Canada/US)"}, status=400)
    cfg = request.app["cfg"]
    await asyncio.to_thread(setup._cli().set_env_key, env_path(cfg), calls_client.ENV_KEY, invite)
    async with aiohttp.ClientSession() as http:
        try:
            status, out = await calls_client.Client(http, invite).onboard(mobile)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return web.json_response({"error": f"couldn't reach the calls service: {e.__class__.__name__}"}, status=502)
    if status != 200:
        return web.json_response({"error": out.get("reason", f"the calls service said {status}")}, status=502)
    return web.json_response({"code": out["code"]})


async def handle_setup_calls_status(request: web.Request) -> web.Response:
    """Setup page › Phone calls: verified yet? and the tab. Asks the calls service (on demand, not every poll)."""
    if bad := _setup_guard(request):
        return bad
    from relay import calls_client
    invite = await asyncio.to_thread(calls_client.read_invite, request.app["cfg"])
    if not invite:
        return web.json_response({"configured": False})
    async with aiohttp.ClientSession() as http:
        try:
            status, out = await calls_client.Client(http, invite).status()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            return web.json_response({"configured": True, "error": f"calls service not reachable ({e.__class__.__name__})"})
    if status != 200:
        return web.json_response({"configured": True, "error": out.get("reason", f"the calls service said {status}")})
    return web.json_response({"configured": True, **{k: out.get(k) for k in ("mobile", "verified", "tab", "tab_limit",
                                                                              "daily_calls", "daily_minutes")}})


def speak_app(cfg: Config, helper, relay, wiring, helper_mode: str = "inprocess") -> web.Application:
    """127.0.0.1 only: /speak, /show (unauthenticated, local processes), /pair-code, the setup page and its routes.
    O-0138 S1: every route here gets the same guard as the panel (loopback peer, loopback Host, no other site's
    Origin), so a web page open on this PC can't make the phone talk or reset the pair code (CSRF, DNS rebinding).
    The CLI and local hooks send a loopback Host and no Origin, so they keep working."""

    @web.middleware
    async def local_only(request, handler):
        if bad := _setup_guard(request):
            return bad
        # O-0138 final A2: and the install's token (the page itself holds nothing; its JS sends the token)
        # /voice and /voice/ws (O-0153): the page holds nothing; its socket proves the token in its first message
        if LOCAL_TOKEN_REQUIRED and not (request.method == "GET" and request.path in
                                         ("/setup", "/setup/", "/voice", "/voice/ws")):
            if not hmac.compare_digest(request.headers.get(TOKEN_HEADER, ""), request.app["token"]):
                from relay.naming import APP_NAME as _APP, APP_SLUG as _SLUG
                return web.json_response({"error": "missing or wrong local token: open the setup page from the "
                                                   f"{_APP} icon on the Desktop or with `{_SLUG} pair`"},
                                         status=401)
        return await handler(request)

    app = web.Application(middlewares=[local_only])
    app["token"] = local_token(cfg.home) if LOCAL_TOKEN_REQUIRED else ""
    app["cfg"], app["helper"], app["helper_mode"], app["relay"], app["wiring"] = cfg, helper, helper_mode, relay, wiring
    app.router.add_post("/speak", handle_speak)
    app.router.add_post("/show", handle_show)
    app.router.add_post("/status", handle_status)
    app.router.add_post("/pair-code", handle_pair_code)
    app.router.add_post("/revoke", handle_revoke)
    app.router.add_get("/setup", handle_setup_page)
    app.router.add_get("/voice", handle_voice_page)
    app.router.add_get("/voice/ws", handle_voice_ws)
    app.router.add_get("/setup/status", handle_setup_status)
    app.router.add_post("/setup/pair", handle_setup_pair)
    app.router.add_post("/setup/revoke", handle_setup_revoke)
    app.router.add_post("/setup/agent", handle_setup_agent)
    app.router.add_post("/approvals/request", handle_approval_request)
    app.router.add_post("/setup/approvals", handle_setup_approvals)
    app.router.add_post("/desktop/do", handle_desktop_do)
    app.router.add_post("/setup/desktop", handle_setup_desktop)
    app.router.add_post("/buy/{step}", handle_buy)
    app.router.add_post("/setup/buy", handle_setup_buy)
    app.router.add_post("/learn", handle_learn)
    app.router.add_post("/setup/agent-login", handle_setup_agent_login)
    app.router.add_post("/card/fill", handle_card_fill)
    app.router.add_post("/secret/fill", handle_secret)
    app.router.add_post("/profile/ask", handle_secret)
    app.router.add_post("/setup/card", handle_setup_card)
    app.router.add_post("/setup/approvals/deny", handle_setup_deny)
    app.router.add_post("/setup/stop", handle_setup_stop)
    app.router.add_post("/setup/restart", handle_setup_restart)
    app.router.add_post("/setup/perms", handle_setup_perms)
    app.router.add_post("/setup/pc-voice", handle_setup_pc_voice)
    app.router.add_post("/setup/key", handle_setup_key)
    app.router.add_post("/setup/calls", handle_setup_calls)
    app.router.add_post("/setup/calls/status", handle_setup_calls_status)
    app.router.add_post("/setup/uninstall", handle_setup_uninstall)
    return app


async def start_site(app: web.Application, host: str, port: int, ssl_context=None, access_log=None) -> None:
    runner = web.AppRunner(app, access_log=access_log, access_log_format='%a "%r" %s')  # no headers: no secrets
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port, ssl_context=ssl_context).start()
    except OSError:
        await runner.cleanup()
        raise


def helper_service_installed() -> bool:
    """Is the real (isolated) safety helper installed on this machine?"""
    if sys.platform == "win32":
        return subprocess.run(["sc.exe", "query", helper_api.SERVICE_NAME], capture_output=True).returncode == 0
    if sys.platform == "darwin":
        return Path(f"/Library/LaunchDaemons/{helper_api.LAUNCHD_LABEL}.plist").exists()
    return False


class AsRole:
    """The in-process core with another role (the one-time migration runs as admin, as the installer would)."""

    def __init__(self, inprocess, role: str):
        self.core, self.role = inprocess.core, role

    def call(self, method: str, args: dict | None = None):
        return json.loads(json.dumps(self.core.dispatch(method, json.loads(json.dumps(args or {})), self.role)))


async def main() -> None:
    # relay.log = relay lines only; libwebrtc/livekit chatter goes to the console at ERROR+.
    load_dotenv(env_path(CFG))  # P6: no .env.livekit: the LiveKit secret is the helper's
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(CFG.home / "relay.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    log.setLevel(logging.INFO)
    from relay.helper import client as helper_client
    mode = helper_api.read_mode(CFG.home)["mode"]
    if mode == "inprocess" and helper_service_installed():  # I5 risk note: a deleted helper.json must not
        log.error("helper.json is missing but the safety helper is installed: re-run the installer")  # downgrade us
        raise SystemExit(f"{helper_api.MODE_FILE} is missing although the safety helper is installed: re-run the "
                         "installer")
    # service/daemon: the pipe/socket (squat check, retries 60 s). inprocess: the Core here + its web/lk threads.
    helper = await asyncio.to_thread(helper_client.connect, CFG.home, CFG)
    if mode == "inprocess":  # first start after P6 here: import the old ~/.handby state, so nobody re-pairs
        from relay.helper import migrate
        got = await asyncio.to_thread(migrate.migrate_inprocess, CFG.home, AsRole(helper, helper_api.ADMIN), helper)
        if got:
            log.info("moved the old pairing / Stop / tiers / card into the in-process safety helper: %s",
                     {k: v for k, v in got.items() if k != "user"})
    async with aiohttp.ClientSession() as http:
        w = Wiring(http, CFG, helper, mode)
        if not os.environ.get("DEEPGRAM_API_KEY"):  # warm it now: the first sentence shouldn't wait for the download
            warm = asyncio.create_task(asyncio.to_thread(w.local._load))  # noqa: F841 (kept alive)
        await start_site(speak_app(CFG, helper, w.relay, w, mode), SPEAK_HOST, SPEAK_PORT)
        log.info("relay up: speak %s:%d, safety helper %s, agent %s", SPEAK_HOST, SPEAK_PORT, mode, w.adapter.name)
        w.start_recovery()  # O-0196: Stop is already restored and the ports are ours (one relay)
        await asyncio.gather(w.run_room(), w.mic_ticker())


if __name__ == "__main__":
    asyncio.run(main())
