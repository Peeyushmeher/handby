"""O-0145 teach it once: watch the screen + narration, skip password/card frames, a skill folder, hand it to the agent
to write steps and ask why-questions; list / show / forget. No real screen: a fake one."""
import asyncio
import json

import pytest

from relay import learn


class FakeScreen:
    def __init__(self):
        self.pixels, self.title, self.secure, self.shots = b"A", "Excel - payroll.xlsx", False, 0

    def capture(self, path):
        self.shots += 1
        with open(path, "wb") as f:
            f.write(self.pixels)

    def front(self):
        return self.title, self.secure


def learner(tmp_path):
    told, status = [], []

    async def deliver(text):
        told.append(text)

    async def show_status(text):
        status.append(text)
    s = FakeScreen()
    return learn.Learner(tmp_path, s, deliver, show_status), s, told, status


def test_watch_keeps_changed_frames_and_narration(tmp_path):
    async def run():
        L, s, told, status = learner(tmp_path)
        out = await L.start("Payment sheet")
        assert out["skill"] == "payment-sheet" and L.active and status[-1] == "Recording: Payment sheet"
        await L.tick()
        await L.tick()  # same screen: not kept
        s.pixels = b"B"
        await L.tick()
        assert await L.heard("now I copy the days from last week's sheet")
        assert not told  # narration goes to the recording, not to the agent mid-task
        done = await L.stop()
        demo = tmp_path / "skills" / "payment-sheet" / "demo-1"
        tl = [json.loads(x) for x in (demo / "timeline.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [e["kind"] for e in tl] == ["frame", "frame", "said"]
        assert tl[0]["app"] == "Excel - payroll.xlsx" and tl[2]["text"].startswith("now I copy")
        assert len(list((demo / "frames").glob("*.jpg"))) == 2
        skill = (tmp_path / "skills" / "payment-sheet" / "SKILL.md").read_text(encoding="utf-8")
        for section in ("## Steps", "## Where the data comes from", "## Who the names are", "## Formulas",
                        "## What changes each time", "## Checks before finishing"):
            assert section in skill
        assert done["frames"] == 2 and status[-1] == "" and not L.active
        msg = told[-1]
        assert msg.startswith("[learn]") and "payment-sheet" in msg and "one at a time" in msg
        assert "where" in msg.lower() and "formula" in msg.lower()
    asyncio.run(run())


@pytest.mark.parametrize("title,secure", [("Sign in - Google Chrome", False), ("Checkout - Amazon.ca", False),
                                          ("1Password", False), ("Excel - payroll.xlsx", True)])
def test_password_and_card_frames_are_skipped(tmp_path, title, secure):
    async def run():
        L, s, _, _ = learner(tmp_path)
        await L.start("x")
        s.title, s.secure = title, secure
        await L.tick()
        await L.stop()
        demo = tmp_path / "skills" / "x" / "demo-1"
        tl = [json.loads(x) for x in (demo / "timeline.jsonl").read_text(encoding="utf-8").splitlines()]
        assert tl[0]["kind"] == "skipped" and s.shots == 0 and not list((demo / "frames").glob("*"))
    asyncio.run(run())


def test_pause_resume_and_done_by_voice(tmp_path):
    async def run():
        L, s, told, _ = learner(tmp_path)
        await L.start("x")
        assert await L.heard("pause")
        await L.tick()
        assert s.shots == 0
        assert await L.heard("Resume.")
        await L.tick()
        assert s.shots == 1
        assert await L.heard("I'm done")
        assert not L.active and told and told[-1].startswith("[learn]")
        assert not await L.heard("hello")  # not recording: speech goes to the agent as usual
    asyncio.run(run())


def test_second_demo_limits_list_show_forget(tmp_path):
    async def run():
        L, s, told, _ = learner(tmp_path)
        L.max_frames = 2
        await L.start("Payment sheet")
        for px in (b"1", b"2", b"3"):
            s.pixels = px
            await L.tick()
        assert not L.active  # hit the frame limit: stopped and handed over
        await L.start("payment sheet")  # "show it again": demo 2 of the same skill
        await L.tick()
        await L.stop()
        assert (tmp_path / "skills" / "payment-sheet" / "demo-2").is_dir()
        assert "demo-2" in told[-1] and "again" in told[-1]
        assert [k["skill"] for k in L.list()] == ["payment-sheet"] and L.list()[0]["demos"] == 2
        assert "## Steps" in L.show("payment-sheet")
        with pytest.raises(ValueError):
            L.show("../etc")
        L.forget("payment-sheet")
        assert L.list() == [] and not (tmp_path / "skills" / "payment-sheet").exists()
        with pytest.raises(ValueError):
            await L.stop()  # nothing recording
    asyncio.run(run())


def test_screen_commands_are_native():
    mac = learn.MacScreen(runner=lambda argv: "Excel\tpayroll.xlsx\tfalse\n")
    assert mac.front() == ("Excel - payroll.xlsx", False)
    assert learn.MacScreen(runner=lambda a: "Safari\tSign in\ttrue").front() == ("Safari - Sign in", True)
    calls = []
    learn.MacScreen(runner=lambda a: calls.append(a) or "").capture("/tmp/x.png")
    assert calls == [["screencapture", "-x", "-t", "jpg", "/tmp/x.png"], ["sips", "-Z", "1600", "/tmp/x.png"]]


def test_relay_routes_status_and_speech_go_to_the_recording(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from relay import main
    from relay.config import Config, NetworkConfig
    from test_approvals import wiring

    async def run():
        w = wiring(tmp_path)
        s, states = FakeScreen(), []

        async def send_status(state, label=""):
            states.append((state, label))
        w.send_status = send_status
        w.learner = learn.Learner(tmp_path, s, w.adapter.deliver, w._recording_status)
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            assert (await c.post("/learn", json={"action": "start", "name": "x"},
                                 headers={"Origin": "https://evil.example"})).status == 403
            r = await c.post("/learn", json={"action": "start", "name": "Payment sheet"})
            assert r.status == 200 and states[-1] == ("working", "Recording: Payment sheet")
            st = await (await c.get("/setup/status")).json()
            assert st["learn"]["recording"] == "Payment sheet"
            assert await w._deliver("[voice] this column is the days worked")  # to the recording
            assert w.adapter.got == []
            await w.learner.tick()
            assert await w._deliver("[voice] I'm done")
            assert states[-1] == ("idle", "") and w.adapter.got[-1].startswith("[learn]")
            assert (await c.post("/learn", json={"action": "forget", "skill": "payment-sheet"})).status == 200
            assert not (tmp_path / "skills" / "payment-sheet").exists()
            assert (await c.post("/learn", json={"action": "stop"})).status == 400
        finally:
            await c.close()
    asyncio.run(run())


def test_kill_switch_ends_the_recording_without_waking_the_agent(tmp_path):
    from test_approvals import wiring

    async def run():
        w = wiring(tmp_path)
        states = []

        async def send_status(state, label=""):
            states.append((state, label))
        w.send_status = send_status
        w.learner = learn.Learner(tmp_path, FakeScreen(), w.adapter.deliver, w._recording_status)
        await w.learner.start("x")
        await w.stop()
        assert not w.learner.active and states[-1] == ("idle", "") and w.adapter.got == []
        assert (tmp_path / "skills" / "x" / "SKILL.md").exists()
    asyncio.run(run())


@pytest.mark.parametrize("title", ["Amazon.ca: Place Your Order", "RBC Royal Bank - Accounts Summary",
                                   "Your Account - PayPal", "Billing details | Uber Eats", "Wallet - Google Pay",
                                   "Enter your PIN", "Inbox (3) - me@example.com - Gmail"])
def test_s10_the_reviewers_sensitive_titles_are_skipped(tmp_path, title):
    """O-0138 S10: these were recorded by the old title list."""
    async def run():
        L, s, _, _ = learner(tmp_path)
        await L.start("x")
        s.title = title
        await L.tick()
        assert s.shots == 0 and L.active["frames"] == 0
        await L.stop()
    asyncio.run(run())


def test_s10_a_screen_that_turns_sensitive_during_the_capture_is_discarded(tmp_path):
    """TOCTOU: front() said fine, the window changed while capturing: the frame must not be kept."""
    async def run():
        L, s, _, _ = learner(tmp_path)
        orig = s.capture

        def capture(path):
            orig(path)
            s.title = "Sign in - Google Chrome"  # changed under us
        s.capture = capture
        await L.start("x")
        await L.tick()
        assert L.active["frames"] == 0 and not list((tmp_path / "skills" / "x" / "demo-1" / "frames").glob("*"))
        await L.stop()
    asyncio.run(run())


def test_s10_windows_captures_only_the_front_windows_monitor():
    assert "GetWindowRect" in learn.WinScreen.SCRIPT and "VirtualScreen" not in learn.WinScreen.SCRIPT  # final B7: the window


@pytest.mark.parametrize("title", ["TD EasyWeb", "Safari - Scotiabank", "Chase.com - Accounts", "Messages - Mom",
                                   "WhatsApp", "Signal", "Wealthsimple - Home", "MyChart - Test results",
                                   "Settings - Apple ID", "Terminal - .env"])
def test_b7_the_final_reviews_titles_are_skipped(tmp_path, title):
    async def run():
        L, s, _, _ = learner(tmp_path)
        await L.start("x")
        s.title = title
        await L.tick()
        assert s.shots == 0
        await L.stop()
    asyncio.run(run())


def test_b7_only_the_named_app_is_recorded(tmp_path):
    async def run():
        L, s, _, _ = learner(tmp_path)
        await L.start("payment sheet", only="Excel")
        s.title = "Google Chrome - news"
        await L.tick()
        assert s.shots == 0
        s.title = "payroll.xlsx - Excel"
        await L.tick()
        assert s.shots == 1
        await L.stop()
    asyncio.run(run())


def test_b7_windows_captures_only_the_front_window():
    assert "GetWindowRect" in learn.WinScreen.SCRIPT
