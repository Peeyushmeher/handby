"""Talking on this computer: on unless config.json says "pc_voice": false; the Talk screen turns it on with a button
(never "edit config.json")."""
import asyncio
import json

from relay.config import Config, NetworkConfig, load_config, save_config


def test_missing_key_is_on_explicit_false_stays_off(tmp_path):
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"user_name": "x"}), encoding="utf-8")  # a config from before the setting existed
    assert load_config(f).pc_voice is True
    f.write_text(json.dumps({"user_name": "x", "pc_voice": False}), encoding="utf-8")
    assert load_config(f).pc_voice is False


def test_upgrade_init_writes_true_and_keeps_an_explicit_false(tmp_path):
    from tests.test_setup_agent import cli
    for before, after in ((None, True), (False, False)):
        home = tmp_path / str(before)
        home.mkdir()
        data = {"user_name": "x", "network": {"mode": "lan", "host": "127.0.0.1"}}
        if before is not None:
            data["pc_voice"] = before
        (home / "config.json").write_text(json.dumps(data), encoding="utf-8")
        a = cli.parser().parse_args(["init", "--non-interactive", "--home", str(home), "--agent", "codex"])
        assert cli.cmd_init(a) == 0
        assert json.loads((home / "config.json").read_text(encoding="utf-8"))["pc_voice"] is after


def test_turn_on_button_writes_true_and_restarts(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    from relay import main, setup
    from test_approvals import wiring

    f = tmp_path / "config.json"
    cfg = Config(home=tmp_path, pc_voice=False, network=NetworkConfig(mode="lan", host="192.0.2.10"))
    save_config(cfg, f)
    monkeypatch.delenv("BV_CONFIG", raising=False)
    restarts = []
    monkeypatch.setattr(main, "_restart_soon", lambda: restarts.append(1))

    async def run():
        w = wiring(tmp_path)
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)  # the Host check
        try:
            r = await c.post("/setup/pc-voice", json={}, headers={"Origin": "https://evil.example"})
            assert r.status == 403 and load_config(f).pc_voice is False and not restarts
            r = await c.post("/setup/pc-voice", json={})
            assert r.status == 200 and load_config(f).pc_voice is True and restarts == [1]
        finally:
            await c.close()
    asyncio.run(run())
    page = setup.page()
    assert 'id="vpcon"' in page and "Turn on talking here" in page and "/setup/pc-voice" in page
    assert '"pc_voice": true' not in page  # never tells people to edit config.json
