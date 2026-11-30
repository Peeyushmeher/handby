"""A fake `hc` for tests/test_recovery_e2e.py: `python fake_hc.py <state.json> <hc args...>`.

It never touches a real Herdr. Its shapes follow the real hc 0.1.22 output in tests/fixtures/hc/. A "claude" it starts
(hc run ... -- <claude> --resume/--session-id <uuid>, or `claude --resume <uuid>` typed into a shell) runs the REAL
`handby recovery note` CLI the way Claude Code's SessionStart hook would, with HC_TERMINAL_ID set.
`test-restart` = a new core (new pid): --keep terminals become shells under the same name and address, others go.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHELL = {"name": "powershell.exe", "argv": ["powershell.exe"]}


def now() -> int:
    return int(time.time() * 1000)


def note(st: dict, t: dict, session: str, source: str) -> None:
    tr = Path(st["projects"]) / "C--agent" / f"{session}.jsonl"
    tr.parent.mkdir(parents=True, exist_ok=True)
    tr.touch()
    hook = {"session_id": session, "transcript_path": str(tr), "cwd": t["cwd"], "hook_event_name": "SessionStart",
            "source": source}
    subprocess.run([sys.executable, str(ROOT / "bin" / "handby.py"), "recovery", "note"], input=json.dumps(hook),
                   text=True, env={**os.environ, "BV_HOME": st["home"], "HC_TERMINAL_ID": t["address"]}, check=True)


def become_claude(st: dict, t: dict, tokens: list[str]) -> None:
    st["log"].append(["claude", t["name"], *tokens])
    t["status"] = {"app": "claude-code", "state": "idle"}
    t["foreground"] = {"name": "claude.exe"}
    if st.get("claude_fails"):
        t["status"] = None
        t["foreground"] = dict(SHELL)
        return
    if "--resume" in tokens:
        note(st, t, tokens[tokens.index("--resume") + 1], "resume")
    elif "--session-id" in tokens:
        note(st, t, tokens[tokens.index("--session-id") + 1], "startup")


def find(st: dict, key: str) -> dict | None:
    for t in st["terminals"]:
        if t["state"] == "live" and key in (t["name"], t["address"]):
            return t
    return None


def main() -> int:
    sf, args = Path(sys.argv[1]), sys.argv[2:]
    st = json.loads(sf.read_text(encoding="utf-8"))
    st.setdefault("log", [])
    st["calls"] = st.get("calls", []) + [args]
    rc, out, err = 0, "", ""
    cmd = args[0]
    if cmd == "server" and args[1] == "status":
        if st.get("core_down", 0) > 0:
            st["core_down"] -= 1
            rc, err = 1, '{"error":{"kind":"core_down"}}'
        else:
            out = json.dumps({"pid": st["core_pid"], "uptime_ms": now() - st["core_started"], "version": "0.1.22"})
    elif cmd == "get":
        t = find(st, args[1])
        if t:
            out = json.dumps(t)
        else:
            rc, err = 1, '{"error":{"kind":"not_found"}}'
    elif cmd == "ls":
        out = json.dumps({"terminals": [t for t in st["terminals"] if t["state"] == "live"]})
    elif cmd == "run":
        i, opts, labels = 1, {}, {}
        while i < len(args) and args[i] != "--":
            a = args[i]
            if a in ("--name", "--cwd"):
                opts[a] = args[i + 1]
                i += 2
            elif a == "--label":
                k, v = args[i + 1].split("=", 1)
                labels[k] = v
                i += 2
            else:
                opts[a] = True
                i += 1
        argv = args[i + 1:]
        if find(st, opts["--name"]) or st.get("race"):
            rc, err = 1, '{"error":{"kind":"name_taken","message":"a live terminal is already named"}}'
        else:
            st["n"] = st.get("n", 0) + 1
            t = {"address": f"t{st['n']}", "name": opts["--name"], "cwd": opts["--cwd"], "state": "live",
                 "keep": "--keep" in opts, "labels": labels, "status": None, "foreground": dict(SHELL)}
            st["terminals"].append(t)
            st["log"].append(["run", *args[1:]])
            if argv:
                become_claude(st, t, argv[1:])
            out = json.dumps({"address": t["address"], "name": t["name"], "state": "live"})
    elif cmd == "send":
        t = find(st, args[1])
        st["log"].append(["send", args[1], args[2]])
        if not t:
            rc = 1
        elif args[2].startswith("claude ") and t["status"] is None:
            become_claude(st, t, args[2].split()[1:])
    elif cmd == "test-restart":
        st["core_pid"] += 1
        st["core_started"] = now()
        for t in st["terminals"]:
            if t["state"] == "live":
                if t["keep"]:
                    t["status"], t["foreground"] = None, dict(SHELL)
                else:
                    t["state"] = "finished"
    else:
        rc, err = 2, f"fake hc: no {cmd}"
    sf.write_text(json.dumps(st), encoding="utf-8")
    sys.stdout.write(out)
    sys.stderr.write(err)
    return rc


if __name__ == "__main__":
    sys.exit(main())
