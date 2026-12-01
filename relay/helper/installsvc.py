"""The install service host (Windows, LocalSystem): python -E -s -m relay.helper.installsvc --service --data DIR
--helper-state FILE --helper-sid SID --pipe NAME. Every argument comes from the binPath the elevated installer wrote
(admin-only), never from a file or environment the agent can touch. Only the helper's service SID may open the pipe.
Protocol: one JSON line in ({payload, sig, device_id, params}), one JSON line out ({ok, ...} / {ok: false, error}).
macOS (O-0224, a root LaunchDaemon, UNTESTED ON MAC): ... --data DIR --helper-state FILE --helper-uid UID --sock PATH,
all from the root-owned plist; the socket sits in a dir this service makes root-owned (squat-proof), and only the
helper's uid (_handby) gets an answer."""
from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

if sys.platform == "darwin":  # -E -s from the code dir: the pinned deps (cryptography) are in <code>/site
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "site"))

from relay.helper.elevate import Installer, Refused  # noqa: E402

log = logging.getLogger("installsvc")
MAX_LINE = 64 * 1024     # a request (a script is at most 4000 characters)
MAX_REPLY = 256 * 1024   # an answer: script output is capped at 2 x 4000 characters, JSON-escaped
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


def _job_kill_on_close():
    """A Windows Job object: closing (or terminating) it kills every process in it, children included."""
    import ctypes
    from ctypes import wintypes as W
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype, k.CreateJobObjectW.argtypes = W.HANDLE, [ctypes.c_void_p, W.LPCWSTR]
    k.SetInformationJobObject.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD]
    k.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
    k.TerminateJobObject.argtypes = [W.HANDLE, ctypes.c_uint]
    k.CloseHandle.argtypes = [W.HANDLE]

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", W.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", W.DWORD), ("SchedulingClass", W.DWORD)]

    class Ext(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("Io", ctypes.c_ulonglong * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]
    job = k.CreateJobObjectW(None, None)
    info = Ext()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (no breakaway allowed)
    if not job or not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # 9 = extended
        raise OSError(ctypes.get_last_error(), "job object")
    return k, job


# Security review N1: kept from the service's own (SCM) environment, never the agent's. Without ProgramFiles /
# ProgramData / SystemDrive, "$env:ProgramFiles\X" would become "\X" = C:\X, which any user can create.
ENV_KEEP = ("SystemRoot", "windir", "ComSpec", "SystemDrive", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
            "CommonProgramFiles", "CommonProgramFiles(x86)", "CommonProgramW6432", "ProgramData", "ALLUSERSPROFILE",
            "PUBLIC", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "COMPUTERNAME", "USERNAME", "USERDOMAIN",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "PATHEXT")
ENV_DEFAULT = {"SystemRoot": r"C:\Windows", "SystemDrive": "C:", "ProgramFiles": r"C:\Program Files",
               "ProgramData": r"C:\ProgramData"}


def script_env(work) -> dict:
    """Security review M2 + N1: only ENV_KEEP from the service's own environment (anything else, e.g. a planted
    variable, is dropped), then PATH = System32 only (call other programs by full path), a fixed PSModulePath, and
    TEMP / TMP = the SYSTEM-only work dir (deleted after the run)."""
    import os
    env = {k: os.environ[k] for k in ENV_KEEP if os.environ.get(k)}  # os.environ is case-insensitive on Windows
    for k, v in ENV_DEFAULT.items():
        env.setdefault(k, v)
    root = env["SystemRoot"]
    s32 = rf"{root}\System32"
    env.setdefault("windir", root)
    env.setdefault("ComSpec", rf"{s32}\cmd.exe")
    env.update({"PATH": rf"{s32};{s32}\Wbem;{s32}\WindowsPowerShell\v1.0",
                "PSModulePath": rf"{env['ProgramFiles']}\WindowsPowerShell\Modules;{s32}\WindowsPowerShell\v1.0\Modules",
                "TEMP": str(work), "TMP": str(work)})
    return env


def run_script_noshell(argv: list[str], cwd, timeout: float, stopped=lambda: False) -> tuple:
    """O-0222 / PLAN-REVIEW edit 9: (rc, stdout, stderr). The script starts suspended, goes into a kill-on-close Job
    object, then runs: on the time limit (rc "timeout") or Stop in the helper (rc "stopped", checked every second)
    the processes it started (PowerShell, its children, theirs) are killed, and so is anything of those still running
    when it ends; work handed to Windows (a service, a scheduled task) is not. Output goes to files in the SYSTEM-only
    work dir (no pipe deadlock); only the start of each is read back. The environment is fixed (script_env)."""
    import ctypes
    import time
    k, job = _job_kill_on_close()
    out_p, err_p = Path(cwd) / "out.txt", Path(cwd) / "err.txt"
    try:
        with open(out_p, "xb") as fo, open(err_p, "xb") as fe:
            proc = subprocess.Popen(argv, shell=False, cwd=cwd, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe,
                                    env=script_env(cwd),
                                    creationflags=0x4 | subprocess.CREATE_NO_WINDOW)  # 0x4 = CREATE_SUSPENDED
            ok = k.AssignProcessToJobObject(job, int(proc._handle))
            nt = ctypes.WinDLL("ntdll")
            nt.NtResumeProcess.argtypes = [ctypes.c_void_p]
            if not ok or nt.NtResumeProcess(int(proc._handle)) != 0:  # never run outside the job
                proc.kill()
                proc.wait()
                raise OSError("could not put the script in a job object")
            end, rc = time.monotonic() + timeout, None
            while rc is None:
                try:
                    rc = proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if stopped():
                        rc = "stopped"
                    elif time.monotonic() > end:
                        rc = "timeout"
            k.TerminateJobObject(job, 1)
            proc.wait()
    finally:
        k.CloseHandle(job)

    def head(f: Path) -> str:
        with open(f, "rb") as h:
            return h.read(64 * 1024).decode("utf-8", "replace")
    return rc, head(out_p), head(err_p)


def probe_noshell(argv: list[str], nobody: bool = False) -> tuple[int, str]:
    """macOS checks (pkgutil / codesign / spctl / hdiutil / ditto): rc and stdout + stderr (codesign -dv uses stderr).
    nobody: as user + group nobody with no supplementary groups (H2: unpacking the agent's archive)."""
    drop = {"user": "nobody", "group": "nobody", "extra_groups": [], "cwd": "/"} if nobody else {}
    r = subprocess.run(argv, shell=False, timeout=900, capture_output=True, text=True, errors="replace",
                       stdin=subprocess.DEVNULL, **drop)
    return r.returncode, r.stdout + r.stderr


def sock_dir(path: Path) -> None:
    """The socket's dir: made here as root 755 at every start (/var/run is emptied at boot). One that exists must
    already be a root-owned, not group/other-writable real dir, or the service refuses to start."""
    try:
        path.mkdir(mode=0o755)
        os.chown(path, 0, 0)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise SystemExit(f"{path} is not a root-owned dir: refusing to start")


def open_root_unix(addr: str, timeout: float | None = None):
    """The helper's side on macOS: only a socket root made, in a dir only root can write (a squat check, as the
    Windows pipe's SYSTEM owner)."""
    import socket
    p = Path(addr)
    try:
        d, s = os.lstat(p.parent), os.lstat(p)
    except OSError as e:
        raise ConnectionError(f"install service socket: {e}") from None
    if (not stat.S_ISDIR(d.st_mode) or d.st_uid != 0 or d.st_mode & 0o022 or not stat.S_ISSOCK(s.st_mode)
            or s.st_uid != 0):
        raise ConnectionError("the install service socket is not root's: refusing")
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(timeout)  # None: an install may take many minutes
    try:
        c.connect(addr)
    except OSError as e:
        c.close()
        raise ConnectionError(f"install service socket: {e}") from None
    return c.makefile("rb"), c.makefile("wb"), c.close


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
        for n in range(10):  # busy between instances: open_pipe already waits 2 s per try
            try:
                if sys.platform == "win32":
                    from relay.helper.client import open_pipe
                    rf, wf, close = open_pipe(addr, SYSTEM_SID)
                else:
                    rf, wf, close = open_root_unix(addr)
                break
            except ConnectionError:
                if n == 9:
                    raise
                time.sleep(0.2)
        try:
            wf.write(json.dumps(req).encode() + b"\n")
            r = json.loads(rf.readline(MAX_REPLY) or b'{"ok": false, "error": "no answer"}')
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
    p.add_argument("--helper-sid")   # Windows
    p.add_argument("--pipe")
    p.add_argument("--helper-uid", type=int)   # macOS
    p.add_argument("--sock")
    p.add_argument("--name", default="HandbyInstaller")
    a = p.parse_args(argv)
    logging.basicConfig(filename=str(a.data / "installsvc.log"), level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from relay.helper.core import P256Verifier
    if sys.platform != "win32":
        if a.helper_uid is None or not a.sock:
            p.error("macOS needs --helper-uid and --sock")
        return mac_serve(a, Installer(a.data, a.helper_state, P256Verifier(), fetch=fetch_https, run=run_noshell,
                                      probe=probe_noshell))
    if not (a.helper_sid and a.pipe):
        p.error("Windows needs --helper-sid and --pipe")
    inst = Installer(a.data, a.helper_state, P256Verifier(), fetch=fetch_https, run=run_noshell,
                     query=query_noshell, winget=find_winget(), run_script=run_script_noshell)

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


def helper_only(listener):
    """server.unix_listener's roles -> "helper" only for the helper's uid (its OWNER role here); root and anyone
    else get no answer."""
    from relay.helper_api import OWNER
    for rf, wf, role, close in listener:
        yield rf, wf, ("helper" if role == OWNER else None), close


def mac_serve(a, inst: Installer) -> int:
    from relay.helper.server import unix_listener
    sock_dir(Path(a.sock).parent)
    log.info("install service up: %s", a.sock)
    serve(helper_only(unix_listener(a.sock, a.helper_uid)), inst)  # blocks; launchd restarts it (KeepAlive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
