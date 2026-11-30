"""Claude Code folder trust + the local browser setup page (GET /setup on the 127.0.0.1 speak port).

Trust: Claude Code ignores a folder's .claude/settings.json (permissions.allow for speak/show) until the folder
is trusted, i.e. projects[<folder>].hasTrustDialogAccepted in ~/.claude.json (O-0076 bug b, found on the Mac).
"""
from __future__ import annotations

import functools
import importlib.util
import json
import os
import time
from pathlib import Path

from relay.config import env_path
from relay.naming import APP_NAME, APP_SLUG
from relay.tls import write_private

ROOT = Path(__file__).resolve().parent.parent
# Handby Voice on TestFlight (public link). ponytail: one constant; swap for the App Store URL at launch.
APP_LINK = os.environ.get("HANDBY_APP_LINK", "https://testflight.apple.com/join/CKz3XVqD")
TAILSCALE_IOS = "https://apps.apple.com/app/id1470499037"  # Tailscale for iPhone (App Store)
DEEPGRAM_SIGNUP = "https://console.deepgram.com/signup"  # free account; then Create API key, paste it on this page


# ---------- Claude Code trust ----------

def claude_json() -> Path:
    """Claude Code's user state file (CLAUDE_CONFIG_DIR moves it)."""
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d) / ".claude.json" if d else Path.home() / ".claude.json"


def project_key(folder: Path) -> str:
    """The key Claude Code uses: the real absolute path, forward slashes, upper-case drive (C:/Users/x)."""
    p = Path(folder).resolve().as_posix()
    return p[0].upper() + p[1:] if len(p) > 1 and p[1] == ":" else p


def is_trusted(folder: Path, path: Path | None = None) -> bool:
    try:
        d = json.loads((path or claude_json()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(((d.get("projects") or {}).get(project_key(folder)) or {}).get("hasTrustDialogAccepted"))


def trust_folder(folder: Path, path: Path | None = None) -> bool:
    """Mark `folder` trusted, keeping every other key. False = nothing changed (already trusted).

    Raises ValueError if the file exists but isn't JSON: we never overwrite a file we can't read.
    """
    path = path or claude_json()
    if is_trusted(folder, path):
        return False
    d = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(d, dict):
        raise ValueError(f"{path} is not a JSON object")
    projects = d.setdefault("projects", {})
    projects.setdefault(project_key(folder), {})["hasTrustDialogAccepted"] = True
    path.parent.mkdir(parents=True, exist_ok=True)
    # ponytail: read-modify-write; Claude Code rewrites this file too (it also renames a temp file), so the
    # window is a few ms. Upgrade path: a lock, if Claude Code ever documents one.
    write_private(path, (json.dumps(d, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return True


def untrust_folder(folder: Path, path: Path | None = None) -> bool:
    """O-0138 final B9 (uninstall --purge): take back the trust init gave the agent folder; keep everything else."""
    path = path or claude_json()
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    entry = ((d.get("projects") or {}) if isinstance(d, dict) else {}).get(project_key(folder))
    if not isinstance(entry, dict) or not entry.get("hasTrustDialogAccepted"):
        return False
    del entry["hasTrustDialogAccepted"]
    if not entry:
        del d["projects"][project_key(folder)]
    write_private(path, (json.dumps(d, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return True


# ---------- setup page ----------

def _cli():
    """bin/<slug>.py as a module (its tailscale/agent probes), loaded once."""
    global _CLI
    if _CLI is None:
        spec = importlib.util.spec_from_file_location("handby_cli", ROOT / "bin" / f"{APP_SLUG}.py")
        _CLI = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_CLI)
    return _CLI


_CLI = None
_AGENT_CACHE: dict = {}  # `<agent> --version` takes seconds: once per relay run is enough


def local_request_ok(host_header: str, origin: str | None, port: int) -> bool:
    """Block DNS rebinding and other sites: Host must be loopback:port, Origin (if sent) the same."""
    ok = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if host_header not in ok:
        return False
    return origin is None or origin in {f"http://{h}" for h in ok}


def status(cfg, devs: list, last_heard: float, phone_connected: bool, helper_mode: str = "inprocess") -> dict:
    """Everything the page shows. Blocking (runs `tailscale status`, `<agent> --version`): call in a thread.
    devs = the helper's status()["devices"] ({device_id, name, added, has_key})."""
    import subprocess
    cli = _cli()
    out = {"app": APP_NAME, "user": cfg.user_name, "mode": cfg.network.mode, "host": cfg.network.host,
           "app_link": APP_LINK}
    if cfg.network.mode == "tailscale":
        try:
            rc = subprocess.run([cli.tailscale_exe(), "status"], capture_output=True, timeout=15).returncode
            out["network"] = [rc == 0, "Tailscale is up" if rc == 0 else "Tailscale is stopped or logged out"]
        except (OSError, subprocess.TimeoutExpired):
            out["network"] = [False, "Tailscale is not installed"]
    else:
        out["network"] = [True, f"home Wi-Fi ({cfg.network.host}): for a trusted home network only; "
                                 "on shared Wi-Fi use Tailscale (safer)"]
    if "agent" not in _AGENT_CACHE:
        exe = cli.agent_argv0(cfg)
        import shutil
        found = shutil.which(exe)
        v = (cli.agent_version(found) if cfg.agent.preset != "custom" else found) if found else None
        _AGENT_CACHE["agent"] = [bool(v), f"{cfg.agent.preset}: {v}" if v else f"`{exe}` not found or broken"]
    out["agent"] = _AGENT_CACHE["agent"]
    if cfg.agent.preset == "claude":
        t = is_trusted(cfg.agent.cwd)
        out["trust"] = [t, "agent folder trusted by Claude Code" if t else f"run `{APP_SLUG} init` to trust it"]
    out["phone"] = ([True, f"{devs[0].get('name') or 'phone'}, paired "
                     + time.strftime("%Y-%m-%d %H:%M", time.localtime(devs[0].get("added", 0)))]
                    if devs else [False, "no phone paired yet: scan the code"])
    out["deepgram"] = "DEEPGRAM_API_KEY" in cli.env_names(env_path(cfg)) | set(os.environ)
    out["connected"] = phone_connected
    out["last_heard"] = (time.strftime("%H:%M:%S", time.localtime(last_heard)) if last_heard else "")
    out["devices"] = [{"id": d["device_id"], "name": d.get("name") or "phone", "added": d.get("added", 0),
                       "paired": time.strftime("%Y-%m-%d %H:%M", time.localtime(d.get("added", 0)))} for d in devs]
    # P6: is the safety helper its own OS user? In-process = the agent could undo the safety gates.
    isolated = helper_mode in ("service", "daemon")
    out["helper"] = [isolated, "safety helper: running as its own user" if isolated else
                     "safety helper: not isolated (re-run the installer to add it)"]
    from relay.agents import load_presets
    import shutil
    out["agent_now"] = {"preset": cfg.agent.preset, "folder": str(cfg.agent.cwd)}
    out["agents"] = [{"preset": k, "status": p["status"], "found": bool(shutil.which(p["first"][0]))}
                     for k, p in load_presets().items() if k != "custom"]
    out["permissions"] = {"admin_actions": "off"}  # P4a: phone-approved admin installs, not built yet
    return out


def desktop_shortcut(cfg, desktop: Path | None = None) -> Path:
    """A Desktop icon that opens the control panel (Handby.url on Windows, Handby.webloc on a Mac).
    ponytail: a shortcut, not a tray/menu-bar app; add one when the app is a signed bundle."""
    import plistlib
    desktop = desktop or Path.home() / "Desktop"
    from relay.config import local_token  # O-0138 final A2: the icon opens the page with the install's token
    url = f"http://127.0.0.1:{cfg.speak_port}/setup#t={local_token(cfg.home)}"
    desktop.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        f = desktop / f"{APP_NAME}.url"
        f.write_bytes(f"[InternetShortcut]\r\nURL={url}\r\n".encode("ascii"))  # write_text doubles \r on Windows
    else:
        f = desktop / f"{APP_NAME}.webloc"
        f.write_bytes(plistlib.dumps({"URL": url}))
    return f


def qr_svg(text: str) -> str:
    import io
    import qrcode
    import qrcode.image.svg
    buf = io.BytesIO()
    qrcode.make(text, image_factory=qrcode.image.svg.SvgPathFillImage, border=2).save(buf)
    return buf.getvalue().decode("utf-8").replace(' id="qr-path"', "")  # O-0208: the page shows 3 QRs; ids must be unique


PAGE = (ROOT / "relay" / "panel.html").read_text(encoding="utf-8")


@functools.lru_cache(maxsize=1)
def fonts_css() -> str:
    """O-0172: the iPhone app's fonts (Fraunces, DM Sans; SIL OFL, licences in relay/fonts/) inlined, so the page
    needs no font route and no network. ~800 KB once per window open, from this computer. Missing = system fonts."""
    import base64
    out = []
    for family, f in (("Fraunces", "Fraunces.ttf"), ("DM Sans", "DMSans.ttf")):
        try:
            b = base64.b64encode((ROOT / "relay" / "fonts" / f).read_bytes()).decode("ascii")
        except OSError:
            continue
        out.append(f'@font-face{{font-family:"{family}";src:url(data:font/ttf;base64,{b}) format("truetype");'
                   'font-weight:100 900;font-display:swap}')
    return "\n".join(out)


def page() -> str:
    from html import escape
    return (PAGE.replace("{{fonts}}", fonts_css()).replace("{{app}}", escape(APP_NAME)).replace("{{slug}}", APP_SLUG).replace("{{link}}", escape(APP_LINK, quote=True))
            .replace("{{tailscale}}", escape(TAILSCALE_IOS, quote=True))
            .replace("{{deepgram}}", escape(DEEPGRAM_SIGNUP, quote=True))
            .replace("{{qr_tailscale}}", qr_svg(TAILSCALE_IOS)).replace("{{qr_app}}", qr_svg(APP_LINK)))
