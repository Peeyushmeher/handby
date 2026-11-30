"""A dialog (picker) in the agent's terminal, read out and answered by voice (O-0170 MF-1).

`hc send` refuses a terminal that is blocked on a dialog (error kind `blocked`). Before this module that
became "Boss is offline." and the utterance was lost. Now:
- the utterance is queued, the dialog is read off the screen (`hc read`) and spoken with its options;
- a question (AskUserQuestion) is answered by the next utterance, as KEYS only (arrows + enter, esc):
  free text is never typed into a dialog;
- a permission or trust prompt, or any other dialog, is never answered by a spoken "yes": it becomes a normal
  approval request (action `agent_permission`, unknown tier = a Face ID card unless the owner set a tier);
  with no approvals (BossVoice) it must be answered at the computer;
- queued utterances go out in order once the dialog closes. Every voice or approval answer is audited.
Self-contained (stdlib only) so BossVoice can carry the same file.
"""
import asyncio
import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("picker")

CURSOR = "❯"
POLL_S = 1.0
RETRY_S = 6  # an answer that didn't close the dialog this long: listen for another one
EXTRA = re.compile(r"^(type something|chat about this)\.?$", re.I)  # Claude Code's free-text rows: not spoken
NUMS = {"one": 1, "first": 1, "two": 2, "second": 2, "too": 2, "three": 3, "third": 3, "four": 4, "fourth": 4,
        "five": 5, "fifth": 5, "six": 6, "sixth": 6, "seven": 7, "seventh": 7, "eight": 8, "eighth": 8,
        "nine": 9, "ninth": 9}
FILLER = {"the", "option", "number", "pick", "choose", "select", "say", "please", "ok", "okay", "go", "with",
          "i", "want", "um", "uh", "let's", "lets", "it's", "its", "answer", "is", "that", "one"}
YES = {"yes", "yeah", "yep", "yup", "sure"}
NO = {"no", "nope", "nah"}
CANCEL = {"cancel", "never mind", "nevermind", "escape", "esc", "dismiss"}
SPOKEN = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


@dataclass
class Picker:
    question: str
    options: list[str]   # every row, in screen order (numbers stripped)
    cursor: int          # the row the ❯ is on
    kind: str = ""       # hc's status kind: question, permission, auth, or "" (it didn't say)
    msg: str = ""        # hc's status msg, e.g. "approve Bash: mkdir x"
    answered: float = 0.0  # time.monotonic() of our last answer (0 = none yet)
    body: str = ""       # the dialog's text above the rows (command, path, question): tells two prompts apart
    numbered: bool = False  # rows are exactly "1." .. "n.": the row indices can be trusted for approvals

    def same(self, other: "Picker | None") -> bool:
        return bool(other) and (self.question, self.options, self.msg, self.body, self.kind) == \
            (other.question, other.options, other.msg, other.body, other.kind)

    def approvable(self) -> bool:
        """A Face ID approval may answer it: a one-time Yes, and rows numbered 1..n (no stray line shifts them)."""
        return self.numbered and self.once_yes() is not None

    def speakable(self) -> list[int]:
        return [i for i, o in enumerate(self.options) if not EXTRA.match(o)]

    def keys(self, i: int) -> list[str]:
        d = i - self.cursor
        return ["down"] * d + ["up"] * -d + ["enter"]

    def once_yes(self) -> int | None:
        """The one-time "Yes" (never "always allow", "auto mode", "accept edits")."""
        for i, o in enumerate(self.options):
            low = o.lower()
            if low.startswith("yes") and not re.search(r"always|auto|accept edits|don't ask|all ", low):
                return i
        return None

    def text(self) -> str:
        rows = [f"{n}. {self.options[i]}" for n, i in enumerate(self.speakable(), 1)]
        return "\n".join([self.msg or self.question, "", *rows])


def parse(screen: str) -> Picker | None:
    """The last ❯ menu on a Claude Code screen: its question, rows and cursor. None = no menu found."""
    lines = [ln.rstrip() for ln in screen.splitlines()]
    for c in range(len(lines) - 1, -1, -1):
        ln = lines[c]
        if not ln.lstrip().startswith(CURSOR + " "):
            continue
        if 0 < c < len(lines) - 1 and all(lines[i].strip() and set(lines[i].strip()) <= set("─")
                                          for i in (c - 1, c + 1)):
            continue  # the input box between two rules, not a menu
        after = ln[ln.index(CURSOR) + 1:]
        col = len(ln) - len(after.lstrip())

        def indent(s: str) -> int:
            return len(s) - len(s.lstrip())

        def row(s: str) -> bool:
            return len(s) > col and s[col] != " " and s[:col].strip() in ("", CURSOR)

        def desc(s: str) -> bool:
            return bool(s.strip()) and indent(s) > col

        def sep(s: str) -> bool:
            return bool(s.strip()) and set(s.strip()) <= set("─╌")

        top = c
        while top > 0 and (row(lines[top - 1]) or desc(lines[top - 1])):
            top -= 1
        bot = c
        while bot + 1 < len(lines) and (row(lines[bot + 1]) or desc(lines[bot + 1]) or sep(lines[bot + 1])):
            bot += 1
        rows = [i for i in range(top, bot + 1) if row(lines[i])]
        if len(rows) < 2:
            continue
        opts = [re.sub(r"^\d+\.\s+", "", lines[i][col:].strip()) for i in rows]
        nums = [re.match(r"(\d+)\.\s", lines[i][col:].strip()) for i in rows]
        numbered = all(nums) and [int(m.group(1)) for m in nums] == list(range(1, len(rows) + 1))
        q = next((lines[i].strip() for i in range(top - 1, -1, -1) if lines[i].strip()), "")
        body = []
        for i in range(top - 1, max(top - 40, -1), -1):  # up to the dialog's top rule
            s = lines[i].strip()
            if s and set(s) <= set("─"):
                break
            if s:
                body.append(s)
        return Picker(q, opts, rows.index(c), body="\n".join(reversed(body)), numbered=numbered)
    return None


def choose(text: str, p: Picker) -> int | None:
    """An utterance -> the row it picks, -1 = cancel (esc), None = not an answer (queue it)."""
    s = re.sub(r"\[[^\]]*\]", " ", text).lower()  # drop [voice] / [text] tags
    words = re.findall(r"[a-z0-9']+", s)
    if not words or len(words) > 6 or "[image:" in text or "[file:" in text:
        return None
    phrase = " ".join(words)
    if phrase in CANCEL:
        return -1
    ok = p.speakable()
    nums = {int(w) if w.isdigit() else NUMS[w] for w in words if w.isdigit() or w in NUMS}
    if len(nums) > 1 and "one" in words:
        nums.discard(1)  # "the second one"
    rest = [w for w in words if w not in FILLER and w not in NUMS and not w.isdigit()]
    if len(nums) == 1 and not rest:
        n = nums.pop()
        return ok[n - 1] if 1 <= n <= len(ok) else None
    if not rest:
        return None
    if set(rest) <= YES or set(rest) <= NO:
        want = "yes" if set(rest) <= YES else "no"
        hits = [i for i in ok if re.match(rf"{want}\b", p.options[i], re.I)]
        return hits[0] if len(hits) == 1 else None
    hits = [i for i in ok if set(rest) <= set(re.findall(r"[a-z0-9']+", p.options[i].lower()))]
    return hits[0] if len(hits) == 1 else None


def options_line(p: Picker) -> str:
    ok = p.speakable()
    names = [f"{SPOKEN[n] if n < len(SPOKEN) else n + 1} for {p.options[i]}" for n, i in enumerate(ok)]
    return ("Say " + ", ".join(names[:-1]) + (", or " if len(names) > 1 else "") + names[-1] + ".") if names else ""


def _clean_q(p: Picker) -> str:
    m = re.sub(r"^answer:\s*", "", p.msg or "")
    m = re.sub(r"\s*\([^()]*·[^()]*\)\s*$", "", m)  # hc's "(Red · Green · Blue)" tail
    return m or p.question


class Gate:
    """Sends utterances into one hc terminal, and handles a dialog that blocks it. One per relay.

    hc: the hc command (["hc"] or a test double). terminal(): the terminal address, read fresh each call.
    speak(text, reply): the relay's speech. show(path, caption): the phone (optional). approvals: Handby's
    Approvals (optional; without it permission prompts are answered at the computer only)."""

    def __init__(self, hc: list[str], terminal: Callable[[], str | None],
                 speak: Callable[[str, bool], Awaitable[object]],
                 show: Callable[[Path, str], Awaitable[None]] | None = None,
                 approvals=None, home: Path | None = None):
        self.hc, self.terminal, self.speak, self.show = hc, terminal, speak, show
        self.approvals, self.home = approvals, home
        self.picker: Picker | None = None
        self.queue: list[str] = []
        self._watch: asyncio.Task | None = None
        self._ask: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    # --- hc ---
    def _hc_sync(self, *args: str) -> tuple[int, str, str]:
        try:
            r = subprocess.run([*self.hc, *args], shell=False, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("hc %s failed: %s", args[0], e)
            return -1, "", str(e)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    async def _hc(self, *args: str) -> tuple[int, str, str]:
        return await asyncio.to_thread(self._hc_sync, *args)

    @staticmethod
    def _kind(err: str) -> str:
        try:
            return str(json.loads(err.strip().splitlines()[-1])["error"]["kind"])
        except (ValueError, KeyError, TypeError, IndexError):
            return ""

    async def _status(self, t: str) -> dict | None:
        """{"state": live/finished, "status": blocked/idle/..., "kind", "msg"}; None = no such terminal."""
        rc, out, _ = await self._hc("get", t, "--json")
        if rc != 0:
            return None
        try:
            d = json.loads(out)
        except ValueError:
            return None
        st = d.get("status") or {}
        return {"state": d.get("state"), "status": st.get("state"), "kind": st.get("kind") or "",
                "msg": st.get("msg") or ""}

    async def _read(self, t: str, st: dict) -> Picker:
        rc, out, _ = await self._hc("read", t)
        p = parse(out) if rc == 0 else None
        p = p or Picker(st["msg"], [], 0)
        p.kind, p.msg = st["kind"], st["msg"]
        return p

    def _audit(self, event: str, **fields) -> None:
        log.info("%s %s", event, json.dumps(fields, ensure_ascii=False))
        if self.approvals is not None:
            self.approvals.audit.write(event, **fields)

    # --- the relay's calls ---
    async def deliver(self, text: str) -> bool:
        t = self.terminal()
        if not t:
            return False
        # One send at a time (boss-voice 7980e5c, 30 Nov): two overlapping calls let the 2nd queue behind the 1st and
        # return True; the 1st failed and popped only itself, so the 2nd (and every later one) sat in the queue unsent.
        async with self._lock:
            if self.picker is not None:
                return await self._during(t, text)
            if self.queue:  # the watcher is still flushing what waited behind a dialog: keep the order
                self.queue.append(text)
                return True
            self.queue.append(text)
            if await self._flush(t):
                return True
            self.queue = [q for q in self.queue if q is not text]  # not sent: the caller decides (offline/retry)
            return False

    async def stop(self) -> None:
        """Stop (kill switch): esc ends the turn and dismisses a dialog; what waited is dropped (the relay is paused)."""
        for task in (self._watch, self._ask):
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()
        self.picker, self.queue = None, []
        if t := self.terminal():
            await self._hc("keys", t, "esc")

    # --- internals ---
    async def _flush(self, t: str) -> bool:
        """Send the queue in order. False = the first send failed and the terminal is not blocked."""
        while self.queue and self.picker is None:
            rc, _, err = await self._hc("send", t, self.queue[0])
            if rc == 0:
                self.queue.pop(0)
                continue
            kind = self._kind(err)
            if kind == "blocked":
                await self._open(t)
                return True
            log.warning("hc send failed (exit %s, %s): %s", rc, kind or "?", err.strip()[-300:])
            return False
        return True

    async def _open(self, t: str) -> None:
        st = await self._status(t) or {"kind": "", "msg": ""}
        self.picker = p = await self._read(t, st)
        log.info("dialog open: kind=%s rows=%d", p.kind or "?", len(p.options))
        await self._announce(p)
        if p.kind != "question" or not p.speakable():
            self._ask = asyncio.create_task(self._approve(t, p))
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._watcher(t))

    async def _announce(self, p: Picker, again: bool = False) -> None:
        if p.kind == "question" and p.speakable():
            head = "It's still asking: " if again else "It's asking: "
            tail = " I'll pass on what you said after." if again else ""
            await self.speak(f"{head}{_clean_q(p)} {options_line(p)}{tail}", True)
        elif self.approvals is not None and p.approvable():
            if not again:
                await self.speak(f"It's asking permission: {_clean_q(p)}. I sent it to your phone to approve.", True)
            else:
                await self.speak("It's still waiting for that permission. I'll pass on what you said after.", True)
        else:
            await self.speak(f"It's waiting on a question at the computer: {_clean_q(p)}. "
                             "Please answer it there. I'll pass on what you said after.", True)
        if not again and self.show and self.home is not None and p.options:
            d = self.home / "replies"
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"dialog-{time.strftime('%Y%m%d-%H%M%S')}.txt"
            f.write_text(p.text() + "\n", encoding="utf-8")
            await self.show(f, "The agent is asking")

    async def _during(self, t: str, text: str) -> bool:
        p = self.picker
        i = choose(text, p) if p.kind == "question" and not p.answered else None
        if i is None:
            self.queue.append(text)
            await self._announce(p, again=True)
            return True
        now = await self._fresh(t, p)
        if now is None:  # it changed since we read it (answered at the PC, a new prompt): never press into that
            self.queue.append(text)
            return True
        keys = ["esc"] if i < 0 else now.keys(i)
        rc, _, err = await self._hc("keys", t, *keys)
        p.answered = time.monotonic()
        self._audit("dialog_answered", by="voice", kind=p.kind, question=_clean_q(p)[:300],
                    option="cancel" if i < 0 else p.options[i][:200], keys=" ".join(keys), ok=rc == 0)
        if rc != 0:
            log.warning("hc keys failed: %s", err.strip()[-300:])
        return True

    async def _approve(self, t: str, p: Picker) -> None:
        """Permission / trust / unknown dialog: Handby's approval tiers decide, never a bare spoken yes."""
        yes = p.once_yes()
        if self.approvals is None or not p.approvable():
            self._audit("dialog_left_for_computer", kind=p.kind, question=_clean_q(p)[:300])
            return
        r = await self.approvals.request("agent_permission", {"dialog": _clean_q(p)[:500], "kind": p.kind or "?"},
                                         f"The agent asks: {_clean_q(p)}")
        if self.picker is not p:
            return  # answered at the computer, or Stop
        now = await self._fresh(t, p)
        if now is None or self.picker is not p:
            self._audit("dialog_changed_not_answered", kind=p.kind, question=_clean_q(p)[:300],
                        decision=r.get("decision"), approval_id=r.get("id", ""))
            return  # the approval was for a dialog that is no longer on screen: the watcher handles the new one
        approved = r.get("decision") == "approved"
        i = yes if approved else None
        keys = now.keys(i) if i is not None else ["esc"]  # a denial is always esc, never a row we counted to
        rc, _, _ = await self._hc("keys", t, *keys)
        p.answered = time.monotonic()
        self._audit("dialog_answered", by=f"approval:{r.get('by', '')}", decision=r.get("decision"), kind=p.kind,
                    question=_clean_q(p)[:300], option=p.options[i][:200] if i is not None else "esc",
                    keys=" ".join(keys), ok=rc == 0, approval_id=r.get("id", ""))
        if not approved:
            await self.speak("Not approved, so I told it no.", True)

    async def _fresh(self, t: str, p: Picker) -> Picker | None:
        """Re-read the screen just before pressing keys: the same dialog (kind, rows, body) still up, or None.
        ponytail: a few ms race remain between this read and the keys; hc has no compare-and-press."""
        st = await self._status(t)
        if not st or st["state"] != "live" or st["status"] != "blocked":
            return None
        now = await self._read(t, st)
        return now if now.same(p) else None

    async def _watcher(self, t: str) -> None:
        """While a dialog is open: notice it closing (or changing), then send what waited, in order."""
        while self.picker is not None:
            await asyncio.sleep(POLL_S)
            st = await self._status(t)
            p = self.picker
            if p is None:
                return
            if st is None or st["state"] != "live":
                log.warning("terminal %s gone while a dialog was open; %d utterance(s) not sent", t, len(self.queue))
                self.picker, self.queue = None, []
                return
            if st["status"] == "blocked":
                now = await self._read(t, st)
                if not now.same(p):  # the next question, or a new prompt
                    self.picker = None
                    if self._ask and not self._ask.done():
                        self._ask.cancel()
                    self.picker = now
                    await self._announce(now)
                    if now.kind != "question" or not now.speakable():
                        self._ask = asyncio.create_task(self._approve(t, now))
                elif p.answered and time.monotonic() - p.answered > RETRY_S and p.kind == "question":
                    p.answered = 0.0  # the keys didn't take: listen again
                continue
            self.picker = None
            log.info("dialog closed; sending %d waiting utterance(s)", len(self.queue))
            if not await self._flush(t):
                self.queue = []
                return
            if self.picker is None:
                return
