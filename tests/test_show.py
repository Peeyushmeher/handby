import asyncio
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from relay import show  # noqa: E402
from relay.show import Shower, caption_of, enqueue, pending, safe_name, validate  # noqa: E402

NOW = datetime(2026, 11, 18, 12, 0, 0)


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 5))


def png(tmp_path, name="x.png", data=b"\x89PNG data"):
    p = tmp_path / name
    p.write_bytes(data)
    return p


class Sends:
    def __init__(self, fail_on=None, delay=0.0):
        self.seen, self.fail_on, self.delay = [], fail_on, delay

    async def __call__(self, path, caption):
        await asyncio.sleep(self.delay)
        if self.fail_on is not None and len(self.seen) + 1 == self.fail_on:
            self.fail_on = None
            raise ConnectionError("phone dropped")
        self.seen.append((path.name, caption))


def test_safe_name_strips_dirs_and_odd_chars():
    assert safe_name(r"..\a b/é&x.PNG") == "__x.png"
    assert safe_name("..") == "file"
    assert safe_name(".hidden.txt") == "hidden.txt"


def test_safe_name_caps_length():
    n = safe_name("a" * 300 + ".pdf")
    assert len(n) == 80 and n.endswith(".pdf")


def test_validate_rejects_missing_dir_empty_big_badext(tmp_path, monkeypatch):
    assert "not found" in validate(tmp_path / "nope.png")
    d = tmp_path / "d.png"
    d.mkdir()
    assert "not a file" in validate(d)
    assert "empty" in validate(png(tmp_path, "e.png", b""))
    assert "type" in validate(png(tmp_path, "x.exe"))
    monkeypatch.setattr(show, "SHOW_MAX_BYTES", 10)
    assert "too big" in validate(png(tmp_path, "big.png", b"x" * 11))
    assert validate(png(tmp_path, "ok.png", b"x" * 10)) is None


def test_enqueue_copies_with_caption(tmp_path):
    src = png(tmp_path)
    q = enqueue(src, 'q "x"\nl2', tmp_path / "outbox", NOW)
    assert q.read_bytes() == src.read_bytes()
    assert re.fullmatch(r"\d{8}-\d{6}-\d+-x\.png", q.name)
    assert caption_of(q) == 'q "x"\nl2'
    assert src.exists()


def test_enqueue_same_second_unique(tmp_path):
    out = tmp_path / "outbox"
    a = enqueue(png(tmp_path), "a", out, NOW)
    b = enqueue(png(tmp_path), "b", out, NOW)
    assert a != b
    assert pending(out) == [a, b]


def test_flush_sends_in_order_and_moves_to_sent(tmp_path):
    out = tmp_path / "outbox"
    qs = [enqueue(png(tmp_path), f"c{i}", out, NOW) for i in range(3)]
    send = Sends()
    assert run(Shower(out, send, lambda: True).flush()) == 3
    assert send.seen == [(q.name, f"c{i}") for i, q in enumerate(qs)]
    assert pending(out) == []
    for q in qs:
        assert (out / "sent" / q.name).exists()
        assert (out / "sent" / (q.name + ".json")).exists()


def test_flush_noop_when_phone_away(tmp_path):
    out = tmp_path / "outbox"
    q = enqueue(png(tmp_path), "", out, NOW)
    send = Sends()
    assert run(Shower(out, send, lambda: False).flush()) == 0
    assert send.seen == [] and pending(out) == [q]


def test_flush_keeps_item_on_send_error(tmp_path):
    out = tmp_path / "outbox"
    qs = [enqueue(png(tmp_path), f"c{i}", out, NOW) for i in range(3)]
    send = Sends(fail_on=2)
    shower = Shower(out, send, lambda: True)
    assert run(shower.flush()) == 1
    assert (out / "sent" / qs[0].name).exists()
    assert pending(out) == qs[1:]
    assert run(shower.flush()) == 2
    assert [n for n, _ in send.seen] == [q.name for q in qs]


def test_pending_survives_new_instance(tmp_path):
    out = tmp_path / "outbox"
    enqueue(png(tmp_path), "c", out, NOW)
    send = Sends()
    assert run(Shower(out, send, lambda: True).flush()) == 1


def test_concurrent_flush_sends_once(tmp_path):
    out = tmp_path / "outbox"
    for i in range(3):
        enqueue(png(tmp_path), f"c{i}", out, NOW)
    send = Sends(delay=0.05)
    shower = Shower(out, send, lambda: True)

    async def both():
        return await asyncio.gather(shower.flush(), shower.flush())

    assert sum(run(both())) == 3
    assert len(send.seen) == 3 and len({n for n, _ in send.seen}) == 3


# --- Task 3: /show endpoint + CLI ---
import json  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, HTTPServer  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def test_accept_show_ok_and_errors(tmp_path):
    from relay.main import accept_show
    out = tmp_path / "outbox"
    code, body = accept_show({"path": str(png(tmp_path)), "caption": "hi"}, out)
    assert code == 202 and body["queued"] == 1 and len(pending(out)) == 1
    code, body = accept_show({"path": 5}, out)
    assert code == 400 and "want" in body["error"]
    code, body = accept_show({"path": str(tmp_path / "nope.png"), "caption": ""}, out)
    assert code == 400 and "not found" in body["error"]
    code, body = accept_show("junk", out)
    assert code == 400
    assert len(pending(out)) == 1


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_show_cli_exit_2_when_relay_down(tmp_path):
    env = {**os.environ, "BV_RELAY_URL": f"http://127.0.0.1:{free_port()}"}
    r = subprocess.run([sys.executable, str(ROOT / "bin" / "show.py"), str(png(tmp_path)), "hi"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 2
    assert "voice relay not running" in r.stderr


def test_show_cli_passes_path_and_caption_verbatim(tmp_path):
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(202)
            self.end_headers()
            self.wfile.write(b'{"queued": 1, "phone": false}')

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    f = png(tmp_path, "a b é.png")
    env = {**os.environ, "BV_RELAY_URL": f"http://127.0.0.1:{srv.server_port}"}
    r = subprocess.run([sys.executable, str(ROOT / "bin" / "show.py"), str(f), 'say "hi"', "&", "100%"],
                       capture_output=True, text=True, encoding="utf-8", env=env, cwd=tmp_path)
    srv.server_close()
    assert r.returncode == 0, r.stderr
    assert seen["path"] == "/show"
    assert seen["body"] == {"path": str(f.resolve()), "caption": 'say "hi" & 100%'}
    assert "phone away" in r.stdout


# --- Task U2: receive_upload ---
from types import SimpleNamespace  # noqa: E402

from relay.show import receive_upload  # noqa: E402


class FakeReader:
    def __init__(self, name, chunks, caption="", fail_at=None, kind=None):
        attrs = {"caption": caption} | ({"kind": kind} if kind else {})
        self.info = SimpleNamespace(name=name, attributes=attrs)
        self.chunks, self.fail_at, self.closed = chunks, fail_at, False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for i, c in enumerate(self.chunks):
            if i == self.fail_at:
                raise RuntimeError("stream aborted")
            yield c

    def close(self):
        self.closed = True


class Images:
    def __init__(self):
        self.seen = []

    async def __call__(self, path, caption, kind="image"):
        self.seen.append((path, caption) if kind == "image" else (path, caption, kind))


class Texts:
    def __init__(self):
        self.seen = []

    async def __call__(self, text):
        self.seen.append(text)


def test_receive_upload_saves_and_reports(tmp_path):
    inbox, img = tmp_path / "inbox", Images()
    p = run(receive_upload(FakeReader("my pic.JPG", [b"ab", b"cd"], 'q "x"\nl2'), inbox, img))
    assert p.read_bytes() == b"abcd" and p.parent == inbox
    assert re.fullmatch(r"\d{8}-\d{6}-\d+-my_pic\.jpg", p.name)
    assert img.seen == [(str(p), 'q "x"\nl2')]


def test_receive_upload_any_other_file_is_a_file(tmp_path):
    inbox, img = tmp_path / "inbox", Images()
    p = run(receive_upload(FakeReader("Report Q3.PDF", [b"%PDF"], "read this"), inbox, img))
    assert p.read_bytes() == b"%PDF" and p.name.endswith("-Report_Q3.pdf")
    assert img.seen == [(str(p), "read this", "file")]


def test_receive_upload_text_goes_inline(tmp_path):
    inbox, img, txt = tmp_path / "inbox", Images(), Texts()
    r = FakeReader("text.txt", ["héllo https://example.com/a?b=1\n2".encode()], kind="text")
    assert run(receive_upload(r, inbox, img, txt)) is None
    assert txt.seen == ["héllo https://example.com/a?b=1\n2"] and img.seen == []
    assert not inbox.exists() or not any(inbox.iterdir())


def test_receive_upload_long_text_saved_as_file(tmp_path, monkeypatch):
    monkeypatch.setattr(show, "TEXT_INLINE_CHARS", 5)
    inbox, img, txt = tmp_path / "inbox", Images(), Texts()
    p = run(receive_upload(FakeReader("text.txt", [b"0123456789"], kind="text"), inbox, img, txt))
    assert p.read_text(encoding="utf-8") == "0123456789" and txt.seen == []
    assert img.seen == [(str(p), "pasted text", "file")]


def test_receive_upload_text_too_big_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(show, "TEXT_MAX_BYTES", 3)
    inbox, img, txt = tmp_path / "inbox", Images(), Texts()
    assert run(receive_upload(FakeReader("text.txt", [b"ab", b"cd"], kind="text"), inbox, img, txt)) is None
    assert txt.seen == [] and img.seen == []


def test_receive_upload_too_big_removes_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(show, "SHOW_MAX_BYTES", 3)
    inbox, img = tmp_path / "inbox", Images()
    assert run(receive_upload(FakeReader("a.png", [b"ab", b"cd"]), inbox, img)) is None
    assert not any(inbox.iterdir()) and img.seen == []


def test_receive_upload_stream_error_removes_partial(tmp_path):
    inbox, img = tmp_path / "inbox", Images()
    assert run(receive_upload(FakeReader("a.png", [b"ab", b"cd"], fail_at=1), inbox, img)) is None
    assert not any(inbox.iterdir()) and img.seen == []


def test_one_unsendable_file_does_not_block_the_rest(tmp_path):
    """al-fable-2 #13: an item whose send always fails stayed at the head of the queue for ever."""
    out = tmp_path / "outbox"
    bad = enqueue(png(tmp_path, "bad.png"), "bad", out, NOW)
    good = enqueue(png(tmp_path, "good.png"), "good", out, NOW)

    async def send(path, caption):
        if caption == "bad":
            raise ValueError("can't send this one")
        seen.append(caption)
    seen = []
    shower = Shower(out, send, lambda: True)
    for _ in range(4):  # one flush per reconnect / show
        run(shower.flush())
    assert seen == ["good"] and pending(out) == [] and (out / "failed" / bad.name).exists()
    assert (out / "sent" / good.name).exists()
