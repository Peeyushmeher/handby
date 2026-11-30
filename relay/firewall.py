"""Windows Firewall rules for LAN mode: inbound, Private profile only, local subnet only.

TCP: livekit signalling + the token/pair port. UDP: livekit's media range. The speak API stays
loopback-only and gets no rule. Adding/removing needs admin; the installer runs
`python -m relay.firewall add <config.json>` elevated (an elevated process gets a fresh env).

macOS: pf is off by default and is never touched. The Application Firewall (socketfilterfw) is per
app, not per port: when it is on, `add` (run with sudo by install.sh) permits livekit-server and the
relay's Python; when it is off there is nothing to add. "Block all incoming" can only be turned off by
the user (System Settings > Network > Firewall > Options). Both servers bind this Mac's LAN address +
loopback only, never 0.0.0.0, so the LAN-only scope comes from the bind, not from a rule.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

if not __package__:  # run by path from the elevated installer step: make `relay` importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from relay.config import Config, load_config
from relay.naming import APP_NAME

ROOT = Path(__file__).resolve().parent.parent
MAC = sys.platform == "darwin"
SOCKETFILTERFW = "/usr/libexec/ApplicationFirewall/socketfilterfw"

NAMES = (f"{APP_NAME}-TCP", f"{APP_NAME}-UDP")
# P6: the safety helper serves the phone (token site) and runs livekit-server, so its rules name its programs
HELPER_NAMES = (f"{APP_NAME}-Helper-TCP", f"{APP_NAME}-LiveKit-TCP", f"{APP_NAME}-LiveKit-UDP")
TAILNET = "100.64.0.0/10"  # Tailscale's address range (CGNAT); its adapter may be on any profile


def _run(argv: list[str]) -> int:
    return subprocess.run(argv, capture_output=True).returncode


def _out(argv: list[str]) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout + r.stderr


def tcp_ports(cfg: Config) -> list[int]:
    return [cfg.livekit_port, cfg.token_port]


def udp_range(cfg: Config) -> tuple[int, int]:
    # ponytail: same formula as livekit_cmd in bin/<slug>.py; change both together
    off = cfg.livekit_port - 7880
    lo = 50000 + off if 0 <= off <= 15000 else 50000
    return lo, lo + 100


def _netsh(*args: str) -> int:
    return _run(["netsh", "advfirewall", "firewall", *args])


# ---------- macOS Application Firewall ----------

def _on(text: str) -> bool:
    # inferred wording ("... is enabled. (State = 1)", "block all state set to enabled."; older macOS:
    # "Block all ENABLED!"), not checked on a Mac yet
    t = text.lower()
    return "enabled" in t and "disabled" not in t


def mac_apps() -> list[str]:
    """The two programs that accept the phone's connections: livekit-server and the relay's Python.

    A framework Python (python.org / Homebrew) re-executes Python.app, so that binary is listed too.
    """
    apps = [str(ROOT / "bin" / "livekit-server"), os.path.realpath(sys.executable)]
    app = Path(sys.base_prefix) / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    if app.exists():
        apps.append(str(app))
    return list(dict.fromkeys(apps))


def mac_status(cfg: Config) -> tuple[bool, str]:
    if not _on(_out([SOCKETFILTERFW, "--getglobalstate"])):
        return True, "macOS Firewall is off: nothing to allow (pf is not used)"
    if _on(_out([SOCKETFILTERFW, "--getblockall"])):
        return False, ("macOS Firewall is set to Block all incoming connections: turn that off in System "
                       "Settings > Network > Firewall > Options, or the phone cannot connect")
    blocked = [a for a in mac_apps()[:2] if "permitted" not in _out([SOCKETFILTERFW, "--getappblocked", a]).lower()]
    if blocked:
        return False, f"macOS Firewall blocks {', '.join(blocked)}: re-run the installer (asks for your password)"
    return True, "macOS Firewall allows livekit-server and Python"


def _mac_add() -> None:
    mac_add_apps(mac_apps())


# ---------- Windows Firewall ----------

def remove_rules() -> None:
    if MAC:  # ponytail: leaves the two apps in the macOS list; they are only allowed, never opened
        return
    for n in NAMES:
        _netsh("delete", "rule", f"name={n}")  # rc 1 when absent: fine


def add_rules(cfg: Config) -> None:
    if MAC:
        return _mac_add()
    remove_rules()
    lo, hi = udp_range(cfg)
    for name, proto, ports in ((NAMES[0], "TCP", ",".join(map(str, tcp_ports(cfg)))),
                               (NAMES[1], "UDP", f"{lo}-{hi}")):
        if _netsh("add", "rule", f"name={name}", "dir=in", "action=allow", f"protocol={proto}",
                  f"localport={ports}", "profile=private", "remoteip=localsubnet") != 0:
            raise RuntimeError(f"netsh could not add firewall rule {name} (run as administrator)")


def helper_rule_args(cfg: Config, python_exe: str, livekit_exe: str) -> list[list[str]]:
    """netsh argv tails for the helper's rules: program AND port scoped. LAN mode: Private profile + local subnet
    (as today). Tailscale mode: any profile, but only from the tailnet range. inferred: the tailnet rule is needed
    because a service gets no "allow access?" prompt; not checked on a tailnet yet."""
    lo, hi = udp_range(cfg)
    scope = (["profile=private", "remoteip=localsubnet"] if cfg.network.mode == "lan"
             else ["profile=any", f"remoteip={TAILNET}"])
    rules = ((HELPER_NAMES[0], python_exe, "TCP", str(cfg.token_port)),
             (HELPER_NAMES[1], livekit_exe, "TCP", str(cfg.livekit_port)),
             (HELPER_NAMES[2], livekit_exe, "UDP", f"{lo}-{hi}"))
    return [["add", "rule", f"name={n}", "dir=in", "action=allow", f"program={prog}", f"protocol={proto}",
             f"localport={ports}", *scope] for n, prog, proto, ports in rules]


def add_helper_rules(cfg: Config, python_exe: str, livekit_exe: str) -> None:
    """Elevated (install_win.py). Replaces the old per-user port rules: the user's processes no longer listen."""
    remove_rules()
    remove_helper_rules()
    for args in helper_rule_args(cfg, python_exe, livekit_exe):
        if _netsh(*args) != 0:
            raise RuntimeError(f"netsh could not add firewall rule {args[2][5:]} (run as administrator)")


def remove_helper_rules() -> None:
    for n in HELPER_NAMES:
        _netsh("delete", "rule", f"name={n}")  # rc 1 when absent: fine


def mac_add_apps(apps: list[str]) -> None:
    """Root (install_mac.py): allow the helper's python + livekit-server when the macOS Firewall is on."""
    if not _on(_out([SOCKETFILTERFW, "--getglobalstate"])):
        return
    for app in apps:
        for flag in ("--add", "--unblockapp"):
            if _run([SOCKETFILTERFW, flag, app]) != 0:
                raise RuntimeError(f"socketfilterfw {flag} {app} failed (run with sudo)")


def rules_present(cfg: Config) -> bool:
    if MAC:
        return mac_status(cfg)[0]
    if os.name != "nt":  # ponytail: Linux (ufw) is Phase 3
        return True
    # ponytail: checks the rules exist, not that their ports still match the config
    return all(_netsh("show", "rule", f"name={n}") == 0 for n in NAMES)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("add", "remove"):
        print("usage: python -m relay.firewall add|remove <config.json>", file=sys.stderr)
        return 1
    if argv[0] == "add":
        add_rules(load_config(Path(argv[1])))
    else:
        remove_rules()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
