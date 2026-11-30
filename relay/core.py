"""Pure relay logic: push-to-talk utterances, mute gating, one serialized speech queue.

Push-to-talk: while unmuted, pauses send nothing; mute sends everything as one message.
SILENCE_S of no new words sends anyway (he forgot to mute). Unmute stops the boss mid-reply.

No I/O libraries here. relay/main.py wires Deepgram/LiveKit/Kokoro into this.
"""
import asyncio
import logging
import re
from typing import Awaitable, Callable

log = logging.getLogger("relay.core")

OFFLINE_MSG = "I couldn't reach your agent."
IMAGE_WAIT_S = 60  # an uncaptioned upload waits this long for an utterance, then goes alone
SILENCE_S = 4  # unmuted + this long with no new words = send (forgot-to-mute safety net)
# ponytail: a fixed filler list; a turn of only these (or no letters at all) is "didn't catch that"
FILLERS = {"um", "uh", "umm", "uhm", "hmm", "hm", "mm", "mhm", "er", "erm", "ah", "oh"}


def unusable(text: str) -> bool:
    words = re.findall(r"[a-z']+", text.lower())
    return not words or all(w in FILLERS for w in words)


async def _no_status(state: str, label: str = "") -> None:
    pass


class Relay:
    def __init__(self, send_to_boss: Callable[[str], Awaitable[bool]],
                 play: Callable[[str], Awaitable[None]],
                 stop: Callable[[], None] = lambda: None, log_transcripts: bool = False,
                 status: Callable[..., Awaitable[None]] = _no_status):
        self._send_to_boss = send_to_boss
        self._status = status  # the app's `status` events (heard / thinking / didnt_catch)
        self.spoken = 0  # speak() calls so far: lets the agent side tell a turn that ended without a reply
        self._log_text = log_transcripts  # False: reply text is logged as its length only (privacy)
        self._play = play
        self._stop = stop  # drops audio already handed to the speaker (AudioSource.clear_queue)
        self._finals: list[str] = []
        self._interim = ""
        self.muted = False
        self._connected = asyncio.Event()
        self._free = asyncio.Event()  # cleared while the phone asks to hold replies (other audio playing)
        self._free.set()
        self._resumed = asyncio.Event()  # cleared while the phone paused speech (O-0078); queued speech waits
        self._resumed.set()
        self._pause_cut = False  # the current play was cut by pause: play it again on resume
        self.queue: asyncio.Queue[tuple[str, bool, int]] = asyncio.Queue()
        self._drain_task: asyncio.Task | None = None
        self._playing: asyncio.Task | None = None
        self._epoch = 0  # bumped on unmute; replies queued before it are dropped
        self._quiet = asyncio.Event()  # set = no unsent words, so a reply may start
        self._quiet.set()
        self._silence_timer: asyncio.Task | None = None
        self._sent_open = False  # words of this turn already went out (the silence timer), until mute/unmute
        self._images: list[str] = []
        self._image_timer: asyncio.Task | None = None
        self._offline = False  # the last send failed: "offline" was already said

    @property
    def phone_connected(self) -> bool:
        return self._connected.is_set()

    # --- speech in ---

    async def on_transcript(self, text: str, final: bool) -> None:
        if self.muted:
            return
        if final:
            if text.strip():
                self._finals.append(text.strip())
            self._interim = ""
        else:
            self._interim = text.strip()
        if text.strip():  # Deepgram's speech_final is ignored: only silence or mute ends a turn
            self._quiet.clear()
            if self._silence_timer:
                self._silence_timer.cancel()
            self._silence_timer = asyncio.create_task(self._silence_timeout())

    async def _silence_timeout(self) -> None:
        await asyncio.sleep(SILENCE_S)
        self._silence_timer = None  # _flush must not cancel the task it runs in
        await self._flush()

    async def on_mute(self) -> None:
        # Words said before the mute go out; anything after is discarded. Gate first: a final
        # arriving while the flush awaits hc send must not slip in and go out a second time.
        was_open, self.muted = not self.muted, True
        await self._flush(ended_turn=was_open)
        self._sent_open = False

    async def on_unmute(self) -> None:
        # Barge-in: he wants to talk, so the boss stops now and stale replies are dropped.
        self.muted = False
        self._sent_open = False
        self._epoch += 1
        if self._playing and not self._playing.done():
            self._playing.cancel()
            self._stop()

    async def _flush(self, ended_turn: bool = True) -> None:
        if self._silence_timer:
            self._silence_timer.cancel()
            self._silence_timer = None
        # ponytail: a trailing interim counts too, so a mute mid-word isn't lost.
        parts = self._finals + ([self._interim] if self._interim else [])
        self._finals, self._interim = [], ""
        self._quiet.set()
        text = " ".join(parts)
        if unusable(text):  # nothing, or only "um": tell the app instead of sending noise to the agent
            if ended_turn and not self._images and not self._sent_open:  # al-fable-2 #14: not after a silence send
                await self._status("didnt_catch")
            return
        self._sent_open = True
        await self._status("heard")
        if await self._send(text):
            await self._status("thinking")

    async def _send(self, text: str) -> bool:
        tags, self._images = self._images, []
        if self._image_timer:
            self._image_timer.cancel()
            self._image_timer = None
        if not await self._send_to_boss(" ".join(["[voice]", *tags, text]).rstrip()):
            log.warning("send_to_boss failed")
            if not self._offline:  # O-0170: once per outage, not on every utterance
                await self.speak(OFFLINE_MSG, reply=True)
            self._offline = True
            return False
        self._offline = False
        return True

    # --- uploads (phone photos) ---

    async def on_text(self, text: str) -> None:
        """Typed/pasted text from the app: goes out now, with any pending upload tags."""
        if text.strip():
            await self._send(f"[text] {text.strip()}")

    async def on_image(self, path: str, caption: str, kind: str = "image") -> None:
        self._images.append(f"[{kind}: {path}]")
        if caption.strip():
            await self._send(caption.strip())
            return
        if self._image_timer:
            self._image_timer.cancel()
        self._image_timer = asyncio.create_task(self._image_timeout())

    async def _image_timeout(self) -> None:
        await asyncio.sleep(IMAGE_WAIT_S)
        self._image_timer = None  # _send must not cancel the task it runs in
        await self._send("")

    # --- speech out ---

    async def on_phone_joined(self) -> None:
        self._connected.set()

    async def on_phone_left(self) -> None:
        self._connected.clear()
        self.set_hold(False)  # a rejoining phone re-sends its hold attribute

    def set_hold(self, hold: bool) -> None:
        """Talk-over OFF + other audio playing on the phone: start no new reply until released."""
        if hold == (not self._free.is_set()):
            return
        log.info("replies %s", "held (other audio playing)" if hold else "released")
        if hold:
            self._free.clear()
        else:
            self._free.set()

    @property
    def paused(self) -> bool:
        return not self._resumed.is_set()

    def pause(self) -> None:
        """Phone "pause": stop the reply now and hold it plus everything queued after it. Nothing is lost."""
        if self.paused:
            return
        log.info("speech paused by the phone")
        self._resumed.clear()
        if self._playing and not self._playing.done():
            self._pause_cut = True
            self._playing.cancel()
            self._stop()

    def resume(self) -> None:
        if self.paused:
            log.info("speech resumed by the phone")
            self._resumed.set()

    def _shown(self, text: str) -> str:
        return repr(text) if self._log_text else f"{len(text)} chars"

    async def speak(self, text: str, reply: bool) -> int:
        # ponytail: M1 plays reply=False like a reply; Task 11 adds news handling.
        self.spoken += 1
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.create_task(self._drain())
        self.queue.put_nowait((text, reply, self._epoch))
        return self.queue.qsize()

    async def _drain(self) -> None:
        while True:
            text, reply, epoch = await self.queue.get()
            try:
                await self._connected.wait()
                await self._quiet.wait()  # don't talk over him
                await self._free.wait()  # talk-over OFF: wait while another app plays audio
                while True:
                    await self._resumed.wait()  # paused from the phone: hold, in order
                    if reply and epoch != self._epoch:
                        log.info("reply dropped (he unmuted): %s", self._shown(text))
                        break
                    self._playing = asyncio.create_task(self._play(text))
                    await asyncio.wait([self._playing])  # a barge-in cancel ends the play, not us
                    if self._playing.cancelled() and self._pause_cut:
                        self._pause_cut = False  # ponytail: replays the whole reply, not from the cut word
                        continue
                    if self._playing.cancelled():
                        log.info("reply stopped (he unmuted): %s", self._shown(text))
                    elif e := self._playing.exception():
                        log.error("play failed: %s", self._shown(text), exc_info=e)
                    break
            finally:
                self.queue.task_done()
