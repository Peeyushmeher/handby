"""O-0145 teach it once (docs/roadmap.md "Teach it once"; research O-0101: recorders exist, asking why does not).

Watch: `handby learn start "payment sheet"` (or "watch me do...", or Teach on the phone). Every few seconds the
relay keeps a screenshot when the screen changed, with the front window's title, plus everything the user says
(to the recording only, not to the agent mid-task). "pause" / "resume" / "I'm done" by voice.
Frames showing a password field (macOS Accessibility / Windows UI Automation say the focused field is secure) or
a sign-in / checkout / card / password-manager window are SKIPPED, not kept (no image library here to blur them).
The phone's status line says "Recording: <task>" the whole time; a Mac also shows a notification at start/stop.

Understand: on stop, <home>/skills/<slug>/ holds demo-N/frames, demo-N/timeline.jsonl and a SKILL.md skeleton,
and the agent gets one [learn] message: write intent-level steps, then ask the why-questions one at a time by
voice (where data comes from, who the names are, what formulas mean, what changes each time), save the answers.
Redo: "do the payment sheet" -> the agent follows SKILL.md and stops to ask when something differs (voice rules).

Everything stays on this computer (owner-only files); `handby learn forget <skill>` deletes a skill and its frames.
Limit (said plainly in the panel): when the agent looks at a frame, that image goes to its AI provider like any
screenshot it reads; that is why sensitive frames are skipped, and why "pause" exists.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

INTERVAL_S, MAX_S, MAX_FRAMES = 2.0, 30 * 60, 900
MAX_W = 1600  # frames are scaled to this width and saved as JPEG: a full multi-screen PNG was 9 MB a frame
# O-0138 S10: widened with the reviewer's misses (orders, banks, accounts, wallets, billing, PINs, mail)
SENSITIVE = re.compile(r"password|passcode|passkey|sign[ -]?in|log[ -]?in|keychain|1password|bitwarden|lastpass|"
                       r"dashlane|credential|checkout|payment|credit card|card details|cvv|online banking|"
                       r"\bbank\b|banking|place your order|your order|order summary|accounts? summary|your account|"
                       r"wallet|billing|\bpin\b|paypal|venmo|interac|\bmail\b|gmail|outlook|inbox|"
                       # O-0138 final B7: the final review's misses
                       r"bank|easyweb|chase\.com|wealthsimple|questrade|mychart|patient|health record|apple id|"
                       r"icloud|messages|whatsapp|signal|telegram|messenger|terminal|powershell|command prompt|"
                       r"\.env\b|\.ssh|private key", re.I)
PAUSE = {"pause", "pause recording", "stop recording for a sec", "dont record this", "skip this"}
RESUME = {"resume", "resume recording", "carry on", "start recording again", "go on"}
DONE = {"im done", "i am done", "done", "stop watching", "thats it", "finished", "stop recording"}
SLUG = re.compile(r"^[a-z0-9-]{1,40}$")


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:40]
    if not s:
        raise ValueError("give the task a name, like: payment sheet")
    return s


def _norm(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]", " ", str(text).lower()).replace("'", "")
    return " ".join(re.sub(r"[^a-z ]", " ", text).split())


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=15, check=True).stdout


# ---------- the screen, natively ----------

class MacScreen:
    FRONT = """tell application "System Events"
set p to first application process whose frontmost is true
set a to name of p
set w to ""
try
set w to name of front window of p
end try
set s to "false"
try
set f to value of attribute "AXFocusedUIElement" of p
if subrole of f is "AXSecureTextField" then set s to "true"
end try
end tell
return a & tab & w & tab & s"""

    def __init__(self, runner: Callable[[list[str]], str] = _run):
        self.runner = runner

    def capture(self, path: str) -> None:
        self.runner(["screencapture", "-x", "-t", "jpg", path])
        self.runner(["sips", "-Z", str(MAX_W), path])

    def front(self) -> tuple[str, bool]:
        app, win, secure = (self.runner(["osascript", "-e", self.FRONT]).rstrip("\n").split("\t") + ["", "", ""])[:3]
        return " - ".join(x for x in (app, win) if x), secure.strip() == "true"

    def notify(self, text: str) -> None:
        try:
            self.runner(["osascript", "-e", "on run argv", "-e",
                         'display notification (item 1 of argv) with title "Recording"', "-e", "end run", text])
        except Exception:
            pass


class WinScreen:
    """One PowerShell process for the whole recording (not one per frame): stdin 'shot <path>' / 'front'."""
    SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms,System.Drawing,UIAutomationClient
Add-Type @"
using System; using System.Runtime.InteropServices; using System.Text;
public class HbWin { [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
 [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
 [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
 [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n); }
"@
while (($l = [Console]::In.ReadLine()) -ne $null) {
 if ($l.StartsWith('shot ')) {
  $p = $l.Substring(5); $r = New-Object HbWin+RECT; [void][HbWin]::GetWindowRect([HbWin]::GetForegroundWindow(), [ref]$r)
  $b = New-Object System.Drawing.Rectangle $r.Left, $r.Top, ([Math]::Max(1, $r.Right - $r.Left)), ([Math]::Max(1, $r.Bottom - $r.Top))
  $bm = New-Object System.Drawing.Bitmap $b.Width, $b.Height; $g = [System.Drawing.Graphics]::FromImage($bm)
  $g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bm.Size)
  $w = [Math]::Min(MAXW, $b.Width); $h = [int]($b.Height * $w / $b.Width)
  $sm = New-Object System.Drawing.Bitmap $w, $h; $g2 = [System.Drawing.Graphics]::FromImage($sm)
  $g2.InterpolationMode = 'HighQualityBicubic'; $g2.DrawImage($bm, 0, 0, $w, $h)
  $sm.Save($p, [System.Drawing.Imaging.ImageFormat]::Jpeg)
  $g.Dispose(); $bm.Dispose(); $g2.Dispose(); $sm.Dispose(); [Console]::Out.WriteLine('ok')
 } elseif ($l -eq 'front') {
  $sb = New-Object System.Text.StringBuilder 512; [void][HbWin]::GetWindowText([HbWin]::GetForegroundWindow(), $sb, 512)
  $s = 'false'; try { if ([System.Windows.Automation.AutomationElement]::FocusedElement.Current.IsPassword) { $s = 'true' } } catch {}
  [Console]::Out.WriteLine($sb.ToString() + "`t" + $s)
 }
 [Console]::Out.Flush()
}"""

    def __init__(self):
        enc = base64.b64encode(self.SCRIPT.replace("MAXW", str(MAX_W)).encode("utf-16-le")).decode()
        self.p = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, encoding="utf-8")

    def _ask(self, line: str) -> str:
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return self.p.stdout.readline().rstrip("\r\n")

    def capture(self, path: str) -> None:
        if self._ask(f"shot {path}") != "ok":
            raise RuntimeError("screenshot failed")

    def front(self) -> tuple[str, bool]:
        title, _, secure = self._ask("front").partition("\t")
        return title, secure == "true"

    def notify(self, text: str) -> None:
        pass  # ponytail: the phone status + the panel banner are the indicator on Windows

    def close(self) -> None:
        if self.p.poll() is None:
            self.p.kill()


def native_screen():
    return MacScreen() if sys.platform == "darwin" else WinScreen() if sys.platform == "win32" else None


# ---------- watching ----------

class Learner:
    def __init__(self, home: Path, screen, deliver: Callable[[str], Awaitable[object]],
                 show_status: Callable[[str], Awaitable[object]], user: str = "the user",
                 interval: float = 0.0, screen_factory=None):
        """interval > 0: a background loop takes frames (the relay); 0: call tick() yourself (tests)."""
        self.dir, self.screen, self.deliver, self.show_status = Path(home) / "skills", screen, deliver, show_status
        self.user, self.interval, self.screen_factory = user, interval, screen_factory
        self.max_s, self.max_frames = MAX_S, MAX_FRAMES
        self.active: dict | None = None
        self._loop: asyncio.Task | None = None

    # --- start / stop ---
    async def start(self, name: str, only: str = "") -> dict:
        """only: record frames only while a window whose title has this (e.g. "Excel") is in front (O-0138 B7)."""
        if self.active:
            raise ValueError(f"already recording {self.active['name']}: say I'm done first")
        sk = slug(name)
        root = self.dir / sk
        n = 1 + sum(1 for d in root.glob("demo-*") if d.is_dir()) if root.exists() else 1
        demo = root / f"demo-{n}"
        (demo / "frames").mkdir(parents=True, exist_ok=True)
        meta = root / "meta.json"
        m = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {"name": str(name)[:80],
                                                                                 "created": int(time.time())}
        meta.write_text(json.dumps({**m, "demos": n}) + "\n", encoding="utf-8")
        if self.screen is None and self.screen_factory:
            self.screen = self.screen_factory()
        self.active = {"name": m["name"], "skill": sk, "demo": demo, "n": n, "started": time.time(), "frames": 0,
                       "skipped": 0, "last": "", "paused": False, "only": str(only).strip().lower()[:60]}
        await self.show_status(f"Recording: {m['name']}")
        getattr(self.screen, "notify", lambda t: None)(f"{m['name']}: recording the screen until you say done")
        if self.interval > 0:
            self._loop = asyncio.create_task(self._run())
        return {"skill": sk, "demo": n}

    async def _run(self) -> None:
        try:
            while self.active:
                await self.tick()
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            pass

    def _log(self, row: dict) -> None:
        with open(self.active["demo"] / "timeline.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(time.time() - self.active["started"], 1), **row}) + "\n")

    async def tick(self) -> None:
        a = self.active
        if not a or a["paused"]:
            return
        if time.time() - a["started"] > self.max_s:
            await self.stop("time limit")
            return
        title, secure = await asyncio.to_thread(self.screen.front)
        if a.get("only") and a["only"] not in title.lower():  # O-0138 final B7: only the app the user named
            a["skipped"] += 1
            self._log({"kind": "skipped", "why": "another app"})
            return
        if secure or SENSITIVE.search(title):
            a["skipped"] += 1
            self._log({"kind": "skipped", "why": "password or card screen"})
            return
        path = a["demo"] / "frames" / f"{a['frames'] + 1:04d}.jpg"
        await asyncio.to_thread(self.screen.capture, str(path))
        title2, secure2 = await asyncio.to_thread(self.screen.front)  # O-0138 S10: it may have changed meanwhile
        if secure2 or SENSITIVE.search(title2) or title2 != title:
            path.unlink(missing_ok=True)
            a["skipped"] += 1
            self._log({"kind": "skipped", "why": "the screen changed while capturing"})
            return
        h = hashlib.sha256(path.read_bytes()).hexdigest()
        if h == a["last"]:
            path.unlink()
            return
        a["last"], a["frames"] = h, a["frames"] + 1
        self._log({"kind": "frame", "file": f"frames/{path.name}", "app": title})
        if a["frames"] >= self.max_frames:
            await self.stop("frame limit")

    async def heard(self, text: str) -> bool:
        """True = the recording took it (narration or a pause/resume/done word); False = not recording."""
        if not self.active:
            return False
        said = _norm(text)
        if said in PAUSE:
            self.active["paused"] = True
            self._log({"kind": "paused"})
            await self.show_status(f"Paused: {self.active['name']}")
        elif said in RESUME:
            self.active["paused"] = False
            self._log({"kind": "resumed"})
            await self.show_status(f"Recording: {self.active['name']}")
        elif said in DONE:
            await self.stop()
        elif said:
            self._log({"kind": "said", "text": str(text).strip()[:1000]})
        return True

    async def stop(self, why: str = "", hand_off: bool = True) -> dict:
        """hand_off=False (the kill switch): stop recording, keep the files, don't wake the agent."""
        a = self.active
        if not a:
            raise ValueError("not recording anything")
        self.active = None
        if self._loop and self._loop is not asyncio.current_task():
            self._loop.cancel()
        root = a["demo"].parent
        skill = root / "SKILL.md"
        if not skill.exists():
            skill.write_text(skeleton(a["name"]), encoding="utf-8")
        await self.show_status("")
        getattr(self.screen, "notify", lambda t: None)(f"{a['name']}: recording stopped")
        if hand_off:
            await self.deliver(learn_message(self.user, a["name"], root, a["demo"], a["n"], why))
        return {"skill": a["skill"], "demo": a["n"], "frames": a["frames"], "skipped": a["skipped"]}

    # --- manage ---
    def list(self) -> list[dict]:
        out = []
        for d in sorted(p for p in self.dir.glob("*") if p.is_dir()) if self.dir.exists() else []:
            try:
                m = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"skill": d.name, "name": m.get("name", d.name), "demos": m.get("demos", 0)})
        return out

    def _skill(self, sk: str) -> Path:
        if not SLUG.match(str(sk)) or not (self.dir / sk).is_dir():
            raise ValueError(f"no skill called {sk!r}")
        return self.dir / sk

    def show(self, sk: str) -> str:
        return (self._skill(sk) / "SKILL.md").read_text(encoding="utf-8")

    def forget(self, sk: str) -> None:
        d = self._skill(sk)
        if self.active and self.active["skill"] == sk:
            raise ValueError("it is recording that now: say I'm done first")
        shutil.rmtree(d)

    def view(self) -> dict:
        a = self.active
        return {"recording": a["name"] if a else "", "paused": bool(a and a["paused"]), "skills": self.list()}


def skeleton(name: str) -> str:
    return f"""# {name}

Learned by watching (`handby learn`). Demos and frames: the demo-N folders next to this file.

## Steps
(to write: what to do, as intent, not clicks)

## Where the data comes from

## Who the names are

## Formulas

## What changes each time

## Checks before finishing
"""


def learn_message(user: str, name: str, root: Path, demo: Path, n: int, why: str = "") -> str:
    again = (f" This was demo-{n}: they showed it again, so update the steps and answers with what is new."
             if n > 1 else "")
    stopped = f" (It stopped at the {why}.)" if why else ""
    return (f"[learn] I watched {user} do \"{name}\".{stopped}{again} Skill folder: {root}. The frames are in "
            f"{demo / 'frames'}; {demo / 'timeline.jsonl'} has what they said and which window was in front, in "
            "order ('skipped' lines are password or card screens that were not recorded). Now: "
            f"1) Look through the frames with the narration and write the Steps in {root / 'SKILL.md'} as intent, "
            "not clicks (what and why, so it still works when the screen moves). "
            f"2) Then ask {user} the why-questions one at a time, by voice, and wait for each answer: where each "
            "piece of data comes from, who each name is, what each formula or total means (say your guess, e.g. "
            "'is the total days times rate plus commission?'), what changes each time (week to week), and how to "
            "check the result is right. Save every answer in the matching section of SKILL.md. "
            "3) If something is still unclear, ask them to say 'watch again' and show it once more. "
            "Don't do the task yet. When they later ask for it, follow SKILL.md and stop and ask whenever "
            "something is different from what you learned.")


def cli(argv: list[str]) -> int:
    import argparse
    import urllib.error
    import urllib.request
    ap = argparse.ArgumentParser(prog="handby learn", description="teach a task once by doing it while it watches")
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("start", help="start watching")
    st.add_argument("name", nargs="+")
    st.add_argument("--app", default="", help="record only this app's windows, e.g. Excel (safer)")
    sub.add_parser("stop", help="stop watching and learn it")
    sub.add_parser("list", help="the tasks it has learned")
    sub.add_parser("show", help="what it learned").add_argument("skill")
    sub.add_parser("forget", help="delete a learned task and its recordings").add_argument("skill")
    a = ap.parse_args(argv)
    from relay.config import load_config
    cfg = load_config()
    if a.cmd in ("list", "show", "forget"):  # files only: works without the relay
        L = Learner(cfg.home, None, None, None)
        try:
            if a.cmd == "list":
                for k in L.list():
                    print(f"{k['skill']:30} {k['name']} ({k['demos']} demo{'s' if k['demos'] != 1 else ''})")
            elif a.cmd == "show":
                print(L.show(a.skill))
            else:
                L.forget(a.skill)
                print(f"deleted {a.skill} and its recordings")
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        return 0
    body = {"action": a.cmd, "name": " ".join(getattr(a, "name", []) or []), "only": getattr(a, "app", "")}
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.speak_port}/learn", method="POST",
                                 data=json.dumps(body).encode(), headers=__import__("relay.config", fromlist=["x"]).local_headers(load_config().home))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print(r.read().decode())
            return 0
    except urllib.error.HTTPError as e:
        print(e.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except OSError as e:
        print(f"relay not reachable: {e}", file=sys.stderr)
        return 2
