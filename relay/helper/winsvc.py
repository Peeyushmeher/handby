"""A Windows service host with ctypes only (pywin32 is not in the lock): StartServiceCtrlDispatcherW, a control
handler for Stop/Shutdown, SetServiceStatus. `run(name, body)`: body(stop: threading.Event) runs in a thread."""
from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes as W

log = logging.getLogger("helper.winsvc")
adv = ctypes.WinDLL("advapi32", use_last_error=True)
OWN_PROCESS, STOPPED, START_PENDING, STOP_PENDING, RUNNING = 0x10, 1, 2, 3, 4
CONTROL_STOP, CONTROL_INTERROGATE, CONTROL_SHUTDOWN = 1, 4, 5
ACCEPT_STOP, ACCEPT_SHUTDOWN = 1, 4


class SERVICE_STATUS(ctypes.Structure):
    _fields_ = [(n, W.DWORD) for n in ("dwServiceType", "dwCurrentState", "dwControlsAccepted", "dwWin32ExitCode",
                                       "dwServiceSpecificExitCode", "dwCheckPoint", "dwWaitHint")]


MAIN = ctypes.WINFUNCTYPE(None, W.DWORD, ctypes.POINTER(W.LPWSTR))
HANDLER = ctypes.WINFUNCTYPE(W.DWORD, W.DWORD, W.DWORD, W.LPVOID, W.LPVOID)


class SERVICE_TABLE_ENTRYW(ctypes.Structure):
    _fields_ = [("lpServiceName", W.LPWSTR), ("lpServiceProc", MAIN)]


adv.RegisterServiceCtrlHandlerExW.restype = W.HANDLE
adv.RegisterServiceCtrlHandlerExW.argtypes = [W.LPCWSTR, HANDLER, W.LPVOID]
adv.SetServiceStatus.argtypes = [W.HANDLE, ctypes.POINTER(SERVICE_STATUS)]
adv.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(SERVICE_TABLE_ENTRYW)]


def run(name: str, body) -> int:
    """Blocks until the service stops. Returns 1 if not started by the service manager."""
    stop = threading.Event()
    keep = {}  # the callbacks must outlive this frame's locals while the SCM can call them

    def set_state(h, state: int, code: int = 0) -> None:
        st = SERVICE_STATUS(OWN_PROCESS, state, 0 if state == START_PENDING else ACCEPT_STOP | ACCEPT_SHUTDOWN,
                            code, 0, 0, 10000 if state in (START_PENDING, STOP_PENDING) else 0)
        adv.SetServiceStatus(h, ctypes.byref(st))

    def handler(ctl, _type, _data, _ctx):
        if ctl in (CONTROL_STOP, CONTROL_SHUTDOWN):
            set_state(keep["h"], STOP_PENDING)
            stop.set()
        return 0

    def main(_argc, _argv):
        keep["h"] = h = adv.RegisterServiceCtrlHandlerExW(name, keep["handler"], None)
        if not h:
            return
        set_state(h, START_PENDING)
        err = []

        def go():
            try:
                body(stop)
            except Exception:
                log.exception("helper body failed")
                err.append(1)
            finally:
                stop.set()
        t = threading.Thread(target=go, name="helper-body", daemon=True)
        t.start()
        set_state(h, RUNNING)
        stop.wait()
        t.join(15)
        set_state(h, STOPPED, 1066 if err else 0)  # ERROR_SERVICE_SPECIFIC_ERROR -> sc failure restarts it

    keep["handler"], keep["main"] = HANDLER(handler), MAIN(main)
    table = (SERVICE_TABLE_ENTRYW * 2)(SERVICE_TABLE_ENTRYW(name, keep["main"]), SERVICE_TABLE_ENTRYW(None, MAIN()))
    if not adv.StartServiceCtrlDispatcherW(table):
        log.error("not started by the service manager (error %s)", ctypes.get_last_error())
        return 1
    return 0
