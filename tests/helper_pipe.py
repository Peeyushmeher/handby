"""HANDBY_TEST_HELPER=pipe: a real helper process (relay.helper.server Host + serve) on a test pipe / socket, as this
same user, with its phone-facing HTTPS on a free loopback port. The tests talk to it exactly as the relay does
(HelperClient: squat check, one connection per call) and as the phone does (HTTPS + bearer).

ponytail: same user, so the peer check gives role owner, and the squat check expects this user's SID; the
real OS-user split (service SID, _handby) is the installer's test service (plan §7.4), not this.
"""
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from relay.helper_api import HelperError

ROOT = Path(__file__).resolve().parents[1]
SERVE = """
import json, sys
sys.path.insert(0, sys.argv[2])
from relay.helper.server import Host, serve
host = Host(json.loads(open(sys.argv[1], encoding="utf-8").read()))
core = host.start()
print("ready", flush=True)
serve(host.listener(), core)
"""
ROUTES = {"phone_pair": "/pair", "phone_token": "/token", "phone_key": "/key", "phone_stop": "/stop",
          "phone_resume": "/resume", "phone_forget": "/forget"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _my_sid() -> str:
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout
    return out.strip().split(",")[-1].strip('"')


class PipeHelper:
    def __init__(self, data: Path):
        from relay.helper.client import HelperClient
        data = Path(data)
        win = sys.platform == "win32"
        addr = rf"\\.\pipe\handby-helper-pytest-{secrets.token_hex(4)}" if win else str(data / "helper.sock")
        sid = _my_sid() if win else None
        self.port = _free_port()
        conf = {"data": str(data / "core"), "mode": "service" if win else "daemon", "owner": "test",
                "pc_name": "test-pc", "network": {"mode": "lan", "host": "127.0.0.1"}, "token_port": self.port,
                "livekit_port": _free_port(), "public_livekit_url": None, "livekit_exe": None,
                "tls_dir": str(data / "core" / "tls"), "addr": addr, "server_sid": sid, "owner_sid": sid,
                "owner_uid": None if win else os.getuid()}
        cf = data / "host.json"
        cf.write_text(json.dumps(conf), encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-c", SERVE, str(cf), str(ROOT)], stdout=subprocess.PIPE,
                                     text=True)
        if self.proc.stdout.readline().strip() != "ready":
            raise RuntimeError("the test helper did not start")
        self.client = HelperClient(addr, sid, connect_wait=30)
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname, self.ctx.verify_mode = False, ssl.CERT_NONE  # self-signed test cert

    def call(self, method, args=None):
        return self.client.call(method, args or {})

    def web(self, method, args):
        """The phone: HTTPS to the helper's web site; `secret` goes as the bearer, never in the body."""
        args = dict(args)
        headers = {"Content-Type": "application/json"}
        if "secret" in args:
            headers["Authorization"] = "Bearer " + args.pop("secret")
        req = urllib.request.Request(f"https://127.0.0.1:{self.port}{ROUTES[method]}", data=json.dumps(args).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise HelperError("forbidden" if e.code in (401, 403) else "conflict" if e.code == 409 else "internal",
                              f"HTTP {e.code}") from None

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
