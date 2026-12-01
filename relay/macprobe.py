"""O-0220 security review fix 1: the macOS permission calls (ctypes into Apple frameworks), in their OWN process.
relay/permissions.py runs this file with `python -I <this file> ...` and a timeout, so a native crash or a hang here
can never take the relay down. Standard library only, no relay imports (-I: nothing from the user's folders).

    check <bundle> ...     -> {"ax": bool, "screen": bool, "ae": {bundle: OSStatus}}   (never prompts)
    ask accessibility      -> {"result": bool}   AXIsProcessTrustedWithOptions(prompt): the alert that lists the app
    ask screen             -> {"result": bool}   CGRequestScreenCaptureAccess: once, from a person's click

TCC charges a child to the same responsible app as its parent (the relay's), so the answers are the relay's.
UNTESTED ON MAC: .boss/o0220/BUILD.md.
"""
import ctypes
import json
import re
import sys

BUNDLE = re.compile(r"^[A-Za-z0-9.-]{1,100}$")


def _fourcc(s: str) -> int:
    return int.from_bytes(s.encode("ascii"), "big")


class Mac:
    """The three frameworks through ctypes. Each call is one C function."""

    def __init__(self):
        fw = "/System/Library/Frameworks/{0}.framework/{0}"
        self.ax = ctypes.cdll.LoadLibrary(fw.format("ApplicationServices"))  # HIServices: AX*
        self.cg = ctypes.cdll.LoadLibrary(fw.format("CoreGraphics"))
        self.cf = ctypes.cdll.LoadLibrary(fw.format("CoreFoundation"))
        self.cs = ctypes.cdll.LoadLibrary(fw.format("CoreServices"))  # AE: AECreateDesc, AEDetermine...
        self.ax.AXIsProcessTrusted.restype = ctypes.c_bool
        self.ax.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
        self.ax.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]
        for f in (self.cg.CGPreflightScreenCaptureAccess, self.cg.CGRequestScreenCaptureAccess):
            f.restype, f.argtypes = ctypes.c_bool, []
        self.cf.CFDictionaryCreate.restype = ctypes.c_void_p
        self.cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                               ctypes.POINTER(ctypes.c_void_p), ctypes.c_long,
                                               ctypes.c_void_p, ctypes.c_void_p]
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cs.AECreateDesc.restype = ctypes.c_short
        self.cs.AECreateDesc.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
        self.cs.AEDisposeDesc.restype = ctypes.c_short
        self.cs.AEDisposeDesc.argtypes = [ctypes.c_void_p]
        self.cs.AEDeterminePermissionToAutomateTarget.restype = ctypes.c_int32
        self.cs.AEDeterminePermissionToAutomateTarget.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                                                  ctypes.c_bool]

    def ax_trusted(self) -> bool:
        return bool(self.ax.AXIsProcessTrusted())

    def ax_prompt(self) -> bool:
        """AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: true}): the alert that lists the app."""
        key = ctypes.c_void_p.in_dll(self.ax, "kAXTrustedCheckOptionPrompt")
        val = ctypes.c_void_p.in_dll(self.cf, "kCFBooleanTrue")
        keys, vals = (ctypes.c_void_p * 1)(key.value), (ctypes.c_void_p * 1)(val.value)
        kcb = ctypes.addressof(ctypes.c_char.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
        vcb = ctypes.addressof(ctypes.c_char.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))
        d = self.cf.CFDictionaryCreate(None, keys, vals, 1, kcb, vcb)
        try:
            return bool(self.ax.AXIsProcessTrustedWithOptions(d))
        finally:
            if d:
                self.cf.CFRelease(d)

    def screen_ok(self) -> bool:
        return bool(self.cg.CGPreflightScreenCaptureAccess())

    def screen_request(self) -> bool:
        return bool(self.cg.CGRequestScreenCaptureAccess())

    def ae_state(self, bundle: str) -> int:
        """Never asks (askUserIfNeeded false). Blocks briefly: call it off the event loop."""
        b = bundle.encode("utf-8")
        desc = ctypes.create_string_buffer(16)  # an AEDesc (12 bytes, pack 2): opaque, only the AE calls touch it
        if self.cs.AECreateDesc(_fourcc("bund"), b, len(b), desc):
            return -1
        try:
            return int(self.cs.AEDeterminePermissionToAutomateTarget(desc, _fourcc("****"), _fourcc("****"), False))
        finally:
            self.cs.AEDisposeDesc(desc)


_MAC: Mac | None = None


def mac() -> Mac:
    global _MAC
    if _MAC is None:
        _MAC = Mac()
    return _MAC


def run(argv, m=None) -> dict:
    if argv[:1] == ["check"]:
        bundles = argv[1:]
        if not all(BUNDLE.match(b) for b in bundles):
            raise ValueError("bad bundle id")
        m = m or Mac()
        return {"ax": m.ax_trusted(), "screen": m.screen_ok(), "ae": {b: m.ae_state(b) for b in bundles}}
    if argv == ["ask", "accessibility"]:
        return {"result": (m or Mac()).ax_prompt()}
    if argv == ["ask", "screen"]:
        return {"result": (m or Mac()).screen_request()}
    raise ValueError("want: check <bundle>... | ask accessibility | ask screen")


if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1:])))
