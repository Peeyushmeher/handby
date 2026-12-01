import pytest


@pytest.fixture(autouse=True)
def _own_claude_json(tmp_path, monkeypatch):
    """`init --agent claude` marks the agent folder trusted in Claude Code's state file: never the real one."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


@pytest.fixture(autouse=True)
def _no_real_claude(monkeypatch):
    """O-0135: /setup/status checks `claude auth status` / `codex login status`; tests never run the real ones."""
    try:
        from relay import main
    except Exception:  # some tests run without the relay's heavy deps
        return
    monkeypatch.setattr(main, "_agent_exe", lambda preset: None)  # never the real Claude Code / Codex
    # O-0138 final A2: tests written before the local token keep working; tests/test_security_fixes switches it on
    monkeypatch.setattr(main, "LOCAL_TOKEN_REQUIRED", False)


@pytest.fixture(autouse=True)
def _no_real_keyring(monkeypatch):
    """hb-win-test B2: the in-process helper keeps cards in the OS keyring; tests never touch the real one."""
    try:
        import keyring
    except Exception:
        return
    d = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, u: d.get((s, u)))
    monkeypatch.setattr(keyring, "set_password", lambda s, u, v: d.__setitem__((s, u), v))
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: d.pop((s, u)))


@pytest.fixture(autouse=True)
def _fake_os_state_store(monkeypatch):
    """Re-test 3 G1: the relay keeps its watch baseline and Stop flag in the OS keychain; tests use a dict."""
    try:
        from relay import approvals
    except Exception:
        return

    class Fake:
        def __init__(self):
            self.d = {}

        def get_password(self, service, user):
            return self.d.get((service, user))

        def set_password(self, service, user, value):
            self.d[(service, user)] = value

        def delete_password(self, service, user):
            self.d.pop((service, user), None)
    monkeypatch.setattr(approvals.StateStore, "backend", Fake())


class _CoreHelper:
    """The real helper Core in this process (in-process mode): call() as the owner, web() as the phone's HTTPS."""

    def __init__(self, data):
        from relay.helper.core import Core
        self.core = Core(data, {"pc_name": "test-pc", "pair_url": "https://127.0.0.1:18788", "pair_mode": "lan",
                                "cert_fp": "ab" * 32, "lk_relay_url": "ws://127.0.0.1:17880",
                                "lk_phone_url": "ws://127.0.0.1:17880", "mode": "inprocess"},
                         kicker=lambda identity: None)

    def call(self, method, args=None):
        import json
        return json.loads(json.dumps(self.core.dispatch(method, json.loads(json.dumps(args or {})), "owner")))

    def web(self, method, args):
        return self.core.dispatch(method, args, "web")


@pytest.fixture
def helper(tmp_path_factory):
    """P6 integration: the helper the relay talks to. Default: the real Core in-process. HANDBY_TEST_HELPER=pipe:
    a real helper process on a test pipe/socket (tests/helper_pipe.py)."""
    import os
    data = tmp_path_factory.mktemp("helper-data")
    if os.environ.get("HANDBY_TEST_HELPER") == "pipe":
        from helper_pipe import PipeHelper
        h = PipeHelper(data)
        yield h
        h.close()
        return
    yield _CoreHelper(data)
