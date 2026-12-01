"""Per-user config: $BV_CONFIG, else <home>/config.json; home = $BV_HOME or ~/.<slug>/. Stdlib only.

Secrets never live here; they go in env_path(cfg) (<home>/.env).
"""
from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from relay.naming import APP_SLUG

ADAPTERS = ("herdr", "headless")
MODES = ("tailscale", "lan")
TTS_ENGINES = ("kokoro",)  # local only; kept as a key so existing config.json files still load
PORTS = ("livekit_port", "speak_port", "token_port")
PATHS = ("home", "cwd", "terminal_file")


@dataclass(frozen=True)
class AgentConfig:
    adapter: str = "headless"          # "herdr" | "headless"
    preset: str = "claude"             # key in relay/agent_presets.json, or "custom"
    cmd: list[str] = field(default_factory=list)   # custom only
    cwd: Path | None = None            # the agent's working folder (load_config defaults it to home/"agent")
    terminal_file: Path | None = None  # herdr: JSON file with {"terminal": id}
    capture_reply: bool | None = None  # None = preset default


@dataclass(frozen=True)
class NetworkConfig:
    mode: str = "tailscale"            # "tailscale" | "lan"
    host: str = ""                     # MagicDNS name / tailnet IP / LAN IP
    public_livekit_url: str = ""


@dataclass(frozen=True)
class Config:
    home: Path
    user_name: str = "you"
    agent: AgentConfig = field(default_factory=AgentConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    livekit_port: int = 7880
    speak_port: int = 8787
    token_port: int = 8788
    stt_model: str = "nova-3"
    stt_language: str = "en"
    stt_endpointing_ms: int = 700
    tts_engine: str = "kokoro"
    tts_voice: str = "af_heart"
    log_transcripts: bool = False
    legacy_open_token: bool = False
    legacy_phone_id: str = ""
    pc_voice: bool = False  # O-0153: talk in this PC's window too, and switch phone <-> PC (off = no change)
    pc_voice_suggest: bool = False  # O-0192: offer a switch (never makes one); needs pc_voice too
    agent_recovery: bool = False  # O-0196: after a restart, resume the `handby agent start` terminal (herdr)


def home_dir() -> Path:
    return Path(os.environ["BV_HOME"]) if os.environ.get("BV_HOME") else Path.home() / f".{APP_SLUG}"


def env_path(cfg: Config) -> Path:
    return cfg.home / ".env"


def _build(cls, data: dict, prefix: str = ""):
    if not isinstance(data, dict):
        raise ValueError(f"config: {prefix.rstrip('.') or 'top level'} must be an object")
    names = {f.name for f in dataclasses.fields(cls)}
    for k in data:
        if k not in names:
            raise ValueError(f"config: unknown key '{prefix}{k}'")
    kw = {}
    for k, v in data.items():
        if k == "agent":
            v = _build(AgentConfig, v, "agent.")
        elif k == "network":
            v = _build(NetworkConfig, v, "network.")
        elif k in PATHS and v is not None:
            v = Path(v)
        kw[k] = v
    return kw


def _validate(cfg: Config) -> None:
    for p in PORTS:
        v = getattr(cfg, p)
        if type(v) is not int or not 1 <= v <= 65535:
            raise ValueError(f"config: {p} must be an integer 1-65535, got {v!r}")
    if cfg.network.mode not in MODES:
        raise ValueError(f"config: network.mode must be one of {MODES}, got {cfg.network.mode!r}")
    if cfg.tts_engine not in TTS_ENGINES:
        raise ValueError(f"config: tts_engine must be one of {TTS_ENGINES}, got {cfg.tts_engine!r}")
    if type(cfg.pc_voice) is not bool:
        raise ValueError(f"config: pc_voice must be true or false, got {cfg.pc_voice!r}")
    if type(cfg.pc_voice_suggest) is not bool:
        raise ValueError(f"config: pc_voice_suggest must be true or false, got {cfg.pc_voice_suggest!r}")
    if type(cfg.agent_recovery) is not bool:
        raise ValueError(f"config: agent_recovery must be true or false, got {cfg.agent_recovery!r}")
    a = cfg.agent
    if a.adapter not in ADAPTERS:
        raise ValueError(f"config: agent.adapter must be one of {ADAPTERS}, got {a.adapter!r}")
    if not isinstance(a.cmd, list) or not all(isinstance(x, str) for x in a.cmd):
        raise ValueError("config: agent.cmd must be a list of strings (argv), not a shell string")
    if a.preset == "custom" and not a.cmd:
        raise ValueError("config: agent.preset 'custom' needs agent.cmd")


def load_config(path: Path | None = None) -> Config:
    path = Path(path or os.environ.get("BV_CONFIG") or home_dir() / "config.json")
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    kw = _build(Config, data)
    kw.setdefault("pc_voice", True)  # no key (configs from before talking here existed) = on; an explicit false stays
    kw.setdefault("home", home_dir())
    kw.setdefault("agent", {})
    agent = AgentConfig(**kw["agent"])
    if agent.cwd is None:
        agent = dataclasses.replace(agent, cwd=kw["home"] / "agent")
    kw["agent"] = agent
    kw["network"] = NetworkConfig(**kw.get("network", {}))
    cfg = Config(**kw)
    _validate(cfg)
    return cfg


def _jsonable(v):
    return str(v) if isinstance(v, Path) else v


def save_config(cfg: Config, path: Path) -> None:
    _validate(cfg)
    data = {k: _jsonable(v) for k, v in dataclasses.asdict(cfg).items()}
    for sub in ("agent", "network"):
        data[sub] = {k: _jsonable(v) for k, v in data[sub].items() if v is not None}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    lock_home(path.parent)


_POSIX = os.name != "nt"


def lock_home(home: Path) -> None:
    """O-0138 S11 + final B6: the home folder holds phone photos, receipts, screen frames, the audit log: owner-only.
    Mac/Linux: 700. Windows: the profile's ACL is NOT enough (a sandbox group like CodexSandboxUsers can have read
    access), so: no inherited entries, only this user and SYSTEM, and everything inside inherits that."""
    home = Path(home)
    if not home.is_dir():
        return
    if _POSIX:
        os.chmod(home, 0o700)
        return
    import getpass
    import re
    import subprocess
    user = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}".lstrip("\\")
    keep = {user.lower(), getpass.getuser().lower(), "nt authority\\system"}
    run = lambda *a: subprocess.run(["icacls", str(home), *a], capture_output=True, text=True)  # noqa: E731
    run("/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F")
    for line in run().stdout.splitlines():  # drop every other explicit entry (e.g. a sandbox group's)
        m = re.match(r"^(?:.*?\s{2,}|" + re.escape(str(home)) + r"\s)?\s*(.+?):\(", line.strip())
        who = m.group(1).strip() if m else ""
        if who and who.lower() not in keep and who.split("\\")[-1].lower() not in keep:
            run("/remove:g", who)
    subprocess.run(["icacls", str(home / "*"), "/reset", "/T", "/C", "/Q"], capture_output=True)  # inherit that


# ---------- O-0138 final A2: one token per install for the local (127.0.0.1) API ----------

TOKEN_HEADER = "X-Handby-Token"


def local_token(home: Path) -> str:
    """<home>/.local-token (owner-only). Every caller of the local API sends it, so another OS user, a sandbox
    running as another user, or a container can't drive Handby. ponytail: a same-user agent can read it (P6)."""
    import secrets
    p = Path(home) / ".local-token"
    try:
        t = p.read_text(encoding="utf-8").strip()
        if len(t) >= 32:
            return t
    except OSError:
        pass
    from relay.tls import write_private
    p.parent.mkdir(parents=True, exist_ok=True)
    t = secrets.token_urlsafe(32)
    write_private(p, (t + "\n").encode("ascii"))
    return t


def local_headers(home: Path) -> dict:
    return {"Content-Type": "application/json", TOKEN_HEADER: local_token(home)}
