"""O-0192 e2e: the real PC page (/voice) in headless Chromium against the real aiohttp app, and a fake phone: a LiveKit
data packet handed to _on_control. Checks that the page follows a phone switch and that the PC mic stays shut
(no getUserMedia, no frames) until a click. Starts nothing that outlives the test: no Whisper, Kokoro or LiveKit;
the one server is the test's own aiohttp TestServer on 127.0.0.1. Skips if Playwright or its Chromium are missing
(not in requirements: `pip install playwright && python -m playwright install chromium`)."""
import asyncio

import pytest

from relay import handoff, main
from test_pc_voice import FakeWS  # noqa: F401  (same fakes as the unit tests)
from test_pc_voice_switch import audits, ctl, settle, wiring

pw = pytest.importorskip("playwright.async_api")

# The page asks for the mic only through getUserMedia: count the calls, hand back a silent fake stream.
INIT = """
window.__gum = 0;
navigator.mediaDevices.getUserMedia = async () => {
  window.__gum++;
  const c = new AudioContext(); const d = c.createMediaStreamDestination(); return d.stream;
};
"""


def run_page(tmp_path, monkeypatch, body, suggest=False):
    monkeypatch.setattr(main, "LOCAL_TOKEN_REQUIRED", True)
    w, _ = wiring(tmp_path, suggest=suggest)
    frames = []
    real_audio = w.pc_audio

    def pc_audio(pcm):
        ok = real_audio(pcm)
        frames.append(ok)
        return ok
    w.pc_audio = pc_audio
    w.frames = frames

    async def go():
        from aiohttp.test_utils import TestServer
        app = main.speak_app(w.cfg, w.helper, w.relay, w)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        app["cfg"] = type(w.cfg)(home=tmp_path, speak_port=server.port, pc_voice=True, pc_voice_suggest=suggest)
        try:
            async with pw.async_playwright() as p:
                try:
                    browser = await p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
                except Exception as e:  # no Chromium downloaded
                    pytest.skip(f"chromium not installed: {e}")
                try:
                    page = await browser.new_page()
                    await page.add_init_script(INIT)
                    await page.goto(f"http://127.0.0.1:{server.port}/voice#t={main.local_token(tmp_path)}")
                    await page.wait_for_function("document.querySelector('#where').textContent.includes('Live')")
                    await body(page, w)
                finally:
                    await browser.close()
        finally:
            await server.close()
    asyncio.run(go())
    return w


async def text(page, sel):
    return (await page.text_content(sel) or "").strip()


async def wait_text(page, sel, want, timeout=5000):
    await page.wait_for_function(
        "([s, t]) => (document.querySelector(s).textContent || '').includes(t)", arg=[sel, want], timeout=timeout)


def test_phone_switch_shows_on_page_and_mic_stays_off(tmp_path, monkeypatch):
    async def body(page, w):
        assert await text(page, "#where") == "Live on your iPhone"
        await ctl(w, {"action": "handoff", "to": "pc"})  # the fake phone's tap
        await settle()
        await wait_text(page, "#where", "Live on this computer")
        assert w.active == handoff.PC and w.pc_muted
        assert await page.get_attribute("#mic", "aria-pressed") == "false"
        assert await page.evaluate("window.__gum") == 0  # the page never asked for the mic
        await asyncio.sleep(0.5)
        assert not any(w.frames)  # nothing reached STT
        # back to the phone from the phone
        await ctl(w, {"action": "handoff", "to": "phone"})
        await settle()
        await wait_text(page, "#where", "Live on your iPhone")
        assert await page.evaluate("window.__gum") == 0
        # only a click at the PC opens the mic
        await page.click("#mic")
        await wait_text(page, "#where", "Live on this computer")
        await page.wait_for_function("document.querySelector('#mic').getAttribute('aria-pressed') === 'true'")
        assert await page.evaluate("window.__gum") == 1 and w.pc_muted is False
    w = run_page(tmp_path, monkeypatch, body)
    # closing the browser may add "pc window closed" (the window going away hands back to the phone)
    assert [a["by"] for a in audits(w)][:3] == ["phone button", "phone button", "pc mic"]
