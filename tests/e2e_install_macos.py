"""macOS install E2E, for a Codemagic macOS runner. Exits at once on any other OS.

  python3 tests/e2e_install_macos.py install --work DIR   -> MAC INSTALL E2E OK
  python3 tests/e2e_install_macos.py launchd --work DIR   -> MAC LAUNCHD OK   (after `install`)

install: runs install.sh for real (downloads, SHA-256 checks, venv, pip) into DIR/"Pro gram" with the
home DIR/"José home" and HOME=DIR/user (so --add-to-path writes DIR/user/.zprofile), fake agent, LAN
127.0.0.1, ports 17880/18787/18788. Then it checks the layout and the doctor lines, runs install.sh again
(it must be idempotent), starts the installed shim's `up --foreground`, pairs over HTTPS with the cert
pinned to the QR fingerprint, gets a token, joins the room as the phone and checks that `caffeinate -i`
runs only while the phone is connected.
launchd: installs the login item (the real relay/autostart.py), waits for launchd to start the
product (token port opens), then removes it and waits for the port to close.
No Deepgram key needed: with DEEPGRAM_API_KEY set, also run tests/e2e_fresh_install.py (the workflow does).
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from e2e_fresh_install import pair_info, pinned_context  # noqa: E402  (stdlib only at import)
from relay.naming import APP_SLUG  # noqa: E402

HOST, LK_PORT, SPEAK_PORT, TOKEN_PORT = "127.0.0.1", 17880, 18787, 18788

PHONE = r"""
import asyncio, subprocess, sys
from livekit import rtc
def awake():
    return subprocess.run(["pgrep", "-f", "caffeinate -i -w"], capture_output=True).returncode == 0
async def main(url, tok):
    assert not awake(), "caffeinate already running before the phone joined"
    room = rtc.Room()
    await room.connect(url, tok)
    await asyncio.sleep(5)
    on = awake()
    await room.disconnect()
    await asyncio.sleep(5)
    off = not awake()
    print(f"caffeinate while connected: {on}; gone after: {off}")
    sys.exit(0 if on and off else 1)
asyncio.run(main(sys.argv[1], sys.argv[2]))
"""


def paths(work: Path) -> dict:
    return {"prefix": work / "Pro gram" / "Handby", "home": work / "José home", "user": work / "user",
            "dl": work / "downloads"}


def env_for(p: dict) -> dict:
    e = {k: v for k, v in os.environ.items() if k not in ("BV_CONFIG", "BV_HOME", "DEEPGRAM_API_KEY")}
    return {**e, "HOME": str(p["user"]), "BV_HOME": str(p["home"])}


def is_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, port)) == 0


def wait(cond, secs: float, what: str) -> None:
    deadline = time.monotonic() + secs
    while not cond():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.5)


def run_install(p: dict, env: dict) -> str:
    argv = ["/bin/bash", str(ROOT / "install.sh"), "--yes", "--no-autostart", "--no-firewall",
            "--prefix", str(p["prefix"]), "--home", str(p["home"]), "--downloads", str(p["dl"]),
            "--non-interactive", "--agent", "custom",
            "--agent-cmd", json.dumps([sys.executable, str(ROOT / "tests" / "fake_agent.py")]),
            "--network", "lan", "--host", HOST, "--ports", f"{LK_PORT},{SPEAK_PORT},{TOKEN_PORT}"]
    r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=1800)
    out = r.stdout + r.stderr
    print(out)
    assert r.returncode == 0, f"install.sh exit {r.returncode}"
    return out


def http(url: str, ctx, data: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def stop(proc: subprocess.Popen) -> None:
    ports_closed = lambda: not any(is_open(x) for x in (LK_PORT, SPEAK_PORT, TOKEN_PORT))  # noqa: E731
    try:
        os.killpg(proc.pid, signal.SIGTERM)  # the whole group: `up`, livekit-server, the relay
    except ProcessLookupError:
        pass
    try:
        wait(ports_closed, 15, "ports to close after SIGTERM")
    except AssertionError:
        # livekit-server drains on SIGTERM ("waiting for participants to exit", seen on Codemagic)
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the group outlives its leader
        except ProcessLookupError:
            pass
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        pass
    wait(ports_closed, 20, "ports to close")


def part_install(work: Path) -> None:
    p = paths(work)
    p["user"].mkdir(parents=True, exist_ok=True)
    env = env_for(p)
    for port in (LK_PORT, SPEAK_PORT, TOKEN_PORT):
        assert not is_open(port), f"port {port} busy"
    out = run_install(p, env)
    assert "downloads verified (SHA-256)" in out
    for line in ("OK   livekit-server", "OK   Kokoro models", "OK   macOS", "OK   Python CA certificates",
                 "OK   LAN address 127.0.0.1", "OK   no Deepgram key"):
        assert line in out, f"doctor line missing: {line}"
    assert "macOS Firewall" in out  # the LAN firewall line, whatever its state on this runner

    pre, home = p["prefix"], p["home"]
    vpy = pre / ".venv" / "bin" / "python"
    for f in (vpy, pre / "relay" / "main.py", pre / "bin" / f"{APP_SLUG}.py", pre / "bin" / "livekit-server",
              home / "config.json", home / "bin" / APP_SLUG, home / "bin" / "speak",
              home / "models" / "kokoro-v1.0.onnx", home / "models" / "voices-v1.0.bin"):
        assert f.exists(), f"missing {f}"
    assert not (pre / "tests").exists() and not (pre / ".git").exists()
    v = subprocess.run([str(pre / "bin" / "livekit-server"), "--version"], capture_output=True, text=True)
    assert "1.13.11" in v.stdout + v.stderr, v.stdout + v.stderr
    prof = (p["user"] / ".zprofile").read_text(encoding="utf-8")
    assert str(home / "bin") in prof, prof

    out2 = run_install(p, env)  # idempotent re-run: keeps the config and the keys, one PATH line
    assert "downloads verified" in out2
    assert (p["user"] / ".zprofile").read_text(encoding="utf-8").count(str(home / "bin")) == 1

    up = subprocess.Popen([str(home / "bin" / APP_SLUG), "up", "--foreground"], env=env, start_new_session=True)
    try:
        wait(lambda: is_open(TOKEN_PORT), 90, "the token port")
        r = subprocess.run([str(home / "bin" / APP_SLUG), "pair", "--print-json"], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        url, code, fp = pair_info(r.stdout)
        ctx = pinned_context(url, fp)
        st, dev = http(f"{url}/pair", ctx, {"code": code, "device_name": "mac-e2e"})
        assert st == 200, f"/pair {st}"
        assert http(f"{url}/pair", ctx, {"code": code, "device_name": "mac-e2e"})[0] == 401
        assert http(f"{url}/token", ctx)[0] == 401
        st, tok = http(f"{url}/token", ctx, token=dev["secret"])
        assert st == 200, f"/token {st}"
        print("paired + token OK")
        r = subprocess.run([str(vpy), "-c", PHONE, tok["serverUrl"], tok["participantToken"]],
                           capture_output=True, text=True, timeout=120)
        print(r.stdout + r.stderr)
        assert r.returncode == 0, "caffeinate did not follow the phone"
    finally:
        stop(up)
    print("MAC INSTALL E2E OK")


def part_launchd(work: Path) -> None:
    p = paths(work)
    env = env_for(p)
    vpy = p["prefix"] / ".venv" / "bin" / "python"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from relay import autostart; "
            "from relay.config import load_config; "
            "getattr(autostart, sys.argv[3])(*([load_config(sys.argv[2])] if sys.argv[3] == 'install' else [])); "
            "print('status', autostart.status())")
    call = lambda what: subprocess.run([str(vpy), "-c", code, str(p["prefix"]), str(p["home"] / "config.json"),  # noqa: E731
                                        what], env=env, capture_output=True, text=True, timeout=60)
    assert not is_open(TOKEN_PORT), "something already holds the token port"
    r = call("install")
    print(r.stdout + r.stderr)
    assert r.returncode == 0 and "status True" in r.stdout, "launchctl bootstrap failed"
    try:
        wait(lambda: is_open(TOKEN_PORT), 90, "launchd to start the product")
        print("launchd started it")
    finally:
        r = call("remove")
        print(r.stdout + r.stderr)
    assert "status False" in r.stdout
    wait(lambda: not is_open(TOKEN_PORT), 30, "launchd to stop it")
    assert not (p["user"] / "Library" / "LaunchAgents" / f"local.{APP_SLUG}.plist").exists()
    print("MAC LAUNCHD OK")


def main() -> None:
    if sys.platform != "darwin":
        sys.exit("SKIP: macOS only")
    if len(sys.argv) != 4 or sys.argv[1] not in ("install", "launchd") or sys.argv[2] != "--work":
        sys.exit(__doc__)
    work = Path(sys.argv[3]).resolve()
    {"install": part_install, "launchd": part_launchd}[sys.argv[1]](work)


if __name__ == "__main__":
    main()
