"""Short-lived, single-use tokens that let a browser open one voice call.

``POST /voice/web/session`` issues a token bound to a server-generated session id; the
WebSocket accepts it once, before any paid provider connection is opened. The token
limits access mechanics only; it is not proof of a human caller (concurrency and usage
caps do that job). Used nonces live in memory, which matches the single-worker deploy.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from threading import Lock


class TokenError(ValueError):
    pass


_used: dict[str, float] = {}
_lock = Lock()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(session_id: str, key: str, ttl_seconds: int, *, now: float | None = None) -> str:
    payload = {
        "sid": session_id,
        "exp": int((now or time.time()) + ttl_seconds),
        "nonce": secrets.token_urlsafe(12),
        "ch": "web",
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64(hmac.new(key.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def redeem(token: str, key: str, *, now: float | None = None) -> str:
    """Validate and consume ``token``; return its session id or raise ``TokenError``."""
    t = now or time.time()
    try:
        body, sig = (token or "").split(".", 1)
        expected = _b64(hmac.new(key.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    except (ValueError, UnicodeEncodeError) as e:
        raise TokenError("malformed token") from e
    if not hmac.compare_digest(sig, expected):
        raise TokenError("bad signature")
    try:
        payload = json.loads(_unb64(body))
        sid, exp, nonce = str(payload["sid"]), float(payload["exp"]), str(payload["nonce"])
    except (ValueError, KeyError, TypeError) as e:
        raise TokenError("malformed token") from e
    if payload.get("ch") != "web" or not sid:
        raise TokenError("wrong channel")
    if exp < t:
        raise TokenError("expired")
    with _lock:
        for n, e in list(_used.items()):
            if e < t:
                del _used[n]
        if nonce in _used:
            raise TokenError("already used")
        _used[nonce] = exp
    return sid


def reset_for_tests() -> None:
    with _lock:
        _used.clear()
