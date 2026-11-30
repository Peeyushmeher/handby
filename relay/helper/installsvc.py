"""The install service host (Windows, LocalSystem): python -E -s -m relay.helper.installsvc --service --data DIR
--helper-state FILE --helper-sid SID --pipe NAME. Every argument comes from the binPath the elevated installer wrote
(admin-only), never from a file or environment the agent can touch. Only the helper's service SID may open the pipe.
Protocol: one JSON line in ({payload, sig, device_id, params}), one JSON line out ({ok, ...} / {ok: false, error})."""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from relay.helper.elevate import Installer, Refused  # noqa: E402

log = logging.getLogger("installsvc")
MAX_LINE = 64 * 1024
MAX_DOWNLOAD = 500 * 1024 * 1024
SYSTEM_SID = "S-1-5-18"


def fetch_https(url: str, dest: Path) -> None:
    """TLS-verified download (default context), capped; written straight into the admin-only dir."""
    with urllib.request.urlopen(url, timeout=60) as r, open(dest, "xb") as f:  # noqa: S310 (https only); xb: A2
        n = 0
        while chunk := r.read(1 << 20):
            n += len(chunk)
            if n > MAX_DOWNLOAD:
                raise Refused("download too large")
            f.write(chunk)


def run_noshell(argv: list[str]) -> int:
    return subprocess.run(argv, shell=False, timeout=1800, capture_output=True).returncode


def query_noshell(argv: list[str]) -> str:
    return subprocess.run(argv, shell=False, timeout=120, capture_output=True, text=True, errors="replace").stdout


def find_winget(root: Path = Path(r"C:\Program Files\WindowsApps")) -> str:
    """SYSTEM has no per-user app alias: the newest App Installer's winget.exe (an admin-only dir). "" if none."""
    found = sorted(root.glob("Microsoft.DesktopAppInstaller_*_x64__8wekyb3d8bbwe/winget.exe"),
                   key=lambda p: [int(x) if x.isdigit() else 0 for x in p.parent.name.split("_")[1].split(".")])
    return str(found[-1]) if found else ""


def answer(line: bytes, inst: Installer) -> dict:
    try:
        return {"ok": True, **inst.handle(json.loads(line))}
    except Refused as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        log.exception("install failed")
        return {"ok": False, "error": f"internal: {type(e).__name__}"}


def peer_is(helper_sid: str):
    """role_of for pipe_listener: "helper" only when the client's own token is the helper service's SID."""
    import ctypes
    from ctypes import wintypes as W
    from relay.helper import server as S  # its advapi32/kernel32 have the argtypes set (64-bit handles)

    def role_of(h, _owner) -> str | None:
        if not S.adv.ImpersonateNamedPipeClient(h):
            return None
        tok = W.HANDLE()
        try:
            if not S.adv.OpenThreadToken(S.k32.GetCurrentThread(), S.TOKEN_QUERY, True, ctypes.byref(tok)):
                return None
        finally:
            S.adv.RevertToSelf()
        try:
            return "helper" if S.token_user_sid(tok) == helper_sid else None
        except OSError:
            return None
        finally:
            S.k32.CloseHandle(tok)
    return role_of


def serve(listener, inst: Installer) -> None:
    for rf, wf, role, close in listener:
        def one(rf=rf, wf=wf, role=role, close=close):
            try:
                if role != "helper":
                    log.warning("refused an install client that is not the helper")
                    return
                line = rf.readline(MAX_LINE + 1)
                out = {"ok": False, "error": "request too long"} if len(line) > MAX_LINE else answer(line, inst)
                wf.write(json.dumps(out).encode() + b"\n")
            except OSError:
                pass
            finally:
                close()
        threading.Thread(target=one, daemon=True, name="install-conn").start()


def client(addr: str):
    """The helper's side: a callable for Core.installer. The pipe must be owned by SYSTEM (squat check)."""
    def call(req: dict) -> dict:
        import time
        from relay.helper.client import open_pipe
        for n in range(10):  # busy between instances: open_pipe already waits 2 s per try
            try:
                rf, wf, close = open_pipe(addr, SYSTEM_SID)
                break
            except ConnectionError:
                if n == 9:
                    raise
                time.sleep(0.2)
        try:
            wf.write(json.dumps(req).encode() + b"\n")
            r = json.loads(rf.readline(MAX_LINE) or b'{"ok": false, "error": "no answer"}')
        finally:
            close()
        if not r.pop("ok", False):
            raise RuntimeError(r.get("error", "refused"))
        return r
    return call


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m relay.helper.installsvc")
    p.add_argument("--service", action="store_true")
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--helper-state", type=Path, required=True)
    p.add_argument("--helper-sid", required=True)
    p.add_argument("--pipe", required=True)
    p.add_argument("--name", default="HandbyInstaller")
    a = p.parse_args(argv)
    logging.basicConfig(filename=str(a.data / "installsvc.log"), level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from relay.helper.core import P256Verifier
    inst = Installer(a.data, a.helper_state, P256Verifier(), fetch=fetch_https, run=run_noshell,
                     query=query_noshell, winget=find_winget())

    def body(stop: threading.Event) -> None:
        from relay.helper.server import pipe_listener
        lst = pipe_listener(a.pipe, "SY", a.helper_sid, role_of=peer_is(a.helper_sid))
        threading.Thread(target=serve, args=(lst, inst), daemon=True, name="install-listen").start()
        log.info("install service up: %s", a.pipe)
        stop.wait()
    if a.service:
        from relay.helper import winsvc
        return winsvc.run(a.name, body)
    stop = threading.Event()
    try:
        body(stop)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
