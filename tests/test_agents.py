import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from relay import agents

# checked: passed as argv to a .cmd that echoes %*, this creates marker.txt (odd quote count)
TRICKY = 'say hi" & echo PWNED > marker.txt & 100% — ok\nline2 é ^ | > %PATH%'


def cfg(**kw):
    base = dict(adapter="headless", preset="custom", cmd=[], cwd=None,
                terminal_file=None, capture_reply=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Recorder:
    def __init__(self):
        self.spoken, self.shown = [], []

    async def speak(self, text, reply):
        self.spoken.append(text)
        return 1

    async def show(self, path, caption):
        self.shown.append((Path(path).read_text(encoding="utf-8"), caption))


def script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    return [sys.executable, str(p)]


def make(tmp_path, rec, **kw):
    c = cfg(cwd=tmp_path, **kw)
    return agents.make_adapter(c, rec.speak, rec.show, home=tmp_path)


# fake agent: appends "start/end <stdin>" lines to log.txt in its cwd
LOGGER = """import sys, time, pathlib
t = sys.stdin.buffer.read().decode('utf-8')
log = pathlib.Path('log.txt')
with log.open('a', encoding='utf-8') as f: f.write('start ' + t + '\\n')
time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 0)
with log.open('a', encoding='utf-8') as f: f.write('end ' + t + '\\n')
"""


def test_herdr_args_verbatim(tmp_path):
    out = tmp_path / "out.txt"
    term = tmp_path / "session.json"
    term.write_text('{"terminal": "t9"}', encoding="utf-8")
    fake_hc = (f"import sys,pathlib;pathlib.Path({str(out)!r}).write_text("
               "'|'.join(sys.argv[1:]),encoding='utf-8',newline='')")
    a = agents.HerdrAdapter(term, hc=[sys.executable, "-c", fake_hc])
    assert asyncio.run(a.deliver(TRICKY)) is True
    assert out.read_text(encoding="utf-8") == "send|t9|" + TRICKY


def test_herdr_missing_terminal_returns_false(tmp_path):
    a = agents.HerdrAdapter(tmp_path / "nope.json")
    assert asyncio.run(a.deliver("x")) is False


@pytest.mark.skipif(os.name != "nt", reason="npm .cmd shim case is Windows-only")
def test_headless_stdin_verbatim(tmp_path):
    out = tmp_path / "got.txt"
    py = tmp_path / "agent.py"
    py.write_text("import sys,pathlib;pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                  encoding="utf-8")
    shim = tmp_path / "agent.cmd"
    shim.write_text(f'@"{sys.executable}" "{py}" "{out}" %*\r\n', encoding="utf-8")
    rec = Recorder()
    a = make(tmp_path, rec, cmd=[str(shim)])

    async def go():
        assert await a.deliver(TRICKY) is True
        await a.idle()
    asyncio.run(go())
    assert out.read_bytes().decode("utf-8") == TRICKY
    assert not (tmp_path / "marker.txt").exists()


def test_headless_serialises_turns(tmp_path):
    rec = Recorder()
    a = make(tmp_path, rec, cmd=[*script(tmp_path, "a.py", LOGGER), "0.2"])

    async def go():
        for t in ("one", "two", "three"):
            assert await a.deliver(t) is True
        await a.idle()
    asyncio.run(go())
    lines = (tmp_path / "log.txt").read_text(encoding="utf-8").splitlines()
    assert lines == ["start one", "end one", "start two", "end two", "start three", "end three"]


def test_headless_first_then_next_argv(tmp_path):
    argv_log = tmp_path / "argv.txt"
    body = (f"import sys,json;sys.stdin.read();open({str(argv_log)!r},'a').write("
            "json.dumps(sys.argv[1:])+'\\n')")
    p = tmp_path / "fake.py"
    p.write_text(body, encoding="utf-8")
    preset = {"first": [sys.executable, str(p), "--session-id", "{session}"],
              "next": [sys.executable, str(p), "--resume", "{session}"],
              "stdin": True, "capture_reply": False, "rules_file": "X.md", "status": "experimental"}
    rec = Recorder()
    a = agents.HeadlessAdapter("fake", preset, tmp_path, tmp_path, rec.speak, rec.show)

    async def go():
        await a.deliver("a")
        await a.deliver("b")
        await a.idle()
    asyncio.run(go())
    first, second = [json.loads(x) for x in argv_log.read_text().splitlines()]
    assert first[0] == "--session-id" and second[0] == "--resume"
    assert first[1] == second[1] and len(first[1]) == 36
    state = json.loads((tmp_path / "agent-session.json").read_text(encoding="utf-8"))
    assert state == {"preset": "fake", "session": first[1]}
    # a new adapter (relay restart) resumes the stored session
    b = agents.HeadlessAdapter("fake", preset, tmp_path, tmp_path, rec.speak, rec.show)

    async def go2():
        await b.deliver("c")
        await b.idle()
    asyncio.run(go2())
    third = json.loads(argv_log.read_text().splitlines()[2])
    assert third == ["--resume", first[1]]


def test_capture_reply_speaks_two_sentences_and_shows_rest(tmp_path):
    body = "import sys;sys.stdin.read();print('One here. Two here! Three here? Four here.')"
    rec = Recorder()
    a = make(tmp_path, rec, cmd=script(tmp_path, "r.py", body), capture_reply=True)

    async def go():
        await a.deliver("x")
        await a.idle()
    asyncio.run(go())
    assert rec.spoken == ["One here. Two here!"]
    assert len(rec.shown) == 1 and rec.shown[0][0].strip() == "One here. Two here! Three here? Four here."


def test_no_capture_ignores_stdout(tmp_path):
    body = "import sys;sys.stdin.read();print('Hello.')"
    rec = Recorder()
    a = make(tmp_path, rec, preset="custom", cmd=script(tmp_path, "r.py", body), capture_reply=False)

    async def go():
        await a.deliver("x")
        await a.idle()
    asyncio.run(go())
    assert rec.spoken == [] and rec.shown == []


def test_agent_missing_returns_false(tmp_path):
    rec = Recorder()
    a = make(tmp_path, rec, cmd=["definitely-not-an-agent-xyz"])
    assert asyncio.run(a.deliver("x")) is False
    assert asyncio.run(a.healthy()) is False


def test_timeout_keeps_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "TURN_TIMEOUT_S", 0.1)
    rec = Recorder()
    a = make(tmp_path, rec, cmd=[*script(tmp_path, "a.py", LOGGER), "0.4"])

    async def go():
        await a.deliver("one")
        await a.deliver("two")
        await a.idle()
    asyncio.run(go())
    assert agents.STILL_WORKING_MSG in rec.spoken
    lines = (tmp_path / "log.txt").read_text(encoding="utf-8").splitlines()
    assert lines == ["start one", "end one", "start two", "end two"]


def alive(pid: int) -> bool:
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_stop_kills_process_tree_and_clears_queue(tmp_path):
    pids = tmp_path / "pids.txt"
    body = f"""import sys, subprocess, time, pathlib
t = sys.stdin.read()
pathlib.Path('log.txt').open('a').write(t + '\\n')
c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
pathlib.Path({str(pids)!r}).write_text(f'{{__import__("os").getpid()}} {{c.pid}}')
time.sleep(60)
"""
    rec = Recorder()
    a = make(tmp_path, rec, cmd=script(tmp_path, "tree.py", body))

    async def go():
        await a.deliver("one")
        await a.deliver("two")
        await a.deliver("three")
        for _ in range(100):
            if pids.exists() and pids.read_text().strip():
                break
            await asyncio.sleep(0.1)
        await a.stop()
        await asyncio.wait_for(a.idle(), 10)
    asyncio.run(go())
    parent, child = map(int, pids.read_text().split())
    deadline = time.time() + 5
    while (alive(parent) or alive(child)) and time.time() < deadline:
        time.sleep(0.2)
    assert not alive(parent) and not alive(child)
    assert (tmp_path / "log.txt").read_text().split() == ["one"]


def test_stop_then_deliver_runs_again(tmp_path):
    rec = Recorder()
    a = make(tmp_path, rec, cmd=script(tmp_path, "a.py", LOGGER))

    async def go():
        await a.stop()
        await a.deliver("again")
        await a.idle()
    asyncio.run(go())
    assert "end again" in (tmp_path / "log.txt").read_text(encoding="utf-8")


def test_presets_schema():
    presets = agents.load_presets()
    keys = {"first", "next", "stdin", "capture_reply", "rules_file", "status"}
    assert {"claude", "codex", "gemini", "aider", "opencode", "custom"} <= presets.keys()
    for name, p in presets.items():
        assert set(p) - {"events", "name", "signin"} == keys and p.get("events") in (None, "claude"), name
        assert ("signin" in p) == (name in ("claude", "codex")), name  # a browser sign-in the installer runs
        assert p["status"] in ("verified", "experimental")
        assert (p["status"] == "verified") == (name in ("claude", "codex")), name
        if p["stdin"]:
            assert not any("{text}" in x or "{message_file}" in x for x in p["first"] + p["next"]), name
    assert presets["custom"]["capture_reply"] is True
    # O-0051: headless `claude -p` has no TTY to approve anything (speak failed, user heard nothing). Owner: every
    # agent gets full access (agreed at setup), so Claude skips permission prompts, which also covers speak/show.
    for k in ("first", "next"):
        assert "--dangerously-skip-permissions" in presets["claude"][k], presets["claude"][k]
    # Owner decision: every agent gets full access (agreed at setup). Codex's default sandbox is read-only: it could not
    # write a file, so "make a file and send it to my phone" failed. Replies still come from stdout.
    assert presets["codex"]["capture_reply"] is True
    for k in ("first", "next"):
        argv = presets["codex"][k]
        assert "--dangerously-bypass-approvals-and-sandbox" in argv and argv[-1] == "-", argv
        assert not any(x in ("-s", "--sandbox") for x in argv), argv


def test_make_adapter_herdr_and_custom_needs_cmd(tmp_path):
    rec = Recorder()
    h = agents.make_adapter(cfg(adapter="herdr", terminal_file=tmp_path / "s.json"),
                            rec.speak, rec.show, home=tmp_path)
    assert h.name == "herdr"
    with pytest.raises(ValueError):
        agents.make_adapter(cfg(preset="custom", cmd=[]), rec.speak, rec.show, home=tmp_path)
    with pytest.raises(ValueError):
        agents.make_adapter(cfg(preset="nope"), rec.speak, rec.show, home=tmp_path)


# --- O-0108: status events (working + label, idle) ---

STREAM_AGENT = """import json, sys
sys.stdin.read()
def out(o): print(json.dumps(o), flush=True)
out({"type": "system", "subtype": "init"})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"},
    {"type": "tool_use", "name": "WebSearch", "input": {"query": "x"}}]}})
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
    "input": {"command": "speak 'hi'", "description": "Speak"}}]}})
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
    "input": {"command": "pytest", "description": "Run the tests"}}]}})
print("not json")
out({"type": "result", "result": "Done. All good."})
"""


def test_stream_json_tool_calls_become_working_labels_then_idle(tmp_path):
    rec, status = Recorder(), []

    async def on_status(state, label=""):
        status.append((state, label))
    preset = {"first": script(tmp_path, "s.py", STREAM_AGENT), "next": script(tmp_path, "s.py", STREAM_AGENT),
              "stdin": True, "capture_reply": False, "events": "claude", "rules_file": "X.md"}
    a = agents.HeadlessAdapter("fake", preset, tmp_path, tmp_path, rec.speak, rec.show,
                               status=on_status, spoken=lambda: len(rec.spoken))

    async def go():
        await a.deliver("x")
        await a.idle()
        await asyncio.sleep(0.05)  # idle is sent right after task_done
    asyncio.run(go())
    # the speak call is not "working"; no reply was spoken this turn, so the app is told "idle"
    assert status == [("working", "Searching the web"), ("working", "Run the tests"), ("idle", "")]
    assert rec.spoken == []


def test_stream_json_capture_uses_result_and_no_idle_after_a_reply(tmp_path):
    rec, status = Recorder(), []

    async def on_status(state, label=""):
        status.append(state)
    preset = {"first": script(tmp_path, "s.py", STREAM_AGENT), "next": script(tmp_path, "s.py", STREAM_AGENT),
              "stdin": True, "capture_reply": True, "events": "claude", "rules_file": "X.md"}
    a = agents.HeadlessAdapter("fake", preset, tmp_path, tmp_path, rec.speak, rec.show,
                               status=on_status, spoken=lambda: len(rec.spoken))

    async def go():
        await a.deliver("x")
        await a.idle()
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert rec.spoken == ["Done. All good."] and "idle" not in status


def test_tool_label():
    assert agents.tool_label({"name": "Bash", "input": {"command": "show a.png"}}) is None
    assert agents.tool_label({"name": "Bash", "input": {"command": "showcase", "description": ""}}) == "Running a command"
    assert agents.tool_label({"name": "Bash", "input": {"command": "x", "description": "d" * 41}}) == "Running a command"
    assert agents.tool_label({"name": "mcp__claude_ai_Gmail__search_threads"}) == "Checking email"
    assert agents.tool_label({"name": "Read"}) == "Reading files"
    assert agents.tool_label({"name": "SomethingNew"}) == "Working"


def test_claude_preset_streams_events():
    p = agents.load_presets()["claude"]
    assert p["events"] == "claude" and p["first"][-3:] == ["--output-format", "stream-json", "--verbose"]


# --- al-fable-2 #1 / al-fable-1 F2 / al-fable-2 #8 ---

BIG_LINE_AGENT = """import json, sys
sys.stdin.read()
print(json.dumps({"type": "user", "message": {"content": "x" * 100_000}}), flush=True)
print(json.dumps({"type": "result", "result": "Done."}), flush=True)
"""


def _stream_adapter(tmp_path, body, capture, rec, status=None):
    preset = {"first": script(tmp_path, "s.py", body), "next": script(tmp_path, "s.py", body),
              "stdin": True, "capture_reply": capture, "events": "claude", "rules_file": "X.md"}
    return agents.HeadlessAdapter("fake", preset, tmp_path, tmp_path, rec.speak, rec.show,
                                  status=status, spoken=lambda: len(rec.spoken))


def run_turn(a):
    async def go():
        await a.deliver("x")
        await a.idle()
    asyncio.run(go())


def test_stream_json_line_over_64k_does_not_kill_the_turn(tmp_path):
    rec = Recorder()
    run_turn(_stream_adapter(tmp_path, BIG_LINE_AGENT, True, rec))
    assert rec.spoken == ["Done."]


def test_failed_turn_is_spoken(tmp_path):
    rec = Recorder()
    run_turn(_stream_adapter(tmp_path, "import sys; sys.stdin.read(); sys.exit(3)", False, rec))
    assert rec.spoken == [agents.FAILED_MSG]

