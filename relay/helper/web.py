"""Phone-facing HTTPS (plan §2b), served by the helper on token_port with the same cert, so QR pins stay valid and
the relay never sees a phone's bearer secret. Stdlib only. Never logs bodies or headers.

  POST /pair   {code, device_name, key_id?, pub?}  -> {device_id, secret, pc_name, identity}
  GET|POST /token  Bearer                         -> {serverUrl, participantToken}   (GET: the shipped app)
  POST /key    Bearer {key_id, pub}               -> {ok}
  POST /stop   Bearer                             -> {stopped: true}
  POST /resume Bearer                             -> {stopped: false}
  POST /forget Bearer                             -> {removed: true}  (this phone only; body ignored)
  POST /card_nonce Bearer                         -> {nonce, expires_at}       (O-0187, off by default)
  POST /card   Bearer {nonce, number, exp, name, cvc} -> {last4, exp, until}  (one use, helper memory only)
  POST /value  Bearer {id, key_id, sig, value, save?} -> {ok}  (Face ID signature + one typed value, RAM only)
  POST /profile Bearer                            -> {profile}  (the saved address / email, to pre-fill the sheet)
"""
from __future__ import annotations

import json
import logging
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from relay.helper_api import WEB, Dispatch, HelperError

log = logging.getLogger("helper.web")
FAILS_PER_MIN = 5  # failures per IP per minute, then 429 (as relay/main.py)
MAX_BODY = 16 * 1024
STATUS = {"bad_request": 400, "forbidden": 401, "not_found": 404, "conflict": 409, "stopped": 423,
          "denied": 403, "expired": 401}
# route -> (method, needs bearer, body args taken)
ROUTES = {"/pair": ("phone_pair", False, ("code", "device_name", "key_id", "pub")),
          "/token": ("phone_token", True, ()),
          "/key": ("phone_key", True, ("key_id", "pub")),
          "/stop": ("phone_stop", True, ()),
          "/resume": ("phone_resume", True, ()),
          "/forget": ("phone_forget", True, ()),
          "/card_nonce": ("phone_card_nonce", True, ()),  # O-0187
          "/card": ("phone_card", True, ("nonce", "number", "exp", "name", "cvc")),
          "/value": ("phone_value", True, ("id", "key_id", "sig", "value", "save")),  # PLAN-pay2
          "/profile": ("phone_profile_get", True, ())}


class Fails:
    def __init__(self, clock=time.monotonic):
        self.clock, self.by_ip, self.lock = clock, {}, threading.Lock()

    def limited(self, ip: str) -> bool:
        with self.lock:
            t = self.by_ip.setdefault(ip, [])
            t[:] = [x for x in t if self.clock() - x < 60]
            return len(t) >= FAILS_PER_MIN

    def add(self, ip: str) -> None:
        with self.lock:
            self.by_ip.setdefault(ip, []).append(self.clock())


def respond(core: Dispatch, fails: Fails, ip: str, verb: str, path: str, auth: str, body: bytes) -> tuple[int, dict]:
    """(status, json) for one request. Pure, so tests need no socket."""
    route = ROUTES.get(path.split("?", 1)[0])
    if not route or (verb == "GET" and path.split("?", 1)[0] != "/token") or verb not in ("GET", "POST"):
        return 404, {"error": "not found"}
    if fails.limited(ip):
        return 429, {"error": "too many tries; wait a minute"}
    method, bearer, take = route
    try:
        data = json.loads(body) if body.strip() else {}
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return 400, {"error": "want a JSON object"}
    args = {k: data[k] for k in take if k in data}
    if method == "phone_pair" and isinstance(args.get("device_name"), str):
        args["device_name"] = args["device_name"][:64]
    if bearer:
        if not auth.startswith("Bearer ") or not auth[7:].strip():
            fails.add(ip)
            return 401, {"error": "Scan again"}
        args["secret"] = auth[7:].strip()
    try:
        return 200, core.dispatch(method, args, WEB)
    except HelperError as e:
        code = STATUS.get(e.code, 500)
        if code == 401:
            fails.add(ip)
            return 401, {"error": "Scan again"}
        return code, {"error": e.msg or e.code}
    except Exception:
        log.exception("phone route %s failed", path)
        return 500, {"error": "internal"}


class _Handler(BaseHTTPRequestHandler):
    server_version = "helper"
    sys_version = ""
    timeout = 15  # a slow client can't hold a thread forever

    def log_message(self, *a):  # never log request lines with headers or bodies
        pass

    def _go(self, verb: str):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            status, out = 413, {"error": "too large"}
        else:
            body = self.rfile.read(n) if n else b""
            status, out = respond(self.server.core, self.server.fails, self.client_address[0], verb, self.path,
                                  self.headers.get("Authorization", ""), body)
        raw = json.dumps(out).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")


class CertContext:
    """The ssl context for <tls_dir>/cert.pem + key.pem, rebuilt when cert.pem changes (admin_import moves the old
    cert in after the host started: same fp, no re-pair)."""

    def __init__(self, tls_dir):
        from pathlib import Path
        self.dir, self.mtime, self.ctx, self.lock = Path(tls_dir), None, None, threading.Lock()

    def get(self) -> ssl.SSLContext:
        from relay import tls
        with self.lock:
            m = (self.dir / "cert.pem").stat().st_mtime_ns
            if m != self.mtime:
                self.ctx, self.mtime = tls.ssl_context(self.dir / "cert.pem", self.dir / "key.pem"), m
            return self.ctx


class PhoneSite(ThreadingHTTPServer):
    daemon_threads = True
    # review S2: on Windows SO_REUSEADDR lets another socket share the port; POSIX keeps it (restart after TIME_WAIT)
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: nobody else, of any account, may bind this port
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, addr: tuple[str, int], core: Dispatch, ctx: CertContext | None):
        super().__init__(addr, _Handler)
        self.core, self.ctx, self.fails = core, ctx, Fails()

    def finish_request(self, request, client_address):
        # the TLS handshake runs in the per-connection thread, so a stalled client can't block accept()
        if self.ctx:
            request.settimeout(15)
            try:
                request = self.ctx.get().wrap_socket(request, server_side=True)
            except (OSError, ssl.SSLError):
                return
        super().finish_request(request, client_address)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, name="phone-web", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
