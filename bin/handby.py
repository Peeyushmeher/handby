"""The product CLI (name from relay.naming): init | pair | up | restart | status | doctor | key | devices | revoke | speak | show |
uninstall.

Exit codes: 0 ok, 1 user error / something to fix, 2 relay down.
Secrets (.env, tls/key.pem) are written owner-only and never printed. P6: the phones, the LiveKit secret and
livekit-server itself belong to the safety helper (relay/helper), never to this CLI.
"""
from __future__ import annotations

import argparse
import dataclasses
import getpass
import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from relay.agents import load_presets  # noqa: E402
from relay.config import AgentConfig, Config, NetworkConfig, env_path, home_dir, load_config, save_config  # noqa: E402
from relay.naming import APP_NAME, APP_SLUG  # noqa: E402
from relay.pairing import pair_link  # noqa: E402
from relay.render import render_rules  # noqa: E402
from relay.setup import is_trusted, trust_folder  # noqa: E402
from relay.tls import ensure_cert, write_private  # noqa: E402

WIN = os.name == "nt"
MAC = sys.platform == "darwin"
# the Mac app (App Store or standalone) puts no `tailscale` on PATH unless its CLI is installed
TAILSCALE_APP = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
TAILSCALE_WIN = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
TAILSCALE_MAC_DOWNLOAD = "https://tailscale.com/download/mac"
# inferred: each vendor's own npm/pip package; printed only, never run by us
INSTALL_HINTS = {
    "claude": "npm install -g @anthropic-ai/claude-code   (then run `claude` once to log in)",
    "codex": "npm install -g @openai/codex   (then run `codex` once to log in)",
    "gemini": "npm install -g @google/gemini-cli",
    "aider": "python -m pip install aider-install && aider-install",
    "opencode": "npm install -g opencode-ai",
}
TRADEOFFS = {
    "tailscale": "works from anywhere; needs the Tailscale app on this PC and the phone (suggested)",
    "lan": "home Wi-Fi only, a trusted home network only (on shared Wi-Fi use Tailscale); no extra app; "
           "the phone must be on the same network",
}
MODEL_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")


# ---------- small helpers ----------

def _home(args) -> Path:
    return Path(args.home) if getattr(args, "home", None) else home_dir()


def _cfg(args=None) -> Config:
    home = _home(args) if args is not None else home_dir()
    return load_config(Path(os.environ["BV_CONFIG"]) if os.environ.get("BV_CONFIG") else home / "config.json")


def env_names(path: Path) -> set[str]:
    """Key names of a dotenv file. Values are never returned."""
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ")
        if line and not line.startswith("#") and "=" in line:
            out.add(line.split("=", 1)[0].strip())
    return out


def env_values(path: Path) -> dict[str, str]:
    d = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
    return d


def set_env_key(path: Path, name: str, value: str) -> None:
    lines = [l for l in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
             if l.split("=", 1)[0].strip() != name]
    write_private(path, ("\n".join(lines + [f"{name}={value}"]) + "\n").encode())


def listening(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def lan_ipv4() -> str:
    """IPv4 of the default-route interface. UDP connect sends no packet."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1, never routed anywhere real
            return s.getsockname()[0]
        except OSError:
            return ""


def tailscale_exe() -> str:
    for p in (TAILSCALE_APP, TAILSCALE_WIN):  # right after a silent install, PATH in this process is stale
        if p.exists():
            return shutil.which("tailscale") or str(p)
    return shutil.which("tailscale") or "tailscale"


# --- O-0117: defaults instead of questions; Tailscale installed silently with one login ---

def default_user_name(current: str, login: str) -> str:
    """An earlier answer wins; else the first part of the OS login ("ana.lee" -> "Ana")."""
    if current and current != "you":
        return current
    first = re.split(r"[._\s-]", login.strip())[0] if login.strip() else ""
    return first.capitalize() if first else current


def detect_agent(presets: dict, which=shutil.which) -> str:
    """The first preset whose CLI is installed (claude, codex, ...); else claude, and init says how to install it."""
    for k, p in presets.items():
        if k != "custom" and p.get("first") and which(p["first"][0]):
            return k
    return "claude"


# O-0135: Anthropic's official native installer (code.claude.com/docs/en/setup, checked 2026-11-26): no admin on
# Windows; TLS 1.2 forced first for older Windows 10 (the troubleshooting page's fix). It installs to ~/.local/bin.
CLAUDE_INSTALL = {
    True: ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
           "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; "
           "irm https://claude.ai/install.ps1 | iex"],
    False: ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"],
}


def claude_native(home: Path, *, win: bool) -> Path:
    return home / ".local" / "bin" / ("claude.exe" if win else "claude")


def agent_plans(presets: dict, *, win: bool, home: Path, which=None) -> list[tuple[str, str]]:
    """[(preset, its executable)] for every installed agent with a browser sign-in (Claude Code, Codex), also a
    just-installed Claude Code that isn't on this process's PATH yet."""
    which = which or shutil.which
    found = []
    for k, p in presets.items():
        if k != "custom" and p.get("first") and p.get("signin"):
            exe = which(p["first"][0])
            if not exe and p["first"][0] == "claude" and claude_native(home, win=win).exists():
                exe = str(claude_native(home, win=win))
            if exe:
                found.append((k, exe))
    return found


def agent_plan(presets: dict, *, win: bool, home: Path, which=None) -> tuple[str, str | None]:
    """The first of agent_plans(); ("", None) = none installed."""
    return (agent_plans(presets, win=win, home=home, which=which) or [("", None)])[0]


def agent_run(argv: list[str], interactive: bool = False, quiet: bool = False) -> int:
    # quiet: a sign-in status check; only its exit code matters (its output can show the account's email)
    kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if quiet else {}
    try:
        return subprocess.run(argv, **kw).returncode
    except OSError as e:
        print(f"could not run {argv[0]}: {e}")
        return 1


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _on_path(d: str) -> None:
    """So init / doctor / the relay started by this same install run find a just-installed program."""
    if d and d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")


# Codex: OpenAI's documented install is `npm install -g @openai/codex`, so it needs Node.js (LTS) first.
NODE_INSTALL = {True: ["winget", "install", "-e", "--id", "OpenJS.NodeJS.LTS", "--silent",
                       "--accept-package-agreements", "--accept-source-agreements"],
                False: ["brew", "install", "node"]}
NODE_WIN_DIR = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs"
CODEX_INSTALL = ["npm", "install", "-g", "@openai/codex"]


def _npm() -> str | None:
    if shutil.which("npm"):
        return shutil.which("npm")
    return str(NODE_WIN_DIR / "npm.cmd") if WIN and (NODE_WIN_DIR / "npm.cmd").exists() else None


def _yes(q: str) -> bool:
    return _interactive() and input(q).strip().lower() in ("", "y", "yes")


def install_codex(yes: bool) -> bool:
    """Node.js LTS if missing (asks first unless --yes), then OpenAI's npm package. True = `codex` is on PATH."""
    if not _npm():
        if not WIN and not shutil.which("brew"):
            print("Codex needs Node.js: install it from https://nodejs.org (LTS), then run the installer again.")
            return False
        how = "winget" if WIN else "Homebrew"
        if not yes and not _yes(f"Codex needs Node.js. Install Node.js LTS now (with {how})? [Y/n] "):
            print("Skipped. Install Node.js LTS from https://nodejs.org (LTS) and run the installer again.")
            return False
        print("Installing Node.js LTS...", flush=True)
        agent_run(NODE_INSTALL[WIN])
        if WIN:
            _on_path(str(NODE_WIN_DIR))
    npm = _npm()
    if not npm:
        print("Node.js did not install. Install it from https://nodejs.org (LTS), then run the installer again.")
        return False
    print("Installing Codex (OpenAI's npm package @openai/codex)...", flush=True)
    if agent_run([npm, *CODEX_INSTALL[1:]]) != 0:
        print(f"Codex did not install. Run this in a new window, then the installer again:\n  {' '.join(CODEX_INSTALL)}")
        return False
    try:  # npm's global folder: %APPDATA%\npm on Windows, <prefix>/bin elsewhere; often not on PATH yet
        prefix = subprocess.run([npm, "prefix", "-g"], capture_output=True, text=True, timeout=60).stdout.strip()
        if prefix:
            _on_path(prefix if WIN else str(Path(prefix) / "bin"))
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not shutil.which("codex"):
        print(f"Codex did not install. Run this in a new window, then the installer again:\n  {' '.join(CODEX_INSTALL)}")
        return False
    return True


def install_claude() -> bool:
    cmd = CLAUDE_INSTALL[WIN]
    print("Installing Claude Code (Anthropic's official installer)...", flush=True)
    if agent_run(cmd) != 0 or not claude_native(Path.home(), win=WIN).exists() and not shutil.which("claude"):
        print(f"Claude Code did not install. Run this in a new window, then the installer again:\n  {cmd[-1]}")
        return False
    return True


CHOICES = ("claude", "codex")  # what the installer offers to install when no agent is here


def choose_agent(found: list[tuple[str, str]], presets: dict, want: str | None, yes: bool) -> str | None:
    """Which agent to use: --agent wins; several installed -> pick one (Enter = the first); one -> that one;
    none -> offer Claude or ChatGPT (Codex), Enter = Claude. None = nothing chosen."""
    if want:
        return want
    name = lambda k: presets[k].get("name", k)  # noqa: E731
    if len(found) == 1:
        print(f"Using {name(found[0][0])}: the AI installed on this computer.")
        return found[0][0]
    if found:
        if not _interactive():
            print(f"Using {name(found[0][0])} (also installed: {', '.join(name(k) for k, _ in found[1:])}).")
            return found[0][0]
        print("These AIs are installed on this computer. Which one should answer your phone?")
        keys = [k for k, _ in found]
    else:
        if not _interactive():
            if yes:
                return "claude"
            print("No AI agent found. Install Claude Code or Codex, then run the installer again:\n"
                  f"  {CLAUDE_INSTALL[WIN][-1]}\n  {' '.join(CODEX_INSTALL)}")
            return None
        print("No AI agent found. Which AI do you use?")
        keys = list(CHOICES)
    for i, k in enumerate(keys, 1):
        print(f"  {i}) {name(k)}")
    while True:
        ans = input("Type a number and press Enter [1]: ").strip()
        if ans in ("", "1"):
            return keys[0]
        if ans.isdigit() and 1 <= int(ans) <= len(keys):
            return keys[int(ans) - 1]
        if ans.lower() in ("n", "no", "q"):
            return None
        print(f"Type a number from 1 to {len(keys)}.")


AGENT_CHOICE = "agent-choice"  # <home>/agent-choice: setup-agent's pick; init uses it once, then deletes it


def cmd_setup_agent(a) -> int:
    """Installer step: an AI agent on this computer, signed in. Offers what is installed (or to install Claude Code
    or Codex), then its browser sign-in. 0 = ready; 1 = a step is left for the person (said plainly)."""
    home = Path.home()
    presets = load_presets()
    want = getattr(a, "agent", None)
    if want and want not in CHOICES:
        print(f"--agent wants one of: {', '.join(CHOICES)}")
        return 1
    found = agent_plans(presets, win=WIN, home=home)
    agent = choose_agent(found, presets, want, a.yes)
    if not agent:
        print("Skipped: no AI agent set up. Run the installer again when you want one.")
        return 1
    if getattr(a, "home", None):
        try:
            Path(a.home).mkdir(parents=True, exist_ok=True)
            (Path(a.home) / AGENT_CHOICE).write_text(agent, encoding="utf-8")
        except OSError as e:
            print(f"could not save the choice ({e}): run  {APP_SLUG} init --agent {agent}")
    exe = dict(found).get(agent)
    if not exe:
        # picking it from the menu is the yes; --agent alone still asks (unless --yes)
        if agent == "codex":
            ok = install_codex(a.yes)  # it asks before installing Node.js (a system-wide program)
        else:
            ok = (a.yes or not want or _yes("Install Claude Code now (Anthropic's official installer)? [Y/n] ")) \
                and install_claude()
        exe = dict(agent_plans(load_presets(), win=WIN, home=home)).get(agent) if ok else None
        if not exe:
            return 1
    _on_path(str(Path(exe).parent))
    si, label = presets[agent]["signin"], presets[agent].get("name", agent)
    login = f"{presets[agent]['first'][0]} {' '.join(si['login'])}"
    if agent_run([exe, *si["status"]], quiet=True) == 0:
        print(f"{label} is installed and signed in.")
        return 0
    if not _interactive():
        print(f"{label} needs signing in once: open a new window and run  {login}")
        return 1
    print(f"A browser window opens now: sign in with {si['account']}, then come back here.", flush=True)
    if agent_run([exe, *si["login"]], interactive=True) != 0:
        print(f"Not signed in yet. Later, open a new window and run  {login}")
        return 1
    return 0


def tailscale_plan(*, win: bool, installed: bool, online: bool, brew: bool) -> list[list[str]]:
    """Commands that get this computer onto the tailnet with one human action: logging in once in the browser
    (Windows: `tailscale up` prints the link; Mac: the Tailscale app shows its login)."""
    steps = []
    if not installed:
        if win:
            steps.append(["winget", "install", "-e", "--id", "Tailscale.Tailscale", "--silent",
                          "--accept-package-agreements", "--accept-source-agreements"])
        elif brew:
            steps.append(["brew", "install", "--cask", "tailscale"])
        else:
            return [["open", TAILSCALE_MAC_DOWNLOAD]]  # no Homebrew: the download page, one click
    if not online:
        steps.append(["tailscale", "up"] if win else ["open", "-a", "Tailscale"])
    return steps


def login_url(out: str) -> str | None:
    m = re.search(r"https://login.tailscale.com/\S+", out)
    return m.group(0) if m else None


def ensure_tailscale(wait_s: float = 300) -> str:
    """Install Tailscale if missing (silently), get the one login done, return this PC's tailnet IP ("" if not)."""
    import webbrowser
    installed = shutil.which("tailscale") is not None or TAILSCALE_APP.exists() or TAILSCALE_WIN.exists()
    brew = not WIN and shutil.which("brew") is not None
    for argv in tailscale_plan(win=WIN, installed=installed, online=bool(tailscale_ip()), brew=brew):
        if argv[:2] == ["tailscale", "up"]:
            print("Tailscale: log in once in the browser window that opens (the same account as on your phone).")
            p = subprocess.Popen([tailscale_exe(), "up"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in p.stdout:  # it prints the login link, then waits until the login is done
                if url := login_url(line):
                    print(f"  {url}")
                    webbrowser.open(url)
            p.wait()
        else:
            print("Tailscale:", " ".join(argv))
            subprocess.run(argv)
            if argv[0] == "open":
                print("Tailscale: log in in its window (the same account as on your phone). Waiting...")
    end = time.monotonic() + wait_s
    while not (ip := tailscale_ip()) and time.monotonic() < end:
        time.sleep(3)
    return ip


def mac_platform_issue(machine: str, version: str) -> str | None:
    """None if this Mac can run the pinned stack: onnxruntime 1.32 / cryptography 50 ship arm64-only
    macOS wheels, and livekit-server 1.13.11 exists only as Homebrew's macOS 15+ arm64 bottle."""
    if machine != "arm64":
        return f"this Mac is {machine or 'unknown'}: {APP_NAME} needs Apple Silicon (M1 or newer)"
    try:
        major = int(version.split(".")[0])
    except ValueError:
        major = 0
    if major < 15:
        return f"macOS {version or 'unknown'}: {APP_NAME} needs macOS 15 (Sequoia) or newer"
    return None


def certs_issue(cafile: str | None, capath: str | None, env: dict) -> str | None:
    """python.org's Python ships no CA certificates until its Install Certificates.command runs;
    without them the relay cannot open Deepgram's TLS socket."""
    if env.get("SSL_CERT_FILE") and Path(env["SSL_CERT_FILE"]).is_file():
        return None
    if (cafile and Path(cafile).is_file()) or (capath and Path(capath).is_dir() and any(Path(capath).iterdir())):
        return None
    return ('Python has no CA certificates: run "/Applications/Python 3.13/Install Certificates.command" '
            "(python.org Python), then doctor again")


def tailscale_ip() -> str:
    try:
        r = subprocess.run([tailscale_exe(), "ip", "-4"], capture_output=True, text=True, timeout=15)
        return r.stdout.split()[0] if r.returncode == 0 and r.stdout.split() else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def network_category(host: str) -> str | None:
    """Windows network profile ("Public"/"Private"/"DomainAuthenticated") of the interface holding `host`."""
    if not WIN:
        return None
    try:
        ip = str(ipaddress.ip_address(host))  # validated: safe inside the PowerShell string
    except ValueError:
        return None
    ps = (f"(Get-NetConnectionProfile -InterfaceIndex (Get-NetIPAddress -IPAddress '{ip}' -ErrorAction Stop)"
          ".InterfaceIndex -ErrorAction Stop).NetworkCategory")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() or None if r.returncode == 0 else None


def agent_version(exe: str) -> str | None:
    """First line of `<agent> --version`, or None if it fails (a broken install)."""
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = (r.stdout or r.stderr).strip().splitlines()
    return lines[0][:80] if r.returncode == 0 and lines else None


def agent_argv0(cfg: Config) -> str:
    return cfg.agent.cmd[0] if cfg.agent.preset == "custom" else load_presets()[cfg.agent.preset]["first"][0]


def find_livekit(cfg: Config) -> Path | None:
    name = "livekit-server.exe" if WIN else "livekit-server"
    for p in (os.environ.get("BV_LIVEKIT_SERVER"), cfg.home / "bin" / name, ROOT / "bin" / name):
        if p and Path(p).is_file():
            return Path(p)
    w = shutil.which("livekit-server")
    return Path(w) if w else None


def path_with(d: str, current: str) -> str | None:
    """The user PATH with `d` appended, or None if it is already there."""
    parts = [p for p in current.split(os.pathsep) if p]
    if any(os.path.normcase(p.rstrip("\\/")) == os.path.normcase(d.rstrip("\\/")) for p in parts):
        return None
    return os.pathsep.join(parts + [d])


def add_to_user_path(d: Path) -> None:
    if not WIN:  # macOS: zsh is the login shell; ~/.zprofile is read by every new Terminal window
        prof, line = Path.home() / ".zprofile", f'export PATH="{d}:$PATH"'
        old = prof.read_text(encoding="utf-8") if prof.exists() else ""
        if line not in old:
            with prof.open("a", encoding="utf-8") as f:
                f.write(("" if not old or old.endswith("\n") else "\n") + f"# {APP_NAME}\n{line}\n")
            print(f"Added {d} to your PATH in {prof} (new terminals see it).")
        return
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_READ | winreg.KEY_WRITE) as k:
        try:
            cur, typ = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            cur, typ = "", winreg.REG_EXPAND_SZ
        new = path_with(str(d), cur)
        if new is None:
            return
        winreg.SetValueEx(k, "Path", 0, typ, new)
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 5000, None)
    print(f"Added {d} to your user PATH (new terminals see it).")


def remove_from_user_path(d: Path) -> bool:
    """Undo add_to_user_path. True if something was removed."""
    if not WIN:
        prof = Path.home() / ".zprofile"
        if not prof.exists():
            return False
        old = prof.read_text(encoding="utf-8")
        new = old.replace(f'# {APP_NAME}\nexport PATH="{d}:$PATH"\n', "").replace(f'export PATH="{d}:$PATH"\n', "")
        if new != old:
            prof.write_text(new, encoding="utf-8")
        return new != old
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
        try:
            cur, typ = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            return False
        keep = [p for p in cur.split(os.pathsep)
                if p and os.path.normcase(p.rstrip("\\/")) != os.path.normcase(str(d).rstrip("\\/"))]
        if os.pathsep.join(keep) == cur.strip(os.pathsep):
            return False
        winreg.SetValueEx(k, "Path", 0, typ, os.pathsep.join(keep))
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 5000, None)
    return True


# ---------- init ----------

def write_shims(home: Path) -> None:
    """<home>/bin/{speak,show,<slug>} -> this CLI, with BV_HOME = that home (so ports come from its config)."""
    b = home / "bin"
    b.mkdir(parents=True, exist_ok=True)
    py, me = sys.executable, Path(__file__).resolve()
    for name, sub in (("speak", "speak"), ("show", "show"), (APP_SLUG, "")):
        if WIN:
            body = (f'@echo off\r\nsetlocal\r\nset "BV_HOME=%~dp0.."\r\n'
                    f'"{py}" "{me}" {sub + " " if sub else ""}%*\r\n')
            try:  # cmd.exe parses .cmd files in the OEM code page
                import ctypes
                data = body.encode(f"cp{ctypes.windll.kernel32.GetOEMCP()}")
            except (UnicodeEncodeError, LookupError):
                data = ("@chcp 65001 >nul\r\n" + body).encode("utf-8")
            (b / f"{name}.cmd").write_bytes(data)
        else:
            p = b / name
            p.write_text(f'#!/bin/sh\nBV_HOME="$(cd "$(dirname "$0")/.." && pwd)" exec "{py}" "{me}" '
                         f'{sub + " " if sub else ""}"$@"\n', encoding="utf-8")
            p.chmod(0o755)


def _ask(prompt: str, default: str) -> str:
    v = input(f"{prompt} [{default}]: ").strip()
    return v or default


def cmd_init(a) -> int:
    home = _home(a)
    cfgfile = home / "config.json"
    # O-0208 D1: new installs talk on this computer too (the main screen is talking); an existing config keeps its value
    base = load_config(cfgfile) if cfgfile.exists() else Config(home=home, pc_voice=True)
    presets = load_presets()
    ia = not a.non_interactive

    first_run = not cfgfile.exists()
    try:
        login = getpass.getuser()
    except Exception:
        login = ""
    name_default = default_user_name(base.user_name, login)
    name = a.name or (_ask("Your name", name_default) if ia else name_default)
    chose = home / AGENT_CHOICE  # the installer's setup-agent step: what the person picked (or installed)
    picked = chose.read_text(encoding="utf-8").strip() if chose.exists() else ""
    chose.unlink(missing_ok=True)
    agent = a.agent or (picked if picked in presets else "") or (
        detect_agent(presets) if first_run else base.agent.preset)
    if ia and not a.agent:
        print("Coding agents:")
        for k, p in presets.items():
            found = "custom command" if k == "custom" else ("found" if shutil.which(p["first"][0]) else "not installed")
            print(f"  {k:9} {p['status']:12} {found}")
        agent = _ask("Agent", agent)
    if agent not in presets:
        print(f"unknown agent {agent!r}; choose one of: {', '.join(presets)}", file=sys.stderr)
        return 1
    cmd = json.loads(a.agent_cmd) if a.agent_cmd else (base.agent.cmd if agent == "custom" else [])
    if agent == "custom" and not cmd and ia:
        cmd = json.loads(_ask('Agent command as a JSON list, e.g. ["mytool","--stdin"]', "[]"))
    if agent == "custom" and not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
        print('custom agent needs --agent-cmd as a JSON list, e.g. \'["python","agent.py"]\'', file=sys.stderr)
        return 1
    if agent != "custom" and not shutil.which(presets[agent]["first"][0]):
        print(f"{agent} is not installed. Install it with: {INSTALL_HINTS.get(agent, 'its vendor installer')}")

    mode = a.network or base.network.mode
    if ia and not a.network:
        for k, t in TRADEOFFS.items():
            print(f"  {k:9} {t}")
        mode = _ask("Network", mode)
    if mode not in TRADEOFFS:
        print(f"unknown network {mode!r}; use tailscale or lan", file=sys.stderr)
        return 1
    host = a.host or (base.network.host if mode == base.network.mode else "") or (
        tailscale_ip() if mode == "tailscale" else lan_ipv4())
    if not host and mode == "tailscale":
        host = ensure_tailscale()  # O-0117: install + one browser login instead of a separate install step
    if ia and not a.host:
        host = _ask("This PC's address the phone will use", host)
    if not host or host in ("0.0.0.0", "::"):
        print("no host: pass --host (tailnet name/IP, or this PC's LAN IP)", file=sys.stderr)
        return 1

    ports = (base.livekit_port, base.speak_port, base.token_port)
    if a.ports:
        try:
            ports = tuple(int(x) for x in a.ports.split(","))
            assert len(ports) == 3
        except (ValueError, AssertionError):
            print("--ports wants three numbers: livekit,speak,token (e.g. 7880,8787,8788)", file=sys.stderr)
            return 1

    cfg = dataclasses.replace(
        base, home=home, user_name=name,
        agent=dataclasses.replace(base.agent if base.agent.preset == agent else AgentConfig(cwd=base.agent.cwd),
                                  adapter="headless" if base.agent.adapter != "herdr" else "herdr",
                                  preset=agent, cmd=cmd if agent == "custom" else [],
                                  **({"cwd": Path(a.agent_dir).expanduser().resolve()} if a.agent_dir else {})),
        # ponytail: LAN signalling is plain ws (Task 0 step 5: no pinned wss in the LiveKit SDK) -> 2-minute tokens (O-0138 M4)
        network=NetworkConfig(mode=mode, host=host,
                              public_livekit_url=f"ws://{host}:{ports[0]}" if mode == "lan" else ""),
        livekit_port=ports[0], speak_port=ports[1], token_port=ports[2])
    try:
        save_config(cfg, cfgfile)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    cfg = load_config(cfgfile)

    envf = env_path(cfg)
    if ia:
        have = "DEEPGRAM_API_KEY" in env_names(envf)
        key = getpass.getpass("Deepgram API key" + (" (Enter keeps the current one)" if have else "") + ": ").strip()
        if key:
            set_env_key(envf, "DEEPGRAM_API_KEY", key)
    elif envf.exists():
        write_private(envf, envf.read_bytes())  # re-apply owner-only
    if mode == "lan":
        ensure_cert(home / "tls", host)
    rules = render_rules(cfg, presets[agent])
    if agent == "claude":  # else Claude Code ignores the folder's settings (speak/show allow-list)
        try:
            if trust_folder(cfg.agent.cwd):
                print(f"Trusted {cfg.agent.cwd} for Claude Code")
        except (OSError, ValueError) as e:
            print(f"could not mark {cfg.agent.cwd} trusted for Claude Code: {e}", file=sys.stderr)
    write_shims(home)
    if a.add_to_path or (ia and _ask(f"Add {home / 'bin'} to your PATH? (y/n)", "y").lower().startswith("y")):
        add_to_user_path(home / "bin")
    print(f"Note: {agent} gets full access to this computer. It can read, change and delete your files and run any "
          "command, and anyone who can talk through your paired phone can ask it to.")
    print(f"{APP_NAME} set up in {home}\n  agent: {agent} (rules: {rules})\n  network: {mode} {host}\n"
          f"Next: `{APP_SLUG} doctor`, `{APP_SLUG} up`, then `{APP_SLUG} pair`.")
    return 0


# ---------- relay calls (loopback) ----------

def _post(cfg: Config, route: str, payload: dict, timeout: float = 10) -> dict:
    from relay.config import local_headers  # O-0138 final A2: the install's token
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.speak_port}{route}", data=json.dumps(payload).encode(),
                                 headers=local_headers(cfg.home))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def own_relay(cfg: Config) -> bool:
    """True if a relay answers on speak_port. POST /revoke {} is refused with a 400 naming device_id: no side effect."""
    try:
        _post(cfg, "/revoke", {}, timeout=2)
    except urllib.error.HTTPError as e:
        return e.code == 400 and b"device_id" in e.read()
    except (OSError, ValueError):
        return False
    return False


def _relay_call(cfg: Config, route: str, payload: dict, timeout: float = 10) -> tuple[int, dict | None]:
    try:
        return 0, _post(cfg, route, payload, timeout=timeout)
    except urllib.error.HTTPError as e:
        print(f"relay error {e.code}: {e.read().decode(errors='replace')[:300]}", file=sys.stderr)
        return 1, None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (ConnectionRefusedError, ConnectionResetError, TimeoutError, socket.timeout)):
            print(f"{APP_NAME} relay not running (start it with `{APP_SLUG} up`)", file=sys.stderr)
            return 2, None
        raise


def cli_helper(cfg: Config, connect_wait: float = 5):
    """The safety helper over its pipe/socket, or None in in-process mode (then only the running relay has it:
    relay.helper.client.connect would start a second core with its own web site and livekit)."""
    from relay.helper_api import read_mode
    mode = read_mode(cfg.home)
    if mode["mode"] not in ("service", "daemon"):
        return None
    from relay.helper.client import HelperClient
    return HelperClient(mode["addr"], mode.get("server_sid"), connect_wait=connect_wait)


def relay_status(cfg: Config) -> dict | None:
    """The running relay's /setup/status (devices, stopped, code_at...), or None."""
    try:
        from relay.config import local_headers
        with urllib.request.urlopen(urllib.request.Request(setup_url(cfg) + "/status", headers=local_headers(cfg.home)),
                                    timeout=30) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def phones(cfg: Config) -> list[dict] | None:
    """[{device_id, name, added}] from the relay, else the helper; None = neither answers."""
    st = relay_status(cfg) if own_relay(cfg) else None
    if st is not None:
        return [{"device_id": d["id"], "name": d.get("name", ""), "added": d.get("added", 0)}
                for d in st.get("devices") or []]
    h = cli_helper(cfg)
    if h is None:
        return None
    try:
        return h.call("status", {})["devices"]
    except Exception as e:
        print(f"safety helper: {e}", file=sys.stderr)
        return None


def cmd_speak(a) -> int:
    rc, out = _relay_call(_cfg(), "/speak", {"text": " ".join(a.text), "reply": a.reply})
    if out is not None:
        print(f"queued {out.get('queued')}")
    return rc


def cmd_show(a) -> int:
    rc, out = _relay_call(_cfg(), "/show", {"path": str(Path(a.path).resolve()), "caption": " ".join(a.caption)})
    if out is not None:
        phone = "phone connected" if out.get("phone") else "phone away, sends on next connect"
        print(f"queued {out.get('queued')} ({phone})")
    return rc


def setup_url(cfg: Config) -> str:
    return f"http://127.0.0.1:{cfg.speak_port}/setup"


def panel_url(cfg: Config) -> str:
    """What the browser opens: the setup page + the install's token in the fragment (never sent over the network;
    the page's JS reads it and sends it as a header). Printed URLs stay plain (O-0138 final A2)."""
    from relay.config import local_token
    return f"{setup_url(cfg)}#t={local_token(cfg.home)}"


def cmd_pair(a) -> int:
    since = time.time() - 1
    rc = _pair(a)
    if rc or not getattr(a, "wait_paired", 0):
        return rc
    cfg = _cfg()
    got = wait_paired(cfg, since, a.wait_paired)
    if got == "paired":
        print("phone paired")
        return 0
    if got == "no_page":
        print(f"the setup page did not load in a browser, so there is no code to scan: open {setup_url(cfg)} "
              f"on this computer, then run this again", file=sys.stderr)
        return 3
    print(f"no phone paired within {a.wait_paired:g} s", file=sys.stderr)
    return 1


def _pair(a) -> int:
    cfg = _cfg()
    if a.wait:  # right after install: the login item is still starting the relay
        for _ in range(int(a.wait * 2)):
            if own_relay(cfg):
                break
            time.sleep(0.5)
    if not (a.terminal or a.print_json):
        import webbrowser
        if own_relay(cfg) and webbrowser.open(panel_url(cfg)):
            print(f"Opened the {APP_NAME} setup page: {setup_url(cfg)}\nScan the code there with the iPhone camera.")
            return 0
    # O-0138 M1: with a phone already paired, the relay first asks it for Face ID (up to 2 minutes)
    rc, d = _relay_call(cfg, "/pair-code", {}, timeout=150)
    if d is None:
        return rc
    link = pair_link(cfg.network.mode, d["url"], d["code"], d.get("fp") or "", socket.gethostname())
    if a.print_json:
        print(json.dumps({"url": d["url"], "code": d["code"], "fp": d.get("fp") or "", "link": link}))
        return 0
    import qrcode
    qr = qrcode.QRCode(border=1)
    qr.add_data(link)
    qr.print_ascii(out=sys.stdout, invert=True)
    print(f"\nScan this with the {APP_NAME} app (one use, expires in 10 minutes):\n{link}")
    return 0


def cmd_devices(a) -> int:
    devs = phones(_cfg())
    if devs is None:
        print(f"{APP_NAME} not running (start it with `{APP_SLUG} up`)", file=sys.stderr)
        return 2
    if not devs:
        print(f"no paired phone (run `{APP_SLUG} pair`)")
    for d in devs:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(d.get("added", 0)))
        print(f"{d['device_id']}  {d.get('name', '')}  paired {when}")
    return 0


def cmd_revoke(a) -> int:
    cfg = _cfg()
    if listening(cfg.speak_port):  # the running relay holds the live DeviceStore and cuts the phone off now
        rc, out = _relay_call(cfg, "/revoke", {"device_id": a.device_id})
        if out is None:
            return rc
        if out.get("pending"):  # re-test F1: a phone with Face ID is asked first
            print(out.get("message", "the phone was asked first"))
            return 0
        done = bool(out.get("revoked"))
    else:  # no relay: the helper itself (a phone with Face ID must say yes: needs the relay; or `admin revoke`)
        h = cli_helper(cfg)
        if h is None:
            print(f"{APP_NAME} not running (start it with `{APP_SLUG} up`)", file=sys.stderr)
            return 2
        from relay.helper_api import HelperError
        try:
            out = h.call("revoke", {"device_id": a.device_id})
        except HelperError as e:
            if e.code == "needs_approval":  # review M2: the phone's yes (start the relay so it is asked), or admin
                print(f"The phone must confirm with Face ID: start {APP_NAME} (`{APP_SLUG} up`) and run this again. "
                      f"Lost the phone? `{APP_SLUG} admin revoke {a.device_id}` (needs admin).")
                return 0
            if e.code == "forbidden":  # review M1: no key on that phone
                print(f"{e.msg}", file=sys.stderr)
                return 1
            if e.code != "not_found":
                raise
            out = {}
        done = bool(out.get("revoked"))
    if not done:
        print(f"no device {a.device_id!r} (see `{APP_SLUG} devices`)", file=sys.stderr)
        return 1
    print(f"revoked {a.device_id}")
    return 0


def status_dict(cfg: Config) -> dict:
    """running / paired / connected, for people and agents. `connected` needs the running relay."""
    running = own_relay(cfg)
    st = relay_status(cfg) if running else None
    devs = ([{"name": d.get("name", "")} for d in st.get("devices") or []] if st is not None
            else phones(cfg) or [])
    return {"running": running, "paired": bool(devs), "connected": bool(st and st.get("connected")),
            "phone": devs[0].get("name", "") if devs else "", "mode": cfg.network.mode,
            "host": cfg.network.host, "agent": cfg.agent.preset, "agent_dir": str(cfg.agent.cwd),
            "setup_url": setup_url(cfg)}


def cmd_status(a) -> int:
    st = status_dict(_cfg())
    if a.json:
        print(json.dumps(st))
    else:
        print(f"{APP_NAME} " + ("running" if st["running"] else f"not running (start it with `{APP_SLUG} up`)"))
        print("phone: " + (f"{st['phone'] or 'paired'}, " + ("connected" if st["connected"] else "not connected")
                           if st["paired"] else f"none paired (run `{APP_SLUG} pair`)"))
        print(f"agent: {st['agent']} in {st['agent_dir']}\nnetwork: {st['mode']} {st['host']}")
    return 0 if st["running"] else 2


def cmd_restart(a) -> int:
    """Reload config and keys. The relay exits on POST /setup/restart and `up` (the login item) starts it again."""
    cfg = _cfg()
    if not own_relay(cfg):
        return cmd_up(a)
    try:
        from relay.config import local_headers
        urllib.request.urlopen(urllib.request.Request(setup_url(cfg) + "/restart", data=b"{}", method="POST",
                                                      headers=local_headers(cfg.home)),
                               timeout=5)
    except (OSError, ValueError):
        pass
    for _ in range(40):  # wait for the old relay to go
        if not own_relay(cfg):
            break
        time.sleep(0.25)
    for _ in range(60):  # `up` starts it again after 3 s
        if own_relay(cfg):
            print(f"{APP_NAME} restarted")
            return 0
        time.sleep(0.5)
    return cmd_up(a)  # nothing supervised it (relay started by hand): start `up`


# O-0117: Deepgram's official CLI (pypi.org/project/deepctl, github.com/deepgram/cli, MIT), pinned, in its own venv
# so its dependencies never touch ours. `dg login` = browser sign-in with a one-time code (sign-up from there).
DEEPCTL_VERSION = "0.5.0"


def deepctl_install(tools: Path, python: str = sys.executable) -> list[list[str]]:
    venv = tools / "deepgram"
    vpy = venv / ("Scripts/python.exe" if WIN else "bin/python")
    return [[python, "-m", "venv", str(venv)], [str(vpy), "-m", "pip", "install", "-q", f"deepctl=={DEEPCTL_VERSION}"]]


def deepctl_exe(tools: Path) -> Path:
    return tools / "deepgram" / ("Scripts/dg.exe" if WIN else "bin/dg")


def deepgram_browser_key(dg: str, run, save, label: str) -> bool:
    """Browser login, create a key, save it, log the CLI out. run(argv, capture) -> (rc, stdout).
    The key goes from the CLI's JSON straight to save(): never printed, never on a command line."""
    if run([dg, "login"], timeout=DEEPGRAM_LOGIN_S)[0] != 0:
        return False
    rc, out = run([dg, "-o", "json", "keys", "--create", "--comment", label], capture=True)
    try:
        key = json.loads(out)["created_key"]["key"] if rc == 0 else ""
    except (ValueError, KeyError, TypeError):
        key = ""
    run([dg, "logout"])  # drop the CLI's own time-limited login; the saved key is all we keep
    if not isinstance(key, str) or not key.strip():
        return False
    save(key.strip())
    return True


DEEPGRAM_LOGIN_S = 180  # O-0135: `dg login` waited until Deepgram's own timeout; after this the setup page asks


def _run(argv, capture=False, timeout=None):
    try:
        r = subprocess.run(argv, capture_output=capture, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"Deepgram: {'gave up after ' + str(timeout) + ' s' if isinstance(e, subprocess.TimeoutExpired) else e}")
        return 1, ""
    return r.returncode, (r.stdout if capture else "")


def key_by_browser(cfg: Config) -> int:
    envf = env_path(cfg)
    tools = cfg.home / "tools"
    dg = deepctl_exe(tools)
    if not dg.exists():
        print("Deepgram: installing Deepgram's own command-line tool (deepctl, pinned)...")
        for argv in deepctl_install(tools):
            if subprocess.run(argv).returncode != 0:
                print(f"Deepgram: could not install it. Paste a key on the setup page instead: {setup_url(cfg)}")
                return 1
    print("Deepgram: sign in (or sign up, free) in the browser window that opens, then confirm the code.")
    ok = deepgram_browser_key(str(dg), _run, lambda k: set_env_key(envf, "DEEPGRAM_API_KEY", k),
                              label=f"{APP_NAME} on {socket.gethostname()}")
    if not ok:
        print(f"Deepgram: no key made. Paste one on the setup page instead: {setup_url(cfg)}")
        return 1
    print(f"Deepgram: key made and saved to {envf}")
    return 0


def cmd_key(a) -> int:
    """The Deepgram key, typed by the person: hidden, and never passed through an agent's chat."""
    cfg = _cfg()
    if getattr(a, "browser", False):
        if a.if_missing and "DEEPGRAM_API_KEY" in env_names(env_path(cfg)):
            return 0
        rc = key_by_browser(cfg)
        return cmd_restart(a) if rc == 0 and own_relay(cfg) else rc
    if not sys.stdin.isatty():
        print(f"`{APP_SLUG} key` needs a person at a terminal. Or paste the key on the setup page: {setup_url(cfg)}",
              file=sys.stderr)
        return 1
    key = getpass.getpass("Deepgram API key: ").strip()
    if not key:
        print("nothing saved", file=sys.stderr)
        return 1
    set_env_key(env_path(cfg), "DEEPGRAM_API_KEY", key)
    print(f"saved to {env_path(cfg)}")
    return cmd_restart(a) if own_relay(cfg) else 0


def wait_paired(cfg: Config, since: float, timeout: float, tick: float = 1.0, page_grace: float = 60) -> str:
    """"paired" once a phone paired after `since`, "timeout", or "no_page": no one-time code was made after
    `since` within `page_grace` s, i.e. the setup page never loaded (the browser opened nowhere the person
    sees, or not at all), so nothing can be scanned. P6: the running relay's status says both (the helper has
    the phones; the relay notes when the page made a code)."""
    start, end = time.time(), time.time() + timeout
    while True:
        d = relay_status(cfg) or {}
        if any(x.get("added", 0) >= since for x in d.get("devices") or []):
            return "paired"
        code_made = bool(d.get("code_at")) and d["code_at"] >= since
        if not code_made and time.time() - start >= page_grace:
            return "no_page"
        if time.time() >= end:
            return "timeout"
        time.sleep(tick)


# ---------- doctor ----------

def cmd_doctor(a) -> int:
    lines: list[tuple[bool, str]] = []
    ok = lambda m: lines.append((True, m))  # noqa: E731
    fix = lambda m: lines.append((False, m))  # noqa: E731
    try:
        cfg = _cfg()
    except (ValueError, json.JSONDecodeError, OSError) as e:
        print(json.dumps({"ok": False, "checks": [{"ok": False, "msg": f"config: {e}"}]}) if a.json else f"FIX: config: {e}")
        return 1
    ok(f"config {cfg.home / 'config.json'}")
    if MAC:
        issue = mac_platform_issue(platform.machine(), platform.mac_ver()[0])
        (fix if issue else ok)(issue or f"macOS {platform.mac_ver()[0]} on Apple Silicon")
        vp = ssl.get_default_verify_paths()
        issue = certs_issue(vp.cafile or vp.openssl_cafile, vp.capath or vp.openssl_capath, dict(os.environ))
        (fix if issue else ok)(issue or "Python CA certificates present")

    if cfg.agent.adapter == "herdr":
        (ok if shutil.which("hc") else fix)("hc (herdr-core) " + ("found" if shutil.which("hc") else
                                                               "not on PATH: install herdr-core"))
        tf = cfg.agent.terminal_file
        (ok if tf and Path(tf).exists() else fix)(f"herdr terminal file {tf}")
        if cfg.agent_recovery:
            from relay import recovery as rv
            (ok if rv.owned(cfg) else fix)("agent recovery on" if rv.owned(cfg) else
                                           f"agent recovery is on but only works for `{APP_SLUG} agent start`")
            if MAC and plist_has_hc() is False:
                fix("hc is not on the login item's PATH: re-run the installer so the restart can find Herdr")
    else:
        exe = agent_argv0(cfg)
        path = shutil.which(exe)
        if not path:
            fix(f"agent `{exe}` not found. Install: {INSTALL_HINTS.get(cfg.agent.preset, 'check agent.cmd')}")
        elif cfg.agent.preset == "custom":
            ok(f"agent command {path}")
        else:
            v = agent_version(path)
            (ok if v else fix)(f"agent {cfg.agent.preset}: " + (v or f"`{exe} --version` failed; reinstall it"))
            pr = load_presets().get(cfg.agent.preset, {})
            si, label = pr.get("signin"), pr.get("name", cfg.agent.preset)
            if v and si:  # O-0135: installed is not enough, it must be signed in
                signed = agent_run([path, *si["status"]], quiet=True) == 0
                (ok if signed else fix)(f"{label} signed in" if signed else
                                        f"{label} is not signed in: open a new window and run  "
                                        f"{exe} {' '.join(si['login'])}")

    if cfg.network.mode == "tailscale":
        try:
            st = subprocess.run([tailscale_exe(), "status"], capture_output=True, text=True, timeout=15).returncode
        except (OSError, subprocess.TimeoutExpired):
            st = None
        if st is None:
            fix("tailscale not installed: get it from tailscale.com, or `init --network lan`")
        else:
            (ok if st == 0 else fix)("tailscale " + ("up" if st == 0 else "is stopped or logged out: run `tailscale up`"))
    else:
        try:
            with socket.socket() as s:
                s.bind((cfg.network.host, 0))
            ok(f"LAN address {cfg.network.host} is on this PC")
        except OSError:
            fix(f"LAN address {cfg.network.host} is not on this PC (IP changed?): re-run `{APP_SLUG} init`")
        cat = network_category(cfg.network.host)
        if cat == "Public":
            fix("Windows network profile is Public: set it to Private (Settings > Network > Properties)")
        elif cat:
            ok(f"network profile {cat}")
        try:
            from relay import firewall  # Task 7 (Windows), Task 30 (macOS)
        except ImportError:
            firewall = None
        if firewall and MAC:
            good, msg = firewall.mac_status(cfg)
            (ok if good else fix)(msg)
        elif firewall:
            present = firewall.rules_present(cfg)
            (ok if present else fix)("firewall rules " + ("present" if present else "missing: re-run the installer"))

    ours = own_relay(cfg)
    # where each one listens: livekit host+loopback, speak loopback, token only the tailnet/LAN address
    for name, host in (("livekit_port", "127.0.0.1"), ("speak_port", "127.0.0.1"),
                       ("token_port", cfg.network.host or "127.0.0.1")):
        port = getattr(cfg, name)
        if not listening(port, host):
            (fix if ours and name == "livekit_port" else ok)(
                f"port {port} ({name}) " + (f"is not listening although the relay runs: restart {APP_NAME}"
                                            if ours and name == "livekit_port" else "free"))
        elif ours:
            ok(f"port {port} ({name}) in use by the running {APP_NAME}")
        else:
            fix(f"port {port} ({name}) is in use by another program: stop it, or pick other ports with "
                f"`{APP_SLUG} init --ports LIVEKIT,SPEAK,TOKEN`")

    names = env_names(env_path(cfg)) | set(os.environ)
    good, msg = helper_check(cfg)
    (ok if good else fix)(msg)
    # the Deepgram key is optional: without it, speech-to-text runs on this computer (local Whisper)
    ok("Deepgram key present" if "DEEPGRAM_API_KEY" in names else
       f"no Deepgram key: speech-to-text runs on this computer (slower). For faster: paste a free key on {setup_url(cfg)}")

    if cfg.agent.preset == "claude":
        t = is_trusted(cfg.agent.cwd)
        (ok if t else fix)(f"Claude Code trusts {cfg.agent.cwd}" if t else
                           f"Claude Code does not trust {cfg.agent.cwd} (speak/show get blocked): run `{APP_SLUG} init`")

    if cfg.legacy_open_token:  # B9: a pre-pairing app; any device on the tailnet gets a 24 h token, unpaired
        fix("legacy_open_token is on in config.json: any device on your tailnet can join without pairing. "
            "Set it to false once your phone app pairs by QR code")

    from relay.tls import cert_issue
    issue = cert_issue(cfg.home / "tls")
    if issue:
        fix(issue)

    md = Path(os.environ.get("BV_MODELS") or cfg.home / "models")
    gone = [f for f in MODEL_FILES if not (md / f).exists()]
    (fix if gone else ok)(f"Kokoro models in {md}" + (f": missing {', '.join(gone)}" if gone else ""))
    lk = find_livekit(cfg)
    (ok if lk else fix)(f"livekit-server {lk}" if lk else "livekit-server not found: re-run the installer")

    if a.json:  # for agents: same checks, same exit code
        print(json.dumps({"ok": all(g for g, _ in lines), "checks": [{"ok": g, "msg": m} for g, m in lines]}))
    else:
        for good, m in lines:
            print(("OK   " if good else "FIX: ") + m)
    return 0 if all(g for g, _ in lines) else 1


def helper_check(cfg: Config) -> tuple[bool, str]:
    """P6: is the safety helper its own OS user and answering? In-process (no helper.json: Linux, a dev home, or
    UAC declined) is reported, not failed: it runs, it just isn't isolated from the agent."""
    h = cli_helper(cfg, connect_wait=2)
    if h is None:
        return True, ("safety helper: in-process (not isolated: the agent could undo the safety gates; re-run the "
                      "installer to add it)")
    try:
        hello = h.call("hello", {"api": __import__("relay.helper_api", fromlist=["API"]).API})
    except Exception as e:
        return False, f"safety helper not answering ({e}): restart the computer or re-run the installer"
    return True, f"safety helper {hello.get('version', '')} running as its own user ({hello.get('mode')})"


# ---------- up ----------

def _kill(p: subprocess.Popen | None, hard: bool = False) -> None:
    if p and p.poll() is None:
        if WIN:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        else:
            p.kill() if hard else p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def _stop(*_) -> None:
    raise KeyboardInterrupt  # SIGTERM (launchctl kickstart -k, kill) runs the cleanup below too


def up_foreground(cfg: Config, tick: float = 1.0) -> int:
    env = {**os.environ, "BV_HOME": str(cfg.home),
           "PATH": str(cfg.home / "bin") + os.pathsep + os.environ.get("PATH", "")}
    signal.signal(signal.SIGTERM, _stop)
    (cfg.home / "up.pid").write_text(str(os.getpid()), encoding="ascii")  # `uninstall` stops this tree
    relay = None  # P6: livekit-server is the safety helper's (lk.py), never started here
    try:
        while True:
            if relay is None or relay.poll() is not None:  # the relay exits on its watchdog: restart it
                if relay is not None:
                    print(f"relay exited ({relay.returncode}); restarting in 3 s", file=sys.stderr)
                    time.sleep(3)
                relay = subprocess.Popen([sys.executable, "-m", "relay.main"], cwd=ROOT, env=env)
            time.sleep(tick)
    except KeyboardInterrupt:
        return 0
    finally:
        _kill(relay)


def cmd_up(a) -> int:
    cfg = _cfg()
    from relay.config import lock_home
    lock_home(cfg.home)  # O-0138 S11: owner-only, also for homes made before this fix
    if listening(cfg.speak_port):
        print(f"{APP_NAME} is already up (port {cfg.speak_port})")
        return 0
    if getattr(a, "foreground", False):
        return up_foreground(cfg)
    log = open(cfg.home / "up.log", "ab")
    kw = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                           | subprocess.CREATE_NO_WINDOW} if WIN else {"start_new_session": True})
    p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "up", "--foreground"],
                         env={**os.environ, "BV_HOME": str(cfg.home)}, stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, **kw)
    for _ in range(120):
        if listening(cfg.speak_port):
            print(f"{APP_NAME} is up. Pair a phone with `{APP_SLUG} pair`.")
            return 0
        if p.poll() is not None:
            break
        time.sleep(0.5)
    print(f"{APP_NAME} did not start; see {cfg.home / 'up.log'} and run `{APP_SLUG} doctor`", file=sys.stderr)
    return 2


# ---------- uninstall ----------

def stop_up(cfg: Config) -> bool:
    """Stop a running `up --foreground` (and so the relay; an in-process helper's livekit goes with it)."""
    f = cfg.home / "up.pid"
    try:
        text = f.read_text(encoding="ascii")
    except OSError:
        return False
    f.unlink(missing_ok=True)
    try:
        pid = int(text)
    except ValueError:
        return False  # stale or broken: nothing to stop
    if not own_relay(cfg):
        return False  # nothing of ours runs: the pid may belong to another program by now
    if WIN:
        img = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True).stdout.lower()
        if "python" not in img:
            return False
        done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True).returncode == 0
    else:
        try:
            os.killpg(pid, signal.SIGTERM)  # `up` runs in its own session (start_new_session)
            done = True
        except (ProcessLookupError, PermissionError):
            done = False
    return done


def cmd_uninstall(a) -> int:
    """Undo the install for this user. Keeps ~/.<slug> (pairing, keys, models) unless --purge."""
    from relay import autostart
    from relay.render import remove_rules
    cfg = _cfg()
    print(f"Removing {APP_NAME} for this user:")
    print("  login item removed" if autostart.remove(cfg) else
          "  left the login item alone: it starts another install, not this one")
    if stop_up(cfg):
        print(f"  stopped the running {APP_NAME}")
    if remove_from_user_path(cfg.home / "bin"):
        print(f"  removed {cfg.home / 'bin'} from your PATH")
    for f in (Path.home() / "Desktop" / f"{APP_NAME}.url", Path.home() / "Desktop" / f"{APP_NAME}.webloc"):
        if f.exists():
            f.unlink()
            print(f"  removed {f}")
    try:  # O-0172 the desktop app: tray / menu-bar item, its shortcuts and login item
        sys.path.insert(0, str(ROOT))
        from desktop import app as desktop_app
        for f in desktop_app.remove(ROOT, cfg.home):
            print(f"  removed {f}")
    except PermissionError:
        print(f"  drag {APP_NAME} from Applications to the Bin to finish (it needs your password)")
    except (ImportError, OSError) as e:
        print(f"  the {APP_NAME} app was not removed: {e}", file=sys.stderr)
    from relay.helper_api import read_mode
    if read_mode(cfg.home)["mode"] != "inprocess":  # P6: the safety helper service / daemon (one admin prompt)
        rc = run_helper_installer(cfg, ["--remove"] + (["--purge"] if a.purge else []))
        print("  removed the safety helper" + (" and its data (card, phone keys, audit log)" if a.purge else
                                               " (its data stays, so a reinstall keeps the phone)")
              if rc == 0 else "  the safety helper was NOT removed (admin prompt refused?): run this again",
              file=None if rc == 0 else sys.stderr)
    preset = load_presets().get(cfg.agent.preset, {})
    rules = Path(cfg.agent.cwd) / preset.get("rules_file", "AGENTS.md")
    if remove_rules(rules):
        print(f"  removed the voice rules from {rules}")
    from relay import recovery as rv
    try:
        if rv.remove_hook(Path(cfg.agent.cwd)):
            print(f"  removed the restart hook from {Path(cfg.agent.cwd) / '.claude' / 'settings.json'}")
    except (OSError, ValueError, AttributeError) as e:  # F7: never stops the uninstall halfway
        print(f"  the restart hook was not removed: {e}", file=sys.stderr)
    if a.purge and (cfg.home == Path.home() or not (cfg.home / "config.json").exists()):
        print(f"  not deleting {cfg.home}: it is not a {APP_NAME} home folder", file=sys.stderr)
    elif a.purge:
        time.sleep(1)  # let the stopped processes release their files
        n = failed = 0
        try:  # O-0138 S3 + F7: saved cards live in the OS password store, not in the home folder
            from relay import card
            n, failed = card.forget_all(cfg.home)
        except Exception as e:
            failed = 1
            print(f"  ({e.__class__.__name__})", file=sys.stderr)
        if read_mode(cfg.home)["mode"] == "inprocess":  # B7: the in-process helper's cards (B2's keyring entries)
            try:  # its own try: one store failing must not keep the other's card
                from relay.helper.core import forget_inprocess_cards
                from relay.helper_api import inprocess_data
                n2, f2 = forget_inprocess_cards(inprocess_data(cfg.home))
                n, failed = n + n2, failed + f2
            except Exception as e:
                failed += 1
                print(f"  ({e.__class__.__name__})", file=sys.stderr)
        if n:
            print(f"  deleted {n} saved card{'s' if n != 1 else ''} from this computer's password store")
        if failed:
            print(f"  could NOT delete {failed} saved card(s) from the password store: delete '{APP_SLUG}-card' "
                  "in Keychain Access (Mac) or Credential Manager (Windows) by hand", file=sys.stderr)
        try:  # O-0138 final B9: Handby's entries in the OS store (keys, Stop, baseline, tiers) and the folder trust
            from relay.approvals import StateStore
            from relay.setup import untrust_folder
            StateStore(cfg.home).clear()
            if untrust_folder(Path(cfg.agent.cwd)):
                print(f"  took back Claude Code's trust for {cfg.agent.cwd}")
        except Exception as e:
            print(f"  could not clear {APP_NAME}'s keychain entries ({e.__class__.__name__})", file=sys.stderr)
        shutil.rmtree(cfg.home, ignore_errors=True)
        print(f"  deleted {cfg.home} (pairing, keys, voice models)" if not cfg.home.exists()
              else f"  could not delete all of {cfg.home}: delete it by hand")
    else:
        print(f"  kept {cfg.home} (pairing, keys, voice models): `{APP_SLUG} uninstall --purge` deletes it")
    if WIN:
        print(f"Firewall rules (LAN mode only) need admin: in an admin PowerShell run\n"
              f'  & "{sys.executable}" "{ROOT / "relay" / "firewall.py"}" remove "{cfg.home / 'config.json'}"')
    print(f"Last step: delete the program folder {ROOT}")
    for what in a.also or []:
        run_vendor_uninstall(what)
    print(LEFTOVERS_WIN if WIN else LEFTOVERS_MAC)
    return 0


def vendor_uninstall(what: str, *, win: bool, home: Path, which=shutil.which, brew: bool = False) -> list:
    """O-0117 `uninstall --also`: how to remove another vendor's app this setup may have added.
    Returns [("run", argv) | ("delete", path)]. Never touches ~/.claude (the user's settings, memory, sessions)."""
    if what == "tailscale":
        if win:
            return [("run", ["winget", "uninstall", "--id", "Tailscale.Tailscale", "-e"])]
        if brew:
            return [("run", ["brew", "uninstall", "--cask", "tailscale"])]
        return [("run", ["osascript", "-e", 'quit app "Tailscale"']), ("delete", Path("/Applications/Tailscale.app"))]
    if what == "claude":
        exe = which("claude")
        if not exe:
            return []
        if "npm" in Path(exe).parts or "node_modules" in Path(exe).parts:
            return [("run", ["npm", "uninstall", "-g", "@anthropic-ai/claude-code"])]
        return [("delete", Path(exe)), ("delete", home / ".local" / "share" / "claude")]  # the native installer's files
    raise ValueError(what)


def run_vendor_uninstall(what: str) -> None:
    brew = not WIN and shutil.which("brew") is not None and subprocess.run(
        ["brew", "list", "--cask", "tailscale"], capture_output=True).returncode == 0
    steps = vendor_uninstall(what, win=WIN, home=Path.home(), brew=brew)
    if not steps:
        print(f"  {what}: not found, nothing to remove")
    for kind, arg in steps:
        if kind == "run":
            ok = subprocess.run(arg).returncode == 0
            print(f"  {what}: {'removed' if ok else 'FAILED'} ({' '.join(arg)})")
        elif arg.is_dir():
            shutil.rmtree(arg, ignore_errors=True)
            print(f"  {what}: deleted {arg}" if not arg.exists() else f"  {what}: could not delete {arg} (needs admin?)")
        elif arg.exists():
            try:
                arg.unlink()
                print(f"  {what}: deleted {arg}")
            except OSError as e:
                print(f"  {what}: could not delete {arg}: {e}")
    if what == "claude":
        print(f"  claude: kept {Path.home() / '.claude'} (your settings, memory and sessions): delete it by hand if you want")


# O-0117: what an uninstall leaves on purpose (other vendors' apps the user may use elsewhere), and how to remove it.
_LEFT_COMMON = (
    f"Not removed (other apps; remove them only if nothing else uses them):\n"
    f"  - Your coding agent (Claude Code, Codex, ...): see its vendor's uninstall steps; your agent folder and its\n"
    f"    instruction file stay (only {APP_NAME}'s marked block was taken out).\n"
    f"  - Deepgram: your account and key are online; delete the key at console.deepgram.com if you no longer need it.\n"
    f"  - iPhone: press and hold the {APP_NAME} Voice app > Remove App (and TestFlight, if you don't use it).\n")
LEFTOVERS_WIN = _LEFT_COMMON + (
    "  - Tailscale: Settings > Apps > Installed apps > Tailscale > Uninstall (and on the phone, if unused).\n"
    "  - Python 3.13, if the installer added it: `winget uninstall Python.Python.3.13`.")
LEFTOVERS_MAC = _LEFT_COMMON + (
    "  - Tailscale: quit it from the menu bar, then drag it from Applications to the Trash.\n"
    "  - Python 3.13, if the installer added it: delete /Library/Frameworks/Python.framework/Versions/3.13\n"
    "    and 'Python 3.13' in Applications (admin).")


# ---------- main ----------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=APP_SLUG, description=f"{APP_NAME}: talk to your coding agent from your phone")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="set up (asks a few questions)")
    i.add_argument("--non-interactive", action="store_true")
    i.add_argument("--home")
    i.add_argument("--name")
    i.add_argument("--agent", help="preset: claude, codex, gemini, aider, opencode, custom")
    i.add_argument("--agent-cmd", help='custom agent argv as JSON, e.g. \'["python","agent.py"]\'')
    i.add_argument("--network", choices=list(TRADEOFFS))
    i.add_argument("--host")
    i.add_argument("--ports", help="livekit,speak,token")
    i.add_argument("--add-to-path", action="store_true", help=f"add <home>/bin to the user PATH")
    i.add_argument("--agent-dir", help="the agent's working folder (voice rules go there; default <home>/agent)")
    pr = sub.add_parser("pair", help="open the setup page with a one-time QR code for the phone")
    pr.add_argument("--print-json", action="store_true")
    pr.add_argument("--terminal", action="store_true", help="QR in this terminal, not the browser page")
    pr.add_argument("--wait", type=float, default=0, metavar="S", help="wait up to S seconds for the relay")
    pr.add_argument("--wait-paired", type=float, default=0, metavar="S",
                    help="then wait up to S seconds for the phone to scan the code (exit 1 if none; "
                         "exit 3 if the setup page never loaded)")
    u = sub.add_parser("up", help="start the relay (the safety helper runs livekit-server)")
    u.add_argument("--foreground", action="store_true")
    sub.add_parser("restart", help="restart the relay (reloads config and keys)")
    sub.add_parser("status", help="running / paired / connected").add_argument("--json", action="store_true")
    sub.add_parser("doctor", help="check the setup").add_argument("--json", action="store_true")
    k = sub.add_parser("key", help="type the Deepgram key (hidden), or --browser: sign in and let it make one")
    k.add_argument("--browser", action="store_true", help="sign in to Deepgram in the browser; a key is made and saved")
    k.add_argument("--if-missing", action="store_true", help="with --browser: do nothing if a key is saved")
    un = sub.add_parser("uninstall", help="remove the login item, PATH entry, Desktop icon and voice rules")
    un.add_argument("--purge", action="store_true", help=f"also delete ~/.{APP_SLUG} (pairing, keys, models)")
    un.add_argument("--also", action="append", choices=["tailscale", "claude"],
                    help="also remove this other app (repeatable); ~/.claude is always kept")
    sa = sub.add_parser("setup-agent", help="pick the AI (Claude Code or Codex), install it if missing, then sign in")
    sa.add_argument("--yes", action="store_true", help="install without asking (the installer's -Yes)")
    sa.add_argument("--agent", choices=list(CHOICES), help="claude or codex (else: what is installed, or it asks)")
    sa.add_argument("--home", help="the home init will use: the choice is saved there for init")
    sub.add_parser("devices", help="list the paired phone")
    r = sub.add_parser("revoke", help="unpair a phone")
    r.add_argument("device_id")
    s = sub.add_parser("speak", help="say text on the phone")
    s.add_argument("--reply", action="store_true", help="the answer to the user's own question")
    s.add_argument("text", nargs="+")
    if (ROOT / "relay" / "phone.py").exists():  # an owner-only extra the public export leaves out
        from relay import phone
        phone.add_parser(sub, _cfg, set_env_key)
    else:  # everyone else calls through a managed calls service (O-0146)
        from relay import calls_client
        calls_client.add_parser(sub, _cfg)
    sh = sub.add_parser("show", help="send a file to the phone")
    sh.add_argument("path")
    sh.add_argument("caption", nargs="*")
    hp = sub.add_parser("helper", help="the safety helper: status, or rollback to the previous layout")
    hp.add_argument("what", choices=["status", "rollback"])
    hp.add_argument("--user", action="store_true", help="rollback: the user part (run as yourself)")
    ad = sub.add_parser("admin", help="by hand at the computer (as administrator): resume, caps, tiers, pair, revoke")
    ad.add_argument("what", choices=["resume", "caps", "tiers", "pair", "revoke", "phone-card"])
    ad.add_argument("--per-order", help="caps: an amount, or none")
    ad.add_argument("--per-day", help="caps: an amount, or none")
    ad.add_argument("set", nargs="*", help="tiers: NAME=TIER ... ; revoke: DEVICE_ID ; phone-card: on|off")
    ag = sub.add_parser("agent", help="start Claude Code in a Herdr terminal that comes back after a restart")
    ag.add_argument("what", choices=["start"])
    rc = sub.add_parser("recovery", help="bring the agent back after a restart: on, off, status")
    rc.add_argument("what", choices=["on", "off", "status", "note"])
    sub.add_parser("migrate-user", help="(installer) move this user's saved card and phone key into the helper")
    ak = sub.add_parser("ask", help="ask the phone before a powerful action (docs/approvals.md)", add_help=False)
    ak.add_argument("rest", nargs=argparse.REMAINDER)
    by = sub.add_parser("buy", help="buy safely: item picture, Face ID payment, receipt", add_help=False)
    by.add_argument("rest", nargs=argparse.REMAINDER)
    cd = sub.add_parser("card", help="type the saved card after a Face ID payment", add_help=False)
    cd.add_argument("rest", nargs=argparse.REMAINDER)
    sc = sub.add_parser("secret", help="type a password / one-time code / card security code you enter on the phone",
                        add_help=False)
    sc.add_argument("rest", nargs=argparse.REMAINDER)
    pf = sub.add_parser("profile", help="ask the phone for your address or email", add_help=False)
    pf.add_argument("rest", nargs=argparse.REMAINDER)
    le = sub.add_parser("learn", help="teach a task once: it watches, asks why, then does it alone",
                        add_help=False)
    le.add_argument("rest", nargs=argparse.REMAINDER)
    ct = sub.add_parser("control", help="screen / mouse / keyboard, Mac or Windows (off until the panel turns it on)",
                        add_help=False)
    ct.add_argument("rest", nargs=argparse.REMAINDER)
    return p


# ---------- O-0196 agent start / recovery ----------

def _cfg_file(cfg: Config) -> Path:
    return Path(os.environ["BV_CONFIG"]) if os.environ.get("BV_CONFIG") else cfg.home / "config.json"


def cmd_agent(a) -> int:
    """`agent start`: the agent (Claude Code or Codex) in a Herdr terminal Handby owns. Claude Code also comes back
    after a restart (recovery resumes its session); Codex is started fresh by `agent start` again."""
    import uuid as uuid_mod
    from relay import recovery as rv
    cfg = _cfg()
    codex = cfg.agent.preset == "codex"
    name = "Codex" if codex else "Claude Code"
    hc, exe = shutil.which("hc"), shutil.which("codex" if codex else "claude")
    if not hc:
        print("FIX: hc (herdr-core) is not on PATH: install Herdr first", file=sys.stderr)
        return 1
    if not exe:
        print(f"FIX: {name} is not installed: run `{APP_SLUG} setup-agent --agent {'codex' if codex else 'claude'}`"
              " first", file=sys.stderr)
        return 1
    cwd, tf = Path(cfg.agent.cwd), cfg.home / rv.TERMINAL_FILE
    cwd.mkdir(parents=True, exist_ok=True)
    if not codex:
        rv.install_hook(cwd, cfg.home)  # e5: always, so /clear and compaction keep the session id current
    r = subprocess.run([hc, "get", rv.AGENT_NAME, "--json"], capture_output=True, text=True, errors="replace",
                       timeout=rv.HC_TIMEOUT_S)
    try:
        live = r.returncode == 0 and json.loads(r.stdout).get("state") == "live"
    except (ValueError, AttributeError):
        live = False
    if live:
        print(f"{rv.AGENT_NAME} is already running in Herdr")
        if (rv.read_json(tf) or {}).get("terminal") != rv.AGENT_NAME:
            rv.write_json(tf, {"terminal": rv.AGENT_NAME})  # not started by us: no flag is assumed (e10)
    else:
        sid = str(uuid_mod.uuid4())
        argv = [exe, "--dangerously-bypass-approvals-and-sandbox"] if codex else [exe, "--session-id", sid, rv.BYPASS]
        r = subprocess.run([hc, "run", "--bg", "--keep", "--no-parent", "--name", rv.AGENT_NAME, "--cwd", str(cwd),
                            "--", *argv], capture_output=True, text=True, errors="replace", timeout=30)
        if r.returncode != 0:
            print(f"Herdr would not start the agent: {(r.stderr or r.stdout).strip()[-300:]}", file=sys.stderr)
            return 1
        rv.write_json(tf, {"terminal": rv.AGENT_NAME} if codex else
                      {"terminal": rv.AGENT_NAME, "started": {"session": sid, "bypass": True}})
        print(f"started {name} in the Herdr terminal {rv.AGENT_NAME} ({cwd})")
    # recovery resumes Claude Code sessions only; e31: Mac stays off until verified
    new = dataclasses.replace(cfg, agent=dataclasses.replace(cfg.agent, adapter="herdr", terminal_file=tf),
                              agent_recovery=False if codex else cfg.agent_recovery or not MAC)
    save_config(new, _cfg_file(cfg))
    print(f"after a restart run `{APP_SLUG} agent start` again" if codex else
          "after a restart it comes back where it left off" if new.agent_recovery else
          f"bringing it back after a restart is not verified on a Mac yet: `{APP_SLUG} recovery on` to try it")
    print(f"run `{APP_SLUG} restart` so your phone talks to it")
    return 0


def cmd_recovery(a) -> int:
    from relay import recovery as rv
    if a.what == "note":  # the SessionStart hook: never fails, never prints (e8)
        try:
            raw = sys.stdin.read(65536)
            note = rv.make_note(json.loads(raw) if raw.strip() else {}, os.environ.get("HC_TERMINAL_ID"),
                                int(time.time() * 1000), rv.read_json(home_dir() / rv.NOTE_FILE))  # F1: the chain
            if note:
                rv.write_json(home_dir() / rv.NOTE_FILE, note)
        except Exception:
            pass
        return 0
    cfg = _cfg()
    if a.what in ("on", "off"):
        save_config(dataclasses.replace(cfg, agent_recovery=a.what == "on"), _cfg_file(cfg))
        print(f"agent recovery {a.what} (from the next start: `{APP_SLUG} restart`)")
        if a.what == "on" and not rv.owned(cfg):
            print(f"note: it only works for the terminal `{APP_SLUG} agent start` made")
        return 0
    rec = rv.read_json(cfg.home / rv.RECORD_FILE) or {}
    print(f"agent recovery: {'on' if cfg.agent_recovery else 'off'}"
          + ("" if rv.enabled(cfg) or not cfg.agent_recovery else f" (inactive: run `{APP_SLUG} agent start`)"))
    if rec:
        print(f"  terminal {rec.get('name')}, {rec.get('kind')}, folder {rec.get('cwd')}"
              + (", started with full access" if rec.get("bypass") else ""))
    return 0


def plist_has_hc() -> bool | None:
    """e22: is hc on the PATH launchd gives the login item (not this shell's)? None = no plist."""
    import plistlib
    from relay import autostart
    text = autostart.installed_text()
    if not text:
        return None
    try:
        path = plistlib.loads(text.encode("utf-8")).get("EnvironmentVariables", {}).get("PATH", "")
    except Exception:
        return False
    return shutil.which("hc", path=path) is not None


def cmd_helper(a) -> int:
    """`helper status`: the safety helper's mode and state. `helper rollback [--user]`: back to the pre-P6 layout
    (admin step first, then --user as the user, plan §4)."""
    cfg = _cfg()
    if a.what == "rollback":
        from relay.helper import migrate
        if not a.user:  # admin part: stop + delete the service/daemon, copy the newest backup back (one prompt)
            if run_helper_installer(cfg, ["--rollback"]) != 0:
                print("rollback did not run (admin prompt refused?)", file=sys.stderr)
                return 1
        migrate.rollback_user(cfg.home)  # as you: the OS store as the previous release expects it
        print(f"back to the previous layout in {cfg.home}: install the previous release now")
        return 0
    good, msg = helper_check(cfg)
    print(msg)
    h = cli_helper(cfg)
    if h is not None and good:
        st = h.call("status", {})
        print(f"stopped: {'yes' if st['stopped'] else 'no'}; phones: {len(st['devices'])}; "
              f"audit log {'ok' if st['audit_ok'] else 'BROKEN'}; livekit {'running' if st['livekit_running'] else 'down'}")
    return 0 if good else 1


def run_helper_installer(cfg: Config, extra: list[str]) -> int:
    """`--remove [--purge]` / `--rollback` of the safety helper behind one OS admin prompt (UAC / the Mac password
    dialog). review S6: the INSTALLED copy of install_{win,mac}.py runs, from the admin-only code dir, with the
    helper's own interpreter: never this user's venv python or this user's tree, which the agent can edit.
    Windows writes its result to <home>/helper-install.log (through the no-follow writer); the Mac prints it."""
    from relay.helper_api import paths
    home = str(cfg.home)
    if any(c in home for c in "\"'`$;&|<>\n"):
        print(f"refusing an odd home path for an admin command: {home!r}", file=sys.stderr)
        return 1
    if not all(ADMIN_ARG.fullmatch(x) for x in extra):
        print(f"not allowed in an admin command: {extra}", file=sys.stderr)
        return 1
    if WIN:
        code = paths("win32")["code"]
        py = Path(code) / "python" / "python.exe"
        log = cfg.home / "helper-install.log"
        args = " ".join(["-E", "-s", "-m", "relay.helper.install_win", "--owner-sid", "$sid", "--home", f'`"{home}`"',
                         "--log", f'`"{log}`"', *extra])  # fable-2 #7: `" survives a space; ' does not (CRT)
        ps = ("$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
              f"$p=Start-Process -Verb RunAs -Wait -PassThru -FilePath '{py}' -WorkingDirectory '{code}' "
              f"-ArgumentList \"{args}\"; exit $p.ExitCode")
        return subprocess.run(["powershell", "-NoProfile", "-Command", ps]).returncode
    if MAC:
        import shlex
        from relay.helper.install_mac import FRAMEWORK_PY
        code = paths("darwin")["code"]
        cmd = (f"cd {shlex.quote(code.as_posix())} && {FRAMEWORK_PY.as_posix()} -E -s -m relay.helper.install_mac "
               + " ".join(shlex.quote(x) for x in ["--owner", getpass.getuser(), "--home", home, *extra]))
        osa = f'do shell script "{cmd.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}" ' \
              "with administrator privileges"
        r = subprocess.run(["osascript", "-e", osa], capture_output=True, text=True)
        print((r.stdout or r.stderr).strip())
        return r.returncode
    print("no safety helper on this system (in-process mode)", file=sys.stderr)
    return 1


ADMIN_ARG = re.compile(r"[A-Za-z0-9_.=-]{1,80}")


def admin_launch_argv(args: list[str], win: bool | None = None) -> list[str]:
    """review R1: the elevated part is relay/helper/admin.py in the admin-only code dir, run by the helper's own
    interpreter (never this user's venv or this file). This builds the command that opens it behind the OS prompt,
    in its own window (it is interactive: `admin pair` asks you to confirm the phone)."""
    from relay.helper_api import paths
    win = WIN if win is None else win
    bad = [x for x in args if not ADMIN_ARG.fullmatch(x)]
    if bad:
        raise ValueError(f"not allowed in an admin command: {bad[0]!r}")
    code = paths("win32" if win else "darwin")["code"]  # Windows: Path; macOS: PurePosixPath (as on the Mac)
    if win:
        py = code / "python" / "python.exe"
        arglist = " ".join(["-E", "-s", "-m", "relay.helper.admin", *args])
        return ["powershell", "-NoProfile", "-Command",
                f"Start-Process -Verb RunAs -FilePath '{py}' -ArgumentList '{arglist}'"]
    import shlex
    from relay.helper.install_mac import FRAMEWORK_PY
    cmd = f"cd {shlex.quote(code.as_posix())} && sudo {FRAMEWORK_PY.as_posix()} -E -s -m relay.helper.admin {' '.join(args)}"
    return ["osascript", "-e", f'tell application "Terminal" to do script "{cmd}"', "-e",
            'tell application "Terminal" to activate']


def cmd_admin(a) -> int:
    """Tier 3, by hand at the computer. Launches the admin-only tool behind the OS prompt; nothing here runs elevated."""
    from relay.helper_api import HOST_FILE, paths
    if not (WIN or MAC) or not (Path(paths()["code"]) / HOST_FILE).exists():
        print("the safety helper isn't installed (in-process mode): re-run the installer to add it", file=sys.stderr)
        return 2
    args = [a.what] + ([f"--per-order={a.per_order}"] if a.per_order else []) + \
        ([f"--per-day={a.per_day}"] if a.per_day else []) + list(a.set or [])
    try:
        argv = admin_launch_argv(args)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print("An administrator window opens (approve the prompt); follow it there.")
    return subprocess.run(argv).returncode


def cmd_migrate_user(a) -> int:
    """Plan §4 step U, run as the user by the installer after the helper is up: saved card(s) and the phone's
    Face ID key from this user's keychain / Credential Manager into the helper, then the OS store is cleared."""
    cfg = _cfg()
    h = cli_helper(cfg, connect_wait=60)
    if h is None:
        print("no safety helper installed: nothing to move", file=sys.stderr)
        return 0
    from relay.helper import migrate
    print(json.dumps(migrate.migrate_user(cfg.home, h)))
    return 0


def cmd_ask(a) -> int:
    from relay import approvals
    return approvals.cli(["ask", *a.rest] if a.rest[:1] not in (["ask"], ["verify-audit"]) else a.rest)


def cmd_buy(a) -> int:
    from relay import buy
    return buy.cli(a.rest)


def cmd_card(a) -> int:
    from relay import card
    return card.cli(a.rest)


def cmd_secret(a) -> int:
    from relay import secret
    return secret.cli(a.rest, a.cmd)


def cmd_learn(a) -> int:
    from relay import learn
    return learn.cli(a.rest)


def cmd_control(a) -> int:
    from relay import desktop
    return desktop.cli(a.rest)


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    cmds = {"init": cmd_init, "pair": cmd_pair, "up": cmd_up, "restart": cmd_restart, "status": cmd_status,
            "doctor": cmd_doctor, "key": cmd_key, "devices": cmd_devices, "revoke": cmd_revoke,
            "speak": cmd_speak, "show": cmd_show, "uninstall": cmd_uninstall,
            "ask": cmd_ask, "control": cmd_control, "buy": cmd_buy, "card": cmd_card, "secret": cmd_secret, "profile": cmd_secret, "learn": cmd_learn,
            "setup-agent": cmd_setup_agent, "helper": cmd_helper, "admin": cmd_admin,
            "migrate-user": cmd_migrate_user, "agent": cmd_agent, "recovery": cmd_recovery}
    try:
        return cmds.get(a.cmd, getattr(a, "func", None))(a)
    except Exception as e:  # O-0135: one line on screen; the full traceback goes to the install log
        import traceback
        log = os.environ.get("HANDBY_LOG")
        tb = traceback.format_exc()
        if log:
            with open(log, "a", encoding="utf-8") as f:
                f.write(tb)
        print(f"{APP_SLUG} {a.cmd} failed: {type(e).__name__}: {e}" + (f" (details in {log})" if log else "\n" + tb),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
