import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from relay.core import Relay


class Fakes:
    def __init__(self, send_ok=True, play_delay=0.0):
        self.sends, self.plays, self.spans = [], [], []
        self.send_ok, self.play_delay = send_ok, play_delay

    async def send(self, text):
        self.sends.append(text)
        return self.send_ok

    async def play(self, text):
        loop = asyncio.get_running_loop()
        start = loop.time()
        await asyncio.sleep(self.play_delay)
        self.plays.append(text)
        self.spans.append((start, loop.time()))


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 5))


def test_final_segments_join_into_one_utterance():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_transcript("what time", True)
        await r.on_transcript("is it", True)
        await r.on_mute()
        assert f.sends == ["[voice] what time is it"]
    run(go())


def test_empty_turn_sends_nothing():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_mute()
        await r.on_unmute()
        await r.on_transcript("   ", True)
        await r.on_mute()
        assert f.sends == []
    run(go())


def test_mute_flushes_partial_and_drops_after():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_transcript("stop the", True)
        await r.on_mute()
        await r.on_transcript("customer words", True)
        assert f.sends == ["[voice] stop the"]
        assert r.muted
    run(go())


def test_mute_includes_pending_interim():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_transcript("stop the", True)
        await r.on_transcript("worker", False)
        await r.on_mute()
        assert f.sends == ["[voice] stop the worker"]
    run(go())


def test_unmute_accepts_speech_again():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_mute()
        await r.on_transcript("dropped", True)
        await r.on_unmute()
        await r.on_transcript("hello", True)
        await r.on_mute()
        assert f.sends == ["[voice] hello"]
    run(go())


def test_boss_send_failure_is_spoken():
    async def go():
        f = Fakes(send_ok=False)
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.on_transcript("hi", True)
        await r.on_mute()
        await r.queue.join()
        assert f.plays == ["I couldn't reach your agent."]  # al-fable-1 F8: no "Boss" in the generic product
    run(go())


def test_reply_plays_while_muted():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.on_mute()
        await r.speak("It's 3 pm.", reply=True)
        await r.queue.join()
        assert f.plays == ["It's 3 pm."]
    run(go())


def test_speak_while_disconnected_plays_on_join():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.on_phone_left()
        assert await r.speak("A", reply=True) == 1
        assert await r.speak("B", reply=False) == 2
        await asyncio.sleep(0.05)
        assert f.plays == []
        await r.on_phone_joined()
        await r.queue.join()
        assert f.plays == ["A", "B"]
    run(go())


def test_speak_is_serialized():
    async def go():
        f = Fakes(play_delay=0.05)
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.speak("one", reply=True)
        await r.speak("two", reply=True)
        await r.queue.join()
        assert f.plays == ["one", "two"]
        assert f.spans[1][0] >= f.spans[0][1]
    run(go())


def test_play_error_does_not_kill_queue():
    async def go():
        f = Fakes()
        calls = []

        async def play(text):
            calls.append(text)
            if text == "bad":
                raise RuntimeError("tts down")

        r = Relay(f.send, play)
        await r.on_phone_joined()
        await r.speak("bad", reply=True)
        await r.speak("good", reply=True)
        await r.queue.join()
        assert calls == ["bad", "good"]
    run(go())


# --- upload: image tags ---
from relay import core  # noqa: E402


def test_image_with_caption_sends_now():
    f = Fakes()
    r = Relay(f.send, f.play)
    run(r.on_image(r"C:\x\a.jpg", "look"))
    assert f.sends == [r"[voice] [image: C:\x\a.jpg] look"]


def test_image_without_caption_joins_next_utterance(monkeypatch):
    monkeypatch.setattr(core, "IMAGE_WAIT_S", 0.05)
    f = Fakes()

    async def go():
        r = Relay(f.send, f.play)
        await r.on_image("p", "")
        await r.on_transcript("what is this", True)
        await r.on_mute()
        await asyncio.sleep(0.1)

    run(go())
    assert f.sends == ["[voice] [image: p] what is this"]


def test_image_alone_after_timeout(monkeypatch):
    monkeypatch.setattr(core, "IMAGE_WAIT_S", 0.05)
    f = Fakes()

    async def go():
        r = Relay(f.send, f.play)
        await r.on_image("p", "  ")
        await asyncio.sleep(0.1)

    run(go())
    assert f.sends == ["[voice] [image: p]"]


def test_two_images_one_utterance(monkeypatch):
    monkeypatch.setattr(core, "IMAGE_WAIT_S", 0.05)
    f = Fakes()

    async def go():
        r = Relay(f.send, f.play)
        await r.on_image("a", "")
        await r.on_image("b", "")
        await r.on_mute()  # no words: tags stay pending
        await r.on_unmute()
        await r.on_transcript("both", True)
        await r.on_mute()
        await asyncio.sleep(0.1)

    run(go())
    assert f.sends == ["[voice] [image: a] [image: b] both"]


def test_file_tag_and_typed_text():
    f = Fakes()
    r = Relay(f.send, f.play)
    run(r.on_image(r"C:\x\r.pdf", "summarise", "file"))
    run(r.on_text("  https://example.com  "))
    run(r.on_text("   "))
    assert f.sends == [r"[voice] [file: C:\x\r.pdf] summarise", "[voice] [text] https://example.com"]


def test_image_send_failure_speaks_offline():
    f = Fakes(send_ok=False)

    async def go():
        r = Relay(f.send, f.play)
        await r.on_image("p", "cap")
        return list(r.queue._queue)

    assert [q[:2] for q in run(go())] == [(core.OFFLINE_MSG, True)]


# --- turn-taking: push-to-talk, barge-in, hold (bv-researcher-3 items 1-4) ---

def test_late_final_during_mute_send_is_not_sent_twice():
    async def go():
        sends = []
        r = None

        async def slow_send(text):  # Deepgram's final lands while hc send is in flight
            sends.append(text)
            await r.on_transcript("I sent it over. Is everything good?", True)
            await asyncio.sleep(0.05)
            return True

        r = Relay(slow_send, Fakes().play)
        await r.on_transcript("I sent it over. Is every", False)
        await r.on_mute()
        await r.on_unmute()
        await r.on_mute()  # a leaked late final would go out here as a duplicate half
        await asyncio.sleep(0.1)
        assert sends == ["[voice] I sent it over. Is every"]
    run(go())


def test_pause_while_unmuted_does_not_send(monkeypatch):
    monkeypatch.setattr(core, "SILENCE_S", 0.2)

    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_transcript("K. So now", True)
        await asyncio.sleep(0.1)  # a thinking pause shorter than SILENCE_S
        await r.on_transcript("talking about dispatch", True)
        await asyncio.sleep(0.1)
        assert f.sends == []
        await r.on_mute()
        assert f.sends == ["[voice] K. So now talking about dispatch"]
    run(go())


def test_silence_safety_timeout_sends_when_he_forgets_to_mute(monkeypatch):
    monkeypatch.setattr(core, "SILENCE_S", 0.05)

    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_transcript("what time is it", True)
        await r.on_transcript("", False)  # empty results during silence don't reset the clock
        await asyncio.sleep(0.1)
        assert f.sends == ["[voice] what time is it"]
        await r.on_mute()
        assert f.sends == ["[voice] what time is it"]
    run(go())


def test_unmute_stops_current_reply_and_drops_queued_replies():
    async def go():
        f = Fakes(play_delay=10)
        stops = []
        r = Relay(f.send, f.play, stop=lambda: stops.append(1))
        await r.on_phone_joined()
        await r.on_mute()
        await r.speak("long answer", reply=True)
        await r.speak("second answer", reply=True)
        await r.speak("worker done", reply=False)
        await asyncio.sleep(0.05)  # "long answer" is playing
        await r.on_unmute()
        f.play_delay = 0
        await r.queue.join()
        assert f.plays == ["worker done"]
        assert stops == [1]
    run(go())


def test_reply_after_unmute_still_plays():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.on_mute()
        await r.on_unmute()
        await r.speak("new answer", reply=True)
        await r.queue.join()
        assert f.plays == ["new answer"]
    run(go())


def test_reply_waits_while_he_is_speaking(monkeypatch):
    monkeypatch.setattr(core, "SILENCE_S", 10)

    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.on_transcript("and another thing", False)
        await r.speak("Go on, I'm listening.", reply=True)
        await asyncio.sleep(0.05)
        assert f.plays == []
        await r.on_mute()
        await r.queue.join()
        assert f.sends == ["[voice] and another thing"]
        assert f.plays == ["Go on, I'm listening."]
    run(go())


# --- talk-over OFF: phone holds replies while other audio plays ---

def test_hold_delays_speech_until_released():
    f = Fakes()

    async def go():
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        r.set_hold(True)
        await r.speak("later", reply=True)
        await asyncio.sleep(0.05)
        held = list(f.plays)
        r.set_hold(False)
        await asyncio.sleep(0.05)
        return held

    assert run(go()) == [] and f.plays == ["later"]


def test_phone_left_clears_hold():
    f = Fakes()

    async def go():
        r = Relay(f.send, f.play)
        r.set_hold(True)
        await r.on_phone_left()
        await r.on_phone_joined()
        await r.speak("now", reply=True)
        await asyncio.sleep(0.05)

    run(go())
    assert f.plays == ["now"]


def test_reply_text_not_logged_unless_log_transcripts(caplog):
    import logging

    async def go(log_transcripts):
        f = Fakes(play_delay=0.5)
        r = Relay(f.send, f.play, log_transcripts=log_transcripts)
        await r.on_phone_joined()
        await r.speak("first private reply", reply=True)
        await r.speak("second private reply", reply=True)
        await asyncio.sleep(0.05)
        await r.on_unmute()  # barge-in: stops the first, drops the second -> both log lines
        await asyncio.sleep(0.1)

    with caplog.at_level(logging.INFO, logger="relay.core"):
        run(go(False))
    assert "reply stopped" in caplog.text and "reply dropped" in caplog.text
    assert "private" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="relay.core"):
        run(go(True))
    assert "first private reply" in caplog.text


def test_pause_holds_speech_in_order_and_replays_the_cut_reply():
    """O-0078: phone pause stops the reply now; queued + new speech waits; resume plays all, in order."""
    async def go():
        f = Fakes(play_delay=0.2)
        stops = []
        r = Relay(f.send, f.play, stop=lambda: stops.append(1))
        await r.on_phone_joined()
        await r.speak("one", True)
        await r.speak("two", True)
        await asyncio.sleep(0.05)  # "one" is playing
        r.pause()
        assert r.paused and stops == [1]
        await r.speak("three", True)  # new speech while paused
        await asyncio.sleep(0.4)
        assert f.plays == []  # nothing finished: "one" was cut, the rest held
        r.resume()
        await r.queue.join()
        assert f.plays == ["one", "two", "three"] and not r.paused
    run(go())


def test_pause_resume_twice_is_harmless():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        r.resume()
        r.pause()
        r.pause()
        assert r.paused
        await r.on_phone_joined()
        await r.speak("held", True)
        await asyncio.sleep(0.05)
        assert f.plays == []
        r.resume()
        r.resume()
        await r.queue.join()
        assert f.plays == ["held"]
    run(go())


# --- O-0108: status events for the app ---

class StatusLog(Fakes):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.status = []

    async def on_status(self, state, label=""):
        self.status.append(state)


def test_status_heard_then_thinking():
    async def go():
        f = StatusLog()
        r = Relay(f.send, f.play, status=f.on_status)
        await r.on_unmute()
        await r.on_transcript("what time is it", True)
        await r.on_mute()
        assert f.status == ["heard", "thinking"] and f.sends == ["[voice] what time is it"]
    run(go())


def test_status_didnt_catch_on_empty_or_filler_turn():
    async def go():
        f = StatusLog()
        r = Relay(f.send, f.play, status=f.on_status)
        await r.on_unmute()
        await r.on_mute()  # nothing said
        await r.on_unmute()
        await r.on_transcript("Um... uh.", True)
        await r.on_mute()
        await r.on_mute()  # a repeat mute ends no turn: no second didnt_catch
        assert f.status == ["didnt_catch", "didnt_catch"] and f.sends == []
    run(go())


def test_status_no_thinking_when_send_fails():
    async def go():
        f = StatusLog(send_ok=False)
        r = Relay(f.send, f.play, status=f.on_status)
        await r.on_transcript("hello there", True)
        await r.on_mute()
        assert f.status == ["heard"]
    run(go())


def test_spoken_counts_speech():
    async def go():
        f = Fakes()
        r = Relay(f.send, f.play)
        await r.on_phone_joined()
        await r.speak("Hi.", True)
        assert r.spoken == 1
    run(go())


def test_no_didnt_catch_after_the_silence_send_already_went_out(monkeypatch):
    """al-fable-2 #14: words sent by the 4 s silence timer, then the mute: the app was told "didn't catch that"
    while the agent was already working on them."""
    monkeypatch.setattr(core, "SILENCE_S", 0.05)

    async def go():
        f = StatusLog()
        r = Relay(f.send, f.play, status=f.on_status)
        await r.on_unmute()
        await r.on_transcript("what time is it", True)
        await asyncio.sleep(0.1)
        await r.on_mute()
        assert f.sends == ["[voice] what time is it"] and f.status == ["heard", "thinking"]
    run(go())
