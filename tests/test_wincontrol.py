"""O-0222 Windows computer control: the same gates as the Mac plus the Windows refusals. Fakes only (any OS)."""
import asyncio
import contextlib
import struct
import zlib

import pytest

from relay import desktop as dk
from relay import wincontrol as wc
from test_approvals import make


def typed_text(ev):
    """The text a batch of UNICODE / Enter / Tab events types; None for a key combo."""
    if not all(f & 4 or vk in (0x0D, 0x09) for vk, f in ev):
        return None
    return "".join({0x0D: "\n", 0x09: "\t"}.get(vk) if not f & 4 else chr(vk) for vk, f in ev if not f & 2)


class FakeWin:
    """The OS: records every input it was asked to send."""

    def __init__(self):
        self.sent, self.consent_up, self.desk = [], False, "Default"
        self.fg, self.at = 100, 100
        self.exes = {100: ("notepad.exe", "Notepad"), 200: ("cmd.exe", "ConsoleWindowClass")}
        self.levels = {100: 0x2000, 200: 0x2000}
        self.password, self.fg_after, self.fail_keys, self.on_keys = False, None, False, None
        self.at_seq, self.on_check = [], None

    @contextlib.contextmanager
    def dpi(self):
        self.sent.append("dpi")
        yield

    def consent(self):
        if self.on_check:
            self.on_check()
        return self.consent_up

    def input_desktop(self):
        return self.desk

    def foreground(self):
        return self.fg

    def window_at(self, x, y):
        if self.at_seq:  # a window that moves between the two reads
            return self.at_seq.pop(0)
        return self.at

    def describe(self, hwnd):
        return self.exes.get(hwnd, ("", ""))

    def integrity(self, hwnd):
        return self.levels.get(hwnd)

    def is_password(self):
        return self.password

    def virtual(self):
        return -1920, 0, 3840, 1080

    def grab(self, path, *rect):
        self.sent.append(("grab", rect))

    def mouse(self, x, y, flags):
        self.sent.append(("mouse", x, y, flags))

    def wheel(self, d):
        self.sent.append(("wheel", d))

    def keys(self, ev):
        if self.fail_keys:
            self.fail_keys = False
            raise OSError("SendInput sent 2 of 6 events")
        typed = typed_text(ev)
        self.sent.append(("type", typed) if typed is not None else ("keys", ev))
        if self.on_keys:
            self.on_keys()
        if self.fg_after:
            self.fg = self.fg_after

    def vk_for(self, ch):
        return {"/": 0xBF, "?": 0x1BF}.get(ch, -1)

    def title(self, hwnd):
        return {300: "Windows Security Alert"}.get(hwnd, "Untitled")

    def rect(self, hwnd):
        return 10, 10, 300, 200

    def box_text(self, hwnd):
        return "Allow this app to access your network? | Button: Allow | Button: Cancel"

    def launch(self, path):
        self.sent.append(("launch", path))

    def inputs(self):
        return [s for s in self.sent if s != "dpi" and s[0] != "grab"]


def setup(tmp_path, on=True):
    a = make(tmp_path)[0]
    d = dk.Desktop(tmp_path, a, platform="win32")
    told = []

    async def tell(msg):
        told.append(msg)
    w = FakeWin()
    d.wincontrol = wc.Control(w, tell, halted=lambda: a.halted)
    if on:
        a.state_store.set("desktop_enabled", "1")
    return d, a, w, told


def do(d, action, *args):
    return asyncio.run(d.do(action, list(args)))


def test_parse():
    assert wc.parse("click", ["10", "20", "--right", "--double"]) == ("click", 10, 20, True, True)
    assert wc.parse("key", ["cmd+shift+t"]) == ("key", (0x11, 0x10), "t")  # cmd means ctrl
    assert wc.parse("key", ["win+r"]) == ("key", (0x5B,), "r")
    assert wc.parse("open", ["Notepad"]) == ("open", "Notepad")
    for bad in (("click", ["x", "1"]), ("move", ["1", "2", "--right"]), ("scroll", ["999"]), ("key", ["hyper+q"]),
                ("key", ["ctrl+"]), ("key", ["ctrl+alt+del"]), ("key", ["ctrl+alt+delete"]), ("type", [""]),
                ("type", ["x" * 5001]), ("open", [r"C:\x"]), ("open", ["http:x"]), ("open", [r"..\x"]),
                ("open", ["a/b"]), ("open", [".."]), ("nope", [])):
        with pytest.raises(ValueError):
            wc.parse(*bad)


def test_png_roundtrip():
    bgra = bytes([1, 2, 3, 255, 4, 5, 6, 255, 7, 8, 9, 255, 10, 11, 12, 255, 13, 14, 15, 255, 16, 17, 18, 255])
    data = wc.png(3, 2, bgra)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, {}
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        assert struct.unpack(">I", data[pos + 8 + n:pos + 12 + n])[0] == zlib.crc32(kind + body)
        chunks[kind] = body
        pos += 12 + n
    assert struct.unpack(">II", chunks[b"IHDR"][:8]) == (3, 2)
    raw = zlib.decompress(chunks[b"IDAT"])
    assert raw == b"\0" + bytes([3, 2, 1, 6, 5, 4, 9, 8, 7]) + b"\0" + bytes([12, 11, 10, 15, 14, 13, 18, 17, 16])


def test_off_halted_and_audit(tmp_path):
    d, a, w, _ = setup(tmp_path, on=False)
    assert do(d, "click", "1", "1")["ok"] is False and w.inputs() == []  # off by default
    a.state_store.set("desktop_enabled", "1")
    a.kill("stop")
    assert do(d, "type", "hi")["ok"] is False and w.inputs() == []  # Stop halts it
    a.resume()
    assert do(d, "type", "secret words")["ok"] and w.inputs() == [("type", "secret words")]
    logged = [e for e in a.audit.tail(10) if e["event"] == "desktop"]
    assert logged[-1]["args"] == ["<12 chars>"]
    assert d.view()["available"] is True


def test_coordinates_add_the_virtual_screen_origin(tmp_path):
    d, a, w, _ = setup(tmp_path)
    out = do(d, "screenshot")
    assert out["ok"] and (out["width"], out["height"], out["left"], out["top"]) == (3840, 1080, -1920, 0)
    assert do(d, "click", "100", "50", "--double")["ok"]
    assert do(d, "click", "5", "5", "--right")["ok"]
    assert do(d, "move", "0", "0")["ok"] and do(d, "scroll", "-3")["ok"]
    assert w.inputs() == [("mouse", -1820, 50, [2, 4, 2, 4]), ("mouse", -1915, 5, [8, 16]),
                          ("mouse", -1920, 0, []), ("wheel", -360)]
    assert w.sent.count("dpi") == 5  # every action inside the per-monitor DPI context


@pytest.mark.parametrize("state", ["consent", "desktop", "credential", "lock"])
def test_secure_prompts_are_never_touched(tmp_path, state):
    d, a, w, told = setup(tmp_path)
    if state == "consent":
        w.consent_up = True
    elif state == "desktop":
        w.desk = "Winlogon"
    elif state == "credential":
        w.exes[100] = ("credentialuibroker.exe", "Credential Dialog Xaml Host")
    else:
        w.exes[100] = ("lockapp.exe", "Windows.UI.Core.CoreWindow")
    for act, args in (("click", ["1", "1"]), ("type", ["x"]), ("key", ["return"]), ("move", ["1", "1"]),
                      ("scroll", ["1"]), ("open", ["Notepad"])):
        out = do(d, act, *args)
        assert out["ok"] is False and out["blocked"] in ("secure_prompt", "locked"), (act, out)
    assert w.inputs() == []
    if state in ("consent", "credential"):
        assert len(told) == 1  # the phone is told once per prompt, not per action
        w.consent_up, w.exes[100] = False, ("notepad.exe", "Notepad")
        assert do(d, "click", "1", "1")["ok"]
        w.consent_up = True
        do(d, "click", "1", "1")
        assert len(told) == 2  # a new prompt is told again
    else:
        assert told == []  # a locked PC isn't an "admin prompt"
    assert do(d, "screenshot")["ok"]  # looking is fine


def test_a_credential_box_under_the_click_is_refused(tmp_path):
    d, a, w, told = setup(tmp_path)
    w.at, w.exes[300] = 300, ("consent.exe", "Credential Dialog Xaml Host")
    assert do(d, "click", "1", "1")["blocked"] == "secure_prompt" and w.inputs() == [] and len(told) == 1


@pytest.mark.parametrize("box", [("smartscreen.exe", "x"), ("sechealthui.exe", "x"), ("rundll32.exe", "#32770")])
def test_allow_boxes_are_refused(tmp_path, box):
    d, a, w, told = setup(tmp_path)
    w.at, w.exes[300], w.levels[300] = 300, box, 0x2000  # 300's title is "Windows Security Alert"
    out = do(d, "click", "1", "1")
    assert out["blocked"] == "allow_box" and "desktop_consent" in out["reason"] and w.inputs() == []
    assert len(told) == 1 and "Face ID" in told[0] and "_tell" not in out
    do(d, "click", "1", "1")
    assert len(told) == 1  # once per box


def test_ordinary_dialogs_are_not_allow_boxes(tmp_path):
    """PLAN-REVIEW edit 5: Win+R and copy / delete confirmations (#32770 in explorer) stay usable."""
    d, a, w, _ = setup(tmp_path)
    w.at, w.exes[301], w.levels[301] = 301, ("explorer.exe", "#32770"), 0x2000
    assert do(d, "click", "1", "1")["ok"]


@pytest.mark.parametrize("level", [0x3000, 0x4000, None])
def test_uipi_admin_window_is_refused_plainly(tmp_path, level):
    d, a, w, _ = setup(tmp_path)
    w.levels[100] = level  # above Medium (even if the relay runs as admin), or the token can't be read
    for act, args in (("click", ["1", "1"]), ("type", ["x"]), ("key", ["ctrl+c"]), ("scroll", ["1"])):
        out = do(d, act, *args)
        assert out["blocked"] == "uipi" and "admin" in out["reason"], act
    assert w.inputs() == []
    assert do(d, "move", "1", "1")["ok"]  # moving the pointer over it is fine


@pytest.mark.parametrize("pw", [True, None])
def test_password_fields_refused_and_probe_failure_fails_closed(tmp_path, pw):
    d, a, w, _ = setup(tmp_path)
    w.password = pw
    for act, args in (("type", ["hunter2"]), ("key", ["ctrl+v"]), ("key", ["return"])):
        assert do(d, act, *args)["blocked"] == "password", act
    assert w.inputs() == []
    assert do(d, "click", "1", "1")["ok"]  # clicking is not typing


def test_typing_honesty(tmp_path):
    d, a, w, _ = setup(tmp_path)
    w.fg_after = 200
    out = do(d, "type", "hello")
    assert out["ok"] is False and "cmd.exe" in out["reason"] and w.inputs() == [("type", "hello")]
    w.fg, w.fg_after = 100, 200
    out = do(d, "key", "ctrl+s")
    assert out["ok"] is False and "changed while typing" in out["reason"]


def test_window_changed_before_typing_sends_nothing(tmp_path):
    d, a, w, _ = setup(tmp_path)
    orig = w.is_password

    def switch():
        w.fg = 200
        return orig()
    w.is_password = switch
    out = do(d, "type", "hello")
    assert out["ok"] is False and "nothing was sent" in out["reason"] and w.inputs() == []


def test_key_events(tmp_path):
    w = FakeWin()
    assert wc._key_events(w, (0x11, 0x10), "t") == [(0x11, 0), (0x10, 0), (0x54, 0), (0x54, 2), (0x10, 2),
                                                     (0x11, 2)]
    assert wc._key_events(w, (), "left") == [(0x25, 1), (0x25, 3)]  # extended key
    assert wc._key_events(w, (), "?") == [(0x10, 0), (0xBF, 0), (0xBF, 2), (0x10, 2)]  # layout shift added
    with pytest.raises(ValueError):
        wc._key_events(w, (), "€")


def test_find_app_only_matches_names(tmp_path):
    sm = tmp_path / "Programs"
    (sm / "Tools").mkdir(parents=True)
    (sm / "Tools" / "My Editor.lnk").write_text("")
    sysroot = tmp_path / "Windows"
    (sysroot / "System32").mkdir(parents=True)
    (sysroot / "System32" / "notepad.exe").write_text("")
    none = lambda exe: None  # noqa: E731
    assert wc.find_app("my editor", [sm], str(sysroot), none) == str(sm / "Tools" / "My Editor.lnk")
    assert wc.find_app("Notepad", [sm], str(sysroot), none) == str(sysroot / "System32" / "notepad.exe")
    assert wc.find_app("nothing", [sm], str(sysroot), none) is None
    assert wc.find_app("x", [sm], str(sysroot), lambda exe: r"C:\Apps\x.exe" if exe == "x.exe" else None) \
        == r"C:\Apps\x.exe"


def test_open_launches_what_it_found(tmp_path, monkeypatch):
    d, a, w, _ = setup(tmp_path)
    monkeypatch.setattr(wc, "find_app", lambda name: r"C:\Windows\System32\notepad.exe" if name == "Notepad" else None)
    assert do(d, "open", "Notepad") == {"ok": True, "opened": "notepad"}
    assert w.inputs() == [("launch", r"C:\Windows\System32\notepad.exe")]
    assert do(d, "open", "Nope")["ok"] is False


class Approvals:
    """approvals.request stand-in: answers yes / no and records the card."""

    def __init__(self, a, yes=True):
        self.a, self.yes, self.cards = a, yes, []

    def __getattr__(self, k):
        return getattr(self.a, k)

    async def request(self, action, params, summary, timeout_s=None):
        self.cards.append((action, params, summary))
        return {"decision": "approved" if self.yes else "denied"}


def box_setup(tmp_path, yes=True):
    d, a, w, told = setup(tmp_path)
    d.approvals = Approvals(a, yes)
    shown = []

    async def show(path, caption):
        shown.append((path, caption))
    d.show = show
    w.fg = w.at = 300
    w.exes[300], w.levels[300] = ("rundll32.exe", "#32770"), 0x2000
    return d, w, shown


def ask(d, summary="allow the network box"):
    return asyncio.run(wc.control(d).ask_consent(d, summary))


def test_allow_box_one_click_after_face_id(tmp_path):
    d, w, shown = box_setup(tmp_path)
    r = ask(d)
    action, params, summary = d.approvals.cards[0]
    assert r["decision"] == "approved" and action == "desktop_consent" and params == {"prompt_from": "rundll32.exe"}
    assert "Windows Security Alert" in summary and "Button: Allow" in summary and "allow the network box" in summary
    assert shown and shown[0][0].name.endswith("-box.png") and ("grab", (10, 10, 300, 200)) in w.sent  # the crop
    assert do(d, "type", "x")["blocked"] == "allow_box"  # never typing into it
    assert do(d, "click", "5", "5")["ok"]  # one click
    assert [i for i in w.inputs() if i[0] == "mouse"] == [("mouse", -1915, 5, [2, 4])]
    assert do(d, "click", "5", "5")["blocked"] == "allow_box"  # the second needs a new Face ID


def test_allow_box_no_face_id_no_click(tmp_path):
    d, w, _ = box_setup(tmp_path, yes=False)
    assert ask(d)["decision"] == "denied"
    assert do(d, "click", "5", "5")["blocked"] == "allow_box" and w.inputs() == []


def test_allow_box_token_expires_and_is_bound_to_the_box(tmp_path, monkeypatch):
    d, w, _ = box_setup(tmp_path)
    ask(d)
    c = wc.control(d)
    c.consent = (c.consent[0] - 61,) + c.consent[1:]
    assert do(d, "click", "5", "5")["blocked"] == "allow_box"  # expired
    ask(d)
    w.at, w.exes[301], w.levels[301] = 301, ("smartscreen.exe", "x"), 0x2000
    assert do(d, "click", "5", "5")["blocked"] == "allow_box"  # another box: refused, and the yes is spent
    w.at = 300
    assert do(d, "click", "5", "5")["blocked"] == "allow_box"
    ask(d)
    monkeypatch.setattr(w, "title", lambda h: "Open File - Security Warning")
    assert do(d, "click", "5", "5")["blocked"] == "allow_box"  # same handle, different box
    assert w.inputs() == []


@pytest.mark.parametrize("state", ["consent", "desktop", "credential", "none"])
def test_ask_never_for_secure_prompts_or_without_a_box(tmp_path, state):
    d, w, shown = box_setup(tmp_path)
    if state == "consent":
        w.consent_up = True
    elif state == "desktop":
        w.desk = "Winlogon"
    elif state == "credential":
        w.exes[300] = ("credentialuibroker.exe", "x")
    else:
        w.fg = 100
    r = ask(d)
    assert r["decision"] == "denied" and d.approvals.cards == [] and shown == []
    assert wc.control(d).consent is None


def test_typing_in_batches_stop_and_window_checked_between(tmp_path):
    d, a, w, _ = setup(tmp_path)
    text = "a" * 450
    assert do(d, "type", text)["ok"] and [i[1] for i in w.inputs()] == ["a" * 200, "a" * 200, "a" * 50]
    w.sent.clear()
    w.on_keys = lambda: a.kill("stop")
    out = do(d, "type", text)
    assert out["ok"] is False and "stopped: 200 of 450" in out["reason"] and len(w.inputs()) == 1
    a.resume()
    w.sent.clear()
    w.on_keys = lambda: setattr(w, "fg", 200)
    out = do(d, "type", text)
    assert "200 of 450" in out["reason"] and "cmd.exe" in out["reason"] and len(w.inputs()) == 1


def test_enter_and_tab_are_real_keys():
    ev = wc.text_events("a\r\nb\tc")
    assert (0x0D, 0) in ev and (0x09, 0) in ev and (0x0A, 4) not in ev and (0x0D, 4) not in ev
    assert typed_text(ev) == "a\nb\tc"


def test_modifiers_released_when_sendinput_fails(tmp_path):
    d, a, w, _ = setup(tmp_path)
    w.fail_keys = True
    assert do(d, "key", "ctrl+shift+t")["ok"] is False
    (released,) = [i[1] for i in w.inputs()]
    assert {vk for vk, f in released} == {0x11, 0x10, 0x54} and all(f & 2 for vk, f in released)


def test_stop_voids_the_one_click_yes(tmp_path):
    d, w, _ = box_setup(tmp_path)

    async def run():
        c = wc.control(d)
        await c.ask_consent(d, "allow it")
        assert c.consent is not None
        d.approvals.a.kill("stop")
        for _ in range(50):
            if c.consent is None:
                break
            await asyncio.sleep(0.05)
        assert c.consent is None
        d.approvals.a.resume()
    asyncio.run(run())
    assert do(d, "click", "5", "5")["blocked"] == "allow_box" and w.inputs() == []


def test_ask_refused_for_an_admin_box(tmp_path):
    d, w, shown = box_setup(tmp_path)
    w.levels[300] = 0x3000
    r = ask(d)
    assert r["decision"] == "denied" and "admin" in r["reason"] and d.approvals.cards == []


@pytest.mark.parametrize("act,args", [("click", ["5", "5"]), ("scroll", ["2"])])
def test_window_under_the_pointer_changing_sends_nothing(tmp_path, act, args):
    """SEC-REVIEW M1: the target is read after the slow checks and again right before SendInput."""
    d, a, w, _ = setup(tmp_path)
    w.at_seq = [100, 200]  # notepad when checked, then something else at the moment of the click
    out = do(d, act, *args)
    assert out["ok"] is False and "changed" in out["reason"] and w.inputs() == []
    w.at_seq = [100, 100]
    assert do(d, act, *args)["ok"]


def test_slow_checks_run_before_the_target_is_sampled(tmp_path):
    d, a, w, _ = setup(tmp_path)
    order = []
    w.on_check = lambda: order.append("consent")
    real = w.window_at
    w.window_at = lambda x, y: order.append("window_at") or real(x, y)
    do(d, "click", "5", "5")
    assert order[0] == "consent" and order.count("window_at") == 2


@pytest.mark.parametrize("act,args", [("click", ["5", "5"]), ("scroll", ["1"]), ("move", ["1", "1"]),
                                      ("key", ["return"]), ("open", ["Notepad"]), ("type", ["hi"])])
def test_stop_during_the_checks_sends_nothing(tmp_path, act, args, monkeypatch):
    """SEC-REVIEW L1: Stop pressed while the checks run (after Desktop.do let it in) still stops the input."""
    d, a, w, _ = setup(tmp_path)
    monkeypatch.setattr(wc, "find_app", lambda name: r"C:\Windows\notepad.exe")
    w.on_check = lambda: a.kill("stop")
    out = do(d, act, *args)
    assert out["ok"] is False and "stopped" in out["reason"] and w.inputs() == []
    a.resume()


@pytest.mark.parametrize("flag", ["--right", "--double"])
def test_an_approved_click_is_one_left_click(tmp_path, flag):
    """SEC-REVIEW L2."""
    d, w, _ = box_setup(tmp_path)
    ask(d)
    out = do(d, "click", "5", "5", flag)
    assert out["blocked"] == "allow_box" and "one left click" in out["reason"] and w.inputs() == []
    assert do(d, "click", "5", "5")["ok"]  # the yes wasn't spent by the refused one


def test_bare_win_key():
    assert wc.parse("key", ["win"]) == ("key", (), "win")
    assert wc._key_events(FakeWin(), (), "win") == [(0x5B, 1), (0x5B, 3)]
