import json
from pathlib import Path

import pytest

from relay.config import AgentConfig, Config, NetworkConfig, env_path, home_dir, load_config, save_config
from relay.naming import APP_SLUG


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("BV_CONFIG", raising=False)
    monkeypatch.setenv("BV_HOME", str(tmp_path / "home"))


def write(p: Path, data: dict) -> Path:
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_defaults_without_file(tmp_path):
    cfg = load_config(tmp_path / "missing.json")
    assert cfg.home == tmp_path / "home"
    assert cfg.agent == AgentConfig(cwd=tmp_path / "home" / "agent")
    assert cfg.network == NetworkConfig()
    assert (cfg.livekit_port, cfg.speak_port, cfg.token_port) == (7880, 8787, 8788)
    assert cfg.log_transcripts is False and cfg.legacy_open_token is False
    assert env_path(cfg) == tmp_path / "home" / ".env"


def test_roundtrip(tmp_path):
    cfg = Config(home=tmp_path / "h", user_name="Ana",
                 agent=AgentConfig(adapter="headless", preset="custom", cmd=["python", "a.py"],
                                   cwd=tmp_path / "work", capture_reply=True),
                 network=NetworkConfig(mode="lan", host="192.168.1.5"),
                 livekit_port=17880, log_transcripts=True, legacy_phone_id="x")
    p = tmp_path / "c.json"
    save_config(cfg, p)
    assert load_config(p) == cfg


def test_unknown_key_rejected(tmp_path):
    with pytest.raises(ValueError, match="colour"):
        load_config(write(tmp_path / "c.json", {"colour": "red"}))
    with pytest.raises(ValueError, match="agent.flavour"):
        load_config(write(tmp_path / "c.json", {"agent": {"flavour": 1}}))


@pytest.mark.parametrize("port", [0, 70000, "8787", True])
def test_bad_port_rejected(tmp_path, port):
    with pytest.raises(ValueError, match="token_port"):
        load_config(write(tmp_path / "c.json", {"token_port": port}))


def test_bad_mode_rejected(tmp_path):
    with pytest.raises(ValueError, match="wan"):
        load_config(write(tmp_path / "c.json", {"network": {"mode": "wan"}}))


def test_bad_adapter_rejected(tmp_path):
    with pytest.raises(ValueError, match="pty"):
        load_config(write(tmp_path / "c.json", {"agent": {"adapter": "pty"}}))


def test_custom_needs_cmd(tmp_path):
    with pytest.raises(ValueError, match="cmd"):
        load_config(write(tmp_path / "c.json", {"agent": {"preset": "custom"}}))
    with pytest.raises(ValueError, match="cmd"):
        load_config(write(tmp_path / "c.json", {"agent": {"preset": "custom", "cmd": "my-agent --x"}}))


def test_bv_home_env(tmp_path, monkeypatch):
    monkeypatch.delenv("BV_HOME")
    assert home_dir() == Path.home() / f".{APP_SLUG}"
    monkeypatch.setenv("BV_HOME", str(tmp_path / "x"))
    assert home_dir() == tmp_path / "x"
    (tmp_path / "x").mkdir()
    write(tmp_path / "x" / "config.json", {"user_name": "Bo"})
    assert load_config().user_name == "Bo"  # default path = home/config.json
    write(tmp_path / "other.json", {"user_name": "Cy"})
    monkeypatch.setenv("BV_CONFIG", str(tmp_path / "other.json"))
    assert load_config().user_name == "Cy"


def test_tts_engine_is_local_only(tmp_path):
    assert load_config(write(tmp_path / "c.json", {"tts_engine": "kokoro"})).tts_engine == "kokoro"
    with pytest.raises(ValueError, match="tts_engine"):
        load_config(write(tmp_path / "d.json", {"tts_engine": "cloud"}))


def test_paths_with_spaces_unicode(tmp_path, monkeypatch):
    home = tmp_path / "José Pérez" / f".{APP_SLUG}"
    monkeypatch.setenv("BV_HOME", str(home))
    cfg = Config(home=home, agent=AgentConfig(adapter="herdr", cwd=home / "agent",
                                              terminal_file=home / "séssion 1.json"))
    p = home / "config.json"
    save_config(cfg, p)
    assert load_config(p) == cfg
