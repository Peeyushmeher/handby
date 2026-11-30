"""LiveKit access tokens (HS256) and RemoveParticipant (Twirp JSON), stdlib only: no livekit-api in the helper.
Claims as livekit-api's AccessToken writes them: iss = API key, sub = identity, nbf, exp, video grants."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.request


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def token(api_key: str, api_secret: str, identity: str, ttl_s: int, video: dict, now: float | None = None) -> str:
    now = int(time.time() if now is None else now)
    claims = {"iss": api_key, "sub": identity, "nbf": now, "exp": now + int(ttl_s), "video": video}
    if identity:
        claims["name"] = identity
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(api_secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def join_grants(room: str) -> dict:
    return {"roomJoin": True, "room": room, "canPublish": True, "canSubscribe": True, "canUpdateOwnMetadata": True}


def join_token(api_key: str, api_secret: str, identity: str, room: str, ttl_s: int) -> str:
    return token(api_key, api_secret, identity, ttl_s, join_grants(room))


def http_url(ws_url: str) -> str:
    return ws_url.replace("ws://", "http://", 1).replace("wss://", "https://", 1).rstrip("/")


def remove_participant_request(ws_url: str, api_key: str, api_secret: str, room: str,
                               identity: str) -> urllib.request.Request:
    t = token(api_key, api_secret, "", 60, {"roomAdmin": True, "room": room})
    return urllib.request.Request(f"{http_url(ws_url)}/twirp/livekit.RoomService/RemoveParticipant",
                                  data=json.dumps({"room": room, "identity": identity}).encode(), method="POST",
                                  headers={"Authorization": f"Bearer {t}", "Content-Type": "application/json"})


def remove_participant(ws_url: str, api_key: str, api_secret: str, room: str, identity: str,
                       timeout: float = 5) -> None:
    """Raises on failure (urllib errors). A participant not in the room gives an HTTP 404: callers may ignore it."""
    with urllib.request.urlopen(remove_participant_request(ws_url, api_key, api_secret, room, identity),
                                timeout=timeout):
        pass
