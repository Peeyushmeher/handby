"""O-0153: which device is live (phone or this PC's window), and the spoken switch phrases. Pure, no I/O.

A phrase counts only as the whole utterance, so "I'm heading out to the store, remind me..." still goes to the agent.
"""
import asyncio
import ipaddress
import logging
import math
import re
import time

from relay.naming import APP_SLUG

PHONE, PC = "phone", "pc"

_DEV_PC = r"(?:computer|pc|laptop|desktop|mac)"
_DEV_PHONE = r"(?:phone|iphone)"
_ME = r"(?:connect|switch|move|put) me (?:on|to|over to|back to|back on)"
_TO_PC = re.compile(rf"(?:i'?m home )?(?:{_ME} (?:my|the) {_DEV_PC}|switch (?:back )?to (?:my |the )?{_DEV_PC})")
_TO_PHONE = re.compile(rf"i'?m (?:heading out|leaving)(?: now)?|{_ME} (?:my|the) {_DEV_PHONE}"
                       rf"|switch (?:back )?to (?:my |the )?{_DEV_PHONE}")


def phrase(text: str) -> str | None:
    """'[voice] I'm home, connect me on my computer.' -> PC; typed text or an utterance with uploads -> None."""
    if not text.startswith("[voice] "):
        return None
    t = text.removeprefix("[voice] ")
    if "[" in t:  # upload tags: a real request, not a switch
        return None
    t = " ".join(re.sub(r"[^a-z' ]", " ", t.lower().replace("’", "'")).split())
    t = re.sub(rf"^(?:(?:hey|ok|okay) )?(?:{APP_SLUG} )?(?:please )?", "", t).removesuffix(" please")
    if _TO_PC.fullmatch(t):
        return PC
    if _TO_PHONE.fullmatch(t):
        return PHONE
    return None


# ---- O-0192 part 2: the switch suggestion (behind pc_voice_suggest). It only ever suggests; a person switches. ----

log = logging.getLogger("relay.handoff")

IDLE_S = 300       # no PC input this long = away from the PC
ACTIVE_S = 60      # input within this = at the PC
HEARD_S = 300      # nothing heard on the PC mic this long (5b: hands-free talk is not "away")
DESKTOP_S = 30     # the agent's desktop control posts input: the caller counts it as busy (5d)
SHOW_S = 120       # a shown suggestion clears after this
COOLDOWN_S = 1800  # one suggestion per side per 30 min
DISMISS_S = 7200   # a dismissed side is quiet for 2 h
EVERY_S = 15

_LAN = [ipaddress.ip_network(n) for n in
        ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10")]


def _host(addr) -> str | None:
    """'192.168.2.40:41641' / '[fe80::1]:41641' -> the host; anything else None."""
    if not isinstance(addr, str) or not addr:
        return None
    if addr.startswith("["):
        host, sep, _ = addr[1:].partition("]")
        return host if sep else None
    host, sep, _ = addr.rpartition(":")
    return host if sep else None


def _is_lan(addr) -> bool | None:
    try:
        ip = ipaddress.ip_address((_host(addr) or "").split("%")[0])
    except ValueError:
        return None
    return any(ip in n for n in _LAN)


def at_home(mode: str, ts: dict | None) -> bool | None:
    """Is the phone on this computer's network? LAN mode: always. Tailscale: an online iOS peer reached
    directly at a LAN address. None (unknown: never suggest the PC) when the status can't be read."""
    if mode == "lan":
        return True
    if mode != "tailscale" or not isinstance(ts, dict) or ts.get("BackendState") != "Running":
        return None
    peers = ts.get("Peer")
    if not isinstance(peers, dict):
        return None
    seen = False
    for p in peers.values():
        if not isinstance(p, dict) or p.get("OS") != "iOS" or p.get("Online") is not True:
            continue
        seen = True
        if _is_lan(p.get("CurAddr")):
            return True
    return False if seen else None  # online but relayed, idle ('' CurAddr) or public: not at home


def _num(x) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and not math.isnan(x) else None


def suggest(state: dict, idle_s: float | None, home: bool | None, heard_s: float, now: float,
            last: dict) -> tuple[str | None, dict]:
    """The suggestion for this tick and the next `last`. Pure: returns a new dict, never mutates the inputs."""
    shown = dict(last.get("shown") or {})
    dismissed = dict(last.get("dismissed") or {})
    idle_s, heard_s = _num(idle_s), _num(heard_s)
    live = state.get("live") if isinstance(state, dict) else None
    ok = (isinstance(state, dict) and live in (PC, PHONE) and state.get("pc_ready") is True
          and state.get("busy") is False and idle_s is not None)
    prev_idle = _num(last.get("prev_idle"))
    cur, shown_at = last.get("current"), _num(last.get("shown_at"))
    out = None
    if ok:
        other = PC if live == PHONE else PHONE
        if cur == other and shown_at is not None and 0 <= now - shown_at < SHOW_S:
            out = cur  # still showing
        else:
            quiet = (other in shown and now - shown[other] < COOLDOWN_S) or \
                    (other in dismissed and now - dismissed[other] < DISMISS_S)
            if other == PC:
                want = home is True and prev_idle is not None and prev_idle >= IDLE_S and idle_s < ACTIVE_S
            else:
                want = idle_s >= IDLE_S and heard_s is not None and heard_s >= HEARD_S
            if want and not quiet:
                out, shown[out], shown_at = other, now, now
    new = {"prev_idle": idle_s, "current": out, "shown_at": shown_at if out else None,
           "shown": shown, "dismissed": dismissed}
    return out, new


def dismissed(last: dict, now: float) -> dict:
    """`last` after the person dismissed the current suggestion: that side is quiet for DISMISS_S."""
    new = {**last, "shown": dict(last.get("shown") or {}), "dismissed": dict(last.get("dismissed") or {})}
    if last.get("current") in (PC, PHONE):
        new["dismissed"][last["current"]] = now
    new["current"], new["shown_at"] = None, None
    return new


class Suggester:
    """Reads the signals every EVERY_S and publishes the suggestion when it changes. Edit 6: it holds only
    these callables, never the switch function or the relay; accepting a suggestion is the phone's or the page's job."""

    def __init__(self, read_state, idle, home, heard, publish, clock=time.monotonic):
        self._read_state, self._idle, self._home, self._heard = read_state, idle, home, heard
        self._publish, self._clock = publish, clock
        self._last: dict = {}
        self._sent: str | None = None
        self.current: str | None = None

    async def _read(self):
        def safe(f):
            try:
                return f()
            except Exception:
                log.debug("suggest: a signal read failed", exc_info=True)
                return None
        idle_s = await asyncio.to_thread(safe, self._idle)
        home = await asyncio.to_thread(safe, self._home)
        return safe(self._read_state), idle_s, home, safe(self._heard)

    async def tick(self) -> str | None:
        state, idle_s, home, heard_s = await self._read()
        # computed after the awaits: a dismiss() during the reads is not lost
        self.current, self._last = suggest(state or {}, idle_s, home, heard_s, self._clock(), self._last)
        await self._flush()
        return self.current

    async def _flush(self):
        if self.current != self._sent:
            value = self._sent = self.current
            log.info("suggest: %s", value or "none")
            await self._publish(value)

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("suggest: tick failed", exc_info=True)
            await asyncio.sleep(EVERY_S)

    def dismiss(self) -> None:
        self._last = dismissed(self._last, self._clock())
        self.current = None
        try:
            asyncio.get_running_loop().create_task(self._flush_safe())
        except RuntimeError:  # no loop: the next tick publishes the clear
            pass

    async def _flush_safe(self):
        try:
            await self._flush()
        except Exception:
            log.warning("suggest: publish failed", exc_info=True)
