"""O-0196: after a restart, bring back the one agent Handby talks to (herdr adapter, `handby agent start` only).

Three owner-only files in the home, each with one writer (any same-user process can write them, so every
reader validates):
  agent-terminal.json  `handby agent start`        {"terminal": "<name>", "started": {"session", "bypass"}}
  agent-note.json      `handby recovery note`      what Claude Code's SessionStart hook said, + $HC_TERMINAL_ID
  agent-recovery.json  the relay                   name, address, cwd, kind, session, transcript, bypass, labels, core
The relay resumes `claude --resume <uuid>` (+ --dangerously-skip-permissions only if Handby started that session
with it) once per herdr-core instance. Every token it types or runs is a literal or the uuid regex.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from relay.naming import APP_SLUG
from relay.tls import write_private

log = logging.getLogger("recovery")

TERMINAL_FILE, NOTE_FILE, RECORD_FILE = "agent-terminal.json", "agent-note.json", "agent-recovery.json"
AGENT_NAME = f"{APP_SLUG}-agent"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")  # \Z: no trailing \n (F3)
NAME_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}\Z")  # names, addresses, labels: no leading '-'
BYPASS = "--dangerously-skip-permissions"
SHELLS = {"powershell", "pwsh", "cmd", "bash", "zsh", "sh", "fish", "dash", "nu"}
SOURCES = {"startup", "resume", "clear", "compact"}
KINDS = {"claude", "other"}
HC_TIMEOUT_S = 15
CORE_FIRST_WAIT_S, CORE_WAIT_S, CONFIRM_S, SAME_CORE_MS = 30, 120, 60, 60_000
REFRESH_EVERY_S = 60

SAY = {
    "resumed": "The computer restarted. I brought your agent back where it left off. It's waiting for you.",
    "opened": "The computer restarted. I opened your agent's terminal again, but I can't continue that kind of agent.",
    "skipped_stop": "The computer restarted. Stop was on, so I did not bring your agent back.",
    "failed": "The computer restarted and I couldn't bring your agent back: {reason}. Open Herdr to start it.",
}


def say_text(res: dict) -> str | None:
    t = SAY.get(res.get("result", ""))
    return t.format(reason=res.get("reason", "")) if t else None


# ---------- files ----------

def read_json(p: Path) -> dict | None:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def write_json(p: Path, d: dict) -> None:
    write_private(Path(p), json.dumps(d, indent=1).encode("utf-8"))


def owned(cfg) -> bool:
    """e2: the terminal file is Handby's own (written by `agent start`), not a boss kit's session.json."""
    tf = cfg.agent.terminal_file
    try:
        return bool(tf) and Path(tf).resolve() == (Path(cfg.home) / TERMINAL_FILE).resolve()
    except OSError:
        return False


def enabled(cfg) -> bool:
    return cfg.agent.adapter == "herdr" and bool(getattr(cfg, "agent_recovery", False)) and owned(cfg)


def same_path(a, b) -> bool:
    try:
        x, y = str(Path(a).resolve()), str(Path(b).resolve())
    except (OSError, TypeError, ValueError):
        return False
    return x.lower() == y.lower() if os.name == "nt" else x == y


def _projects() -> Path:
    return Path.home() / ".claude" / "projects"


def transcript_ok(path, session: str, projects: Path | None = None) -> bool:
    """e6: the hook's transcript_path, only if it sits under ~/.claude/projects and is <session>.jsonl."""
    if not isinstance(path, str) or not UUID_RE.match(session or ""):
        return False
    try:
        p, root = Path(path).resolve(), (projects or _projects()).resolve()
    except (OSError, ValueError):
        return False
    return p.name == f"{session}.jsonl" and root in p.parents


# ---------- the hook note ----------

def _gap(prev: dict, session: str, transcript) -> bool:
    """SEC-REVIEW r2 R1: True when a session we have no note for may have run since `prev` (its hook timed out, failed,
    or hooks were off): a transcript in the same project folder, not the previous or the new session's, created after
    the previous note. Then the chain is unknown and the flag is not carried (fails closed). Costs: another `claude`
    started in the same folder after that note also counts; a session that never wrote its transcript is not seen."""
    try:
        ms = int(prev.get("ms"))
        folder = Path(str(transcript)).parent if transcript else None
        if folder is None or not folder.is_dir():
            return False
        for f in folder.glob("*.jsonl"):
            if f.stem in (session, prev.get("session")):
                continue
            st = f.stat()
            born = getattr(st, "st_birthtime", None) or (st.st_ctime if os.name == "nt" else st.st_mtime)
            if born * 1000 > ms:
                return True
        return False
    except (TypeError, ValueError, OSError):
        return True  # can't tell: unknown chain


def make_note(hook_input: dict, terminal: str | None, now_ms: int, prev: dict | None = None) -> dict | None:
    """`handby recovery note`: the SessionStart hook's stdin -> the note (None = not from an hc terminal).
    F1: `origin` = the session that started this chain in this terminal. startup -> itself; clear/compact ->
    the previous note's origin (same terminal), else None (unknown); resume of the previous note's session ->
    its origin, else itself. One note file, last writer wins: the chain is what survives between refreshes."""
    if not terminal or not isinstance(hook_input, dict):
        return None
    terminal = str(terminal)[:64]
    session, source = str(hook_input.get("session_id", ""))[:64], str(hook_input.get("source", ""))[:16]
    same = isinstance(prev, dict) and prev.get("terminal") == terminal
    if source in ("clear", "compact"):
        origin = prev.get("origin") if same and not _gap(prev, session, hook_input.get("transcript_path")) else None
    elif source == "resume" and same and prev.get("session") == session:
        origin = prev.get("origin")
    else:
        origin = session
    return {"terminal": terminal, "session": session, "origin": origin if isinstance(origin, str) else None,
            "transcript": str(hook_input.get("transcript_path", ""))[:1000], "source": source,
            "cwd": str(hook_input.get("cwd", ""))[:1000], "ms": now_ms}


def merge_note(rec: dict, note: dict | None, projects: Path | None = None) -> dict:
    """e4 + e10: a valid note from the recorded terminal updates the session. The bypass flag survives a session
    change only when the note's chain started at `root`, the session Handby itself started with the flag (F1)."""
    if not note or not rec.get("address") or note.get("terminal") != rec["address"]:
        return rec
    s = note.get("session")
    if not isinstance(s, str) or not UUID_RE.match(s) or note.get("source") not in SOURCES:
        return rec
    if not transcript_ok(note.get("transcript"), s, projects):
        return rec
    out = dict(rec, transcript=note["transcript"], note_ms=note.get("ms", 0))
    if s != rec.get("session"):
        out["session"] = s
        root = rec.get("root")
        out["bypass"] = rec.get("bypass") is True and isinstance(root, str) and note.get("origin") == root
    return out


# ---------- the core instance (e17) ----------

def core_key(status: dict | None, now_ms: int) -> dict | None:
    try:
        return {"pid": int(status["pid"]), "start_ms": now_ms - int(status["uptime_ms"])}
    except (TypeError, KeyError, ValueError):
        return None


def same_core(a, b) -> bool:
    return bool(a and b) and a.get("pid") == b.get("pid") and abs(a.get("start_ms", 0) - b.get("start_ms", 0)) < SAME_CORE_MS


# ---------- the plan (pure) ----------

def good_name(v) -> bool:
    return isinstance(v, str) and bool(NAME_RE.match(v))


def valid(rec: dict, cwd) -> str | None:
    """None = fine, else why not (a planted or broken record never starts anything)."""
    if not good_name(rec.get("name")):
        return "bad name"
    if rec.get("address") is not None and not good_name(rec["address"]):
        return "bad address"
    if rec.get("kind") not in KINDS:
        return "bad kind"
    if rec.get("kind") == "claude" and not UUID_RE.match(str(rec.get("session", ""))):
        return "bad session"
    if type(rec.get("bypass", False)) is not bool:
        return "bad bypass"
    labels = rec.get("labels") or {}
    if not isinstance(labels, dict) or not all(k in ("space", "tab") and isinstance(v, str) and NAME_RE.match(v)
                                               for k, v in labels.items()):
        return "bad labels"
    if not isinstance(rec.get("cwd"), str) or not Path(rec["cwd"]).is_absolute() or not same_path(rec["cwd"], cwd):
        return "foreign folder"  # e12, F4
    return None


def resume_tokens(rec: dict) -> list[str]:
    """Literals + the uuid only (e11). The flag only when Handby knows that session had it (e10, Q2)."""
    return ["--resume", rec["session"]] + ([BYPASS] if rec.get("bypass") is True else [])


def _is_shell(fg: dict | None) -> bool:
    name = str((fg or {}).get("name", "")).lower().lstrip("-")
    return name.removesuffix(".exe") in SHELLS


def plan_recovery(rec: dict | None, cwd, core: dict | None, term: dict | None, paused: bool,
                  projects: Path | None = None) -> tuple[str, str]:
    """-> (action, detail). action: none | skip | fail | send | run | run_shell. detail: result reason / text."""
    if not rec:
        return "none", "nothing recorded"
    if same_core(rec.get("core"), core):
        return "none", "same core"
    if paused:
        return "skip", "skipped_stop"
    bad = valid(rec, cwd)
    if bad:
        return "fail", f"the saved agent details are not valid ({bad})"
    if not Path(cwd).is_dir():  # F4: agent.cwd from here on, never the record's spelling
        return "fail", "its folder is gone"
    claude = rec["kind"] == "claude"
    if claude and not (transcript_ok(rec.get("transcript"), rec["session"], projects)
                       and Path(rec["transcript"]).is_file()):
        return "fail", "the old session is gone"  # Q3: report and stop, never a silent fresh session
    if term and term.get("state") == "live":
        if (term.get("status") or {}).get("app"):
            return "skip", "skipped_live"
        if not _is_shell(term.get("foreground")):
            return "skip", "skipped_busy"
        if not same_path(term.get("cwd"), cwd):
            return "fail", "its folder changed"
        return ("send", " ".join(["claude", *resume_tokens(rec)])) if claude else ("skip", "opened")
    return ("run", "claude") if claude else ("run_shell", "")


# ---------- running it ----------

class Recovery:
    def __init__(self, cfg, hc: list[str] | None = None, projects: Path | None = None, clock=time.time,
                 sleep=time.sleep, which=shutil.which):
        self.cfg, self.hc = cfg, list(hc or ["hc"])
        self.home = Path(cfg.home)
        self.projects, self.clock, self.sleep, self.which = projects, clock, sleep, which
        self._refreshed = 0.0

    def _ms(self) -> int:
        return int(self.clock() * 1000)

    def _hc(self, *args: str) -> tuple[int, str, str]:
        try:
            r = subprocess.run([*self.hc, *args], capture_output=True, timeout=HC_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("hc %s failed: %s", args[0], e)
            return -1, "", str(e)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def _hc_json(self, *args: str) -> dict | None:
        rc, out, _ = self._hc(*args, "--json")
        try:
            d = json.loads(out) if rc == 0 else None
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    def core(self) -> dict | None:
        return core_key(self._hc_json("server", "status"), self._ms())

    def term(self, name: str) -> dict | None:
        return self._hc_json("get", name)

    # --- the record ---

    def load(self) -> dict | None:
        rec = read_json(self.home / RECORD_FILE)
        if rec is None:  # first start after `agent start`: seed it from the terminal file
            tf = read_json(self.home / TERMINAL_FILE) or {}
            st = tf.get("started") if isinstance(tf.get("started"), dict) else {}
            if not tf.get("terminal"):
                return None
            bypass = st.get("bypass") is True
            rec = {"v": 1, "name": tf["terminal"], "cwd": str(self.cfg.agent.cwd), "kind": "claude",
                   "session": st.get("session"), "bypass": bypass, "root": st.get("session") if bypass else None}
        return merge_note(rec, read_json(self.home / NOTE_FILE), self.projects)

    def save(self, rec: dict) -> None:
        if rec != read_json(self.home / RECORD_FILE):
            write_json(self.home / RECORD_FILE, rec)

    def refresh(self, force: bool = False) -> None:
        """e3: on a delivered utterance (at most once a minute) and after a recovery. Learns the live terminal."""
        now = self.clock()
        if not force and now - self._refreshed < REFRESH_EVERY_S:
            return
        self._refreshed = now
        rec = self.load()
        if not rec or not good_name(rec.get("name")):  # F5: never an unchecked token to hc
            return
        t = self.term(rec["name"])
        app = (t or {}).get("status") and t["status"].get("app")
        if t and t.get("state") == "live" and app:  # an agent runs there now: learn where
            labels = {k: t["labels"][f"herdr.{k}"] for k in ("space", "tab")
                      if isinstance((t.get("labels") or {}).get(f"herdr.{k}"), str)}
            rec = merge_note(dict(rec, address=t.get("address"), cwd=t.get("cwd") or rec["cwd"],
                                  kind="claude" if app == "claude-code" else "other",
                                  labels=labels, core=self.core() or rec.get("core")),
                             read_json(self.home / NOTE_FILE), self.projects)
        self.save(rec)

    # --- the core ---

    def wait_core(self) -> dict | None:
        start = self.clock()
        started = False
        while True:
            k = self.core()
            if k:
                return k
            waited = self.clock() - start
            if waited >= CORE_WAIT_S:
                return None
            if waited >= CORE_FIRST_WAIT_S and not started:
                started = True
                self.start_core()
            self.sleep(2)

    def start_core(self) -> None:
        """e22/e23: start Herdr the way the user would; never the core from launchd's frozen environment."""
        try:
            if sys.platform == "darwin":
                if subprocess.run(["open", "-a", "Herdr"], capture_output=True, timeout=HC_TIMEOUT_S).returncode:
                    subprocess.run([os.environ.get("SHELL", "/bin/zsh"), "-lc", "hc server start"],
                                   capture_output=True, timeout=HC_TIMEOUT_S)
            elif os.name == "nt":
                exe = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "herdr-app" / "herdr-app.exe"
                running = b"herdr-app.exe" in subprocess.run(
                    ["tasklist", "/FI", "IMAGENAME eq herdr-app.exe", "/NH"], capture_output=True,
                    timeout=HC_TIMEOUT_S).stdout.lower()
                if exe.is_file() and not running:
                    subprocess.Popen([str(exe)], creationflags=subprocess.DETACHED_PROCESS
                                     | subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("could not start Herdr: %s", e)

    # --- the whole thing ---

    def run(self, stopped) -> dict:
        """-> {"result": resumed|opened|skipped_stop|skipped_live|skipped_busy|failed|none, "reason", "kind",
        "terminal"}. Blocking (hc calls and waits): the relay runs it in a thread. `stopped`: a callable read
        live (F2: Stop pressed during the core wait counts); a bool is accepted for old callers."""
        if not callable(stopped):
            stopped = (lambda v: lambda: v)(bool(stopped))
        self._at = (None, None)
        try:
            return self._run(stopped)
        except Exception:  # F6: whatever happens, it ends audited, noticed and with the core saved
            log.exception("agent recovery failed")
            rec, core = self._at
            return self._done(rec or {}, core, "failed", "internal error")

    def _run(self, stopped) -> dict:
        rec = self.load()
        if not rec:
            return {"result": "none", "reason": "nothing recorded"}
        self._at = (rec, None)
        core = self.wait_core()
        if core is None:
            return self._done(rec, None, "failed", "Herdr didn't start")
        self._at = (rec, core)
        t = self.term(rec["name"]) if good_name(rec.get("name")) else None
        action, detail = plan_recovery(rec, self.cfg.agent.cwd, core, t, stopped(), self.projects)
        if action == "none":
            return {"result": "none", "reason": detail}
        if action == "skip":
            return self._done(rec, core, detail, "")
        if action == "fail":
            return self._done(rec, core, "failed", detail)
        if stopped():  # F2: the last look at Stop sits right next to the action
            return self._done(rec, core, "skipped_stop", "")
        since = self._ms()
        expect = (t or {}).get("address") or rec.get("address")
        if action == "send":
            rc, _, err = self._hc("send", rec["name"], detail)
        else:
            argv = ["run", "--bg", "--keep", "--no-parent", "--name", rec["name"], "--cwd", str(self.cfg.agent.cwd)]
            for k, v in sorted((rec.get("labels") or {}).items()):
                argv += ["--label", f"herdr.{k}={v}"]
            if action == "run":
                exe = self.which("claude")
                if not exe:
                    return self._done(rec, core, "failed", "Claude Code is not installed on this computer")
                argv += ["--", exe, *resume_tokens(rec)]
            rc, out, err = self._hc(*argv)
            try:
                expect = json.loads(out).get("address") if rc == 0 else expect
            except (ValueError, AttributeError):
                expect = None
            if rc != 0 and "name_taken" in err:
                return self._done(rec, core, "skipped_live", "")  # e19: someone opened it meanwhile
        if rc != 0:
            return self._done(rec, core, "failed", "Herdr would not open the terminal")
        if rec["kind"] != "claude":
            return self._done(rec, core, "opened", "")
        if self.confirm(rec, since, expect):
            return self._done(rec, core, "resumed", "")
        return self._done(rec, core, "failed", "Claude didn't start (is it installed and signed in?)")

    def confirm(self, rec: dict, since_ms: int, expect: str | None = None) -> bool:
        """e21: the hook's note for the same session (source resume) from the terminal just used (F6), else
        status.app as the fallback. A bad note is ignored, never raised."""
        end = self.clock() + CONFIRM_S
        while True:
            n = read_json(self.home / NOTE_FILE) or {}
            ms = n.get("ms")
            if (n.get("session") == rec["session"] and n.get("source") == "resume" and type(ms) is int
                    and ms >= since_ms and (expect is None or n.get("terminal") == expect)):
                return True
            if self.clock() >= end:
                t = self.term(rec["name"]) or {}
                return t.get("state") == "live" and (t.get("status") or {}).get("app") == "claude-code"
            self.sleep(2)

    def _done(self, rec: dict, core, result: str, reason: str) -> dict:
        if core:  # every outcome: a crash loop or an agent the user closed never reopens in this core
            try:
                if rec:  # resumed with the flag = Handby started that session with it: it is the new root (F1)
                    root = rec.get("session") if result == "resumed" and rec.get("bypass") is True else rec.get("root")
                    self.save(dict(rec, core=core, root=root))
                if result == "resumed":
                    self.refresh(force=True)
            except OSError as e:
                log.warning("recovery record not saved: %s", e)
        log.info("agent recovery: %s %s", result, reason)
        return {"result": result, "reason": reason, "kind": rec.get("kind", ""), "terminal": str(rec.get("name", ""))}


# ---------- the SessionStart hook in the agent folder (e5, e8) ----------

HOOK_MARK = '" recovery note'  # the end of hook_command(): "<home>/bin/<slug>(.cmd)" recovery note


def hook_command(home: Path) -> str:
    shim = Path(home) / "bin" / (f"{APP_SLUG}.cmd" if os.name == "nt" else APP_SLUG)
    return f'"{shim}" recovery note'


def _ours(h) -> bool:
    c = str(h.get("command", "")) if isinstance(h, dict) else ""
    return c.endswith(HOOK_MARK) and APP_SLUG in c


def install_hook(agent_cwd: Path, home: Path) -> Path:
    """Merge our SessionStart hook into <agent cwd>/.claude/settings.json (never overwrite the rest)."""
    f = Path(agent_cwd) / ".claude" / "settings.json"
    d = read_json(f) if f.exists() else {}
    if d is None:
        raise ValueError(f"{f} is not valid JSON; fix or remove it, then run this again")
    hooks = d.setdefault("hooks", {})
    groups = hooks.setdefault("SessionStart", []) if isinstance(hooks, dict) else None
    if not isinstance(groups, list) or not all(isinstance(g, dict) and isinstance(g.get("hooks", []), list)
                                               for g in groups):  # F7: an odd shape is refused, never rewritten
        raise ValueError(f"{f} has an unexpected \"hooks\" layout; add the hook by hand or fix the file")
    groups[:] = [g for g in groups if not any(_ours(h) for h in g.get("hooks", []))]
    groups.append({"hooks": [{"type": "command", "command": hook_command(home), "timeout": 10}]})
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    return f


def remove_hook(agent_cwd: Path) -> bool:
    f = Path(agent_cwd) / ".claude" / "settings.json"
    d = read_json(f)
    hooks = (d or {}).get("hooks")
    groups = hooks.get("SessionStart") if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return False
    keep = [g for g in groups if not (isinstance(g, dict) and isinstance(g.get("hooks"), list)
                                      and any(_ours(h) for h in g["hooks"]))]
    if keep == groups:
        return False
    if keep:
        d["hooks"]["SessionStart"] = keep
    else:
        del d["hooks"]["SessionStart"]
        if not d["hooks"]:
            del d["hooks"]
    f.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    return True
