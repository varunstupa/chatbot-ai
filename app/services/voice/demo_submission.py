"""Submit a confirmed voice demo request at most once.

The receiver (``demo_booking.send_email_url``, the website's send-email API) has no
idempotency key, so duplicates are prevented here: the request id is derived from the
session and the confirmed fields, and the store lets only one caller claim it. Only a
definite failure (HTTP 4xx, connection refused / DNS failure before sending) may be
retried. A timeout or HTTP 5xx may have delivered the email, so it becomes UNKNOWN and
is never retried automatically; the caller is told the team will follow up.
Exactly-once delivery cannot be guaranteed without receiver-side deduplication.
"""

from __future__ import annotations

import hashlib
import json
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.services.voice import store as voice_store
from app.utils.logger import get_logger

logger = get_logger(__name__)

PostFn = Callable[[str, dict[str, Any]], tuple[int, str]]


@dataclass
class SubmitResult:
    state: str          # SUCCEEDED | FAILED | UNKNOWN | SKIPPED | SUBMITTING (already in flight)
    request_id: str
    already: bool = False   # an earlier attempt owns this request


def request_id_for(session_id: str, body: dict[str, Any]) -> str:
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8"),
    ).hexdigest()[:20]
    return f"{session_id}:{digest}"


def _definitely_not_sent(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def submit(
    session_id: str,
    body: dict[str, Any],
    *,
    api_url: str,
    enabled: bool,
    post: PostFn,
    store: voice_store.VoiceStore | None = None,
) -> SubmitResult:
    st = store or voice_store.get_store()
    rid = request_id_for(session_id, body)
    try:
        claim = st.claim_demo(rid, session_id, body)
    except Exception:
        logger.exception("voice_demo_store_unavailable")
        return SubmitResult(voice_store.FAILED, rid)
    if not claim.claimed:
        logger.info("voice_demo_already | rid=%s state=%s", rid[-8:], claim.state)
        return SubmitResult(claim.state, rid, already=True)

    if not enabled or not api_url:
        _finish(st, rid, voice_store.SKIPPED, "send-email disabled or no URL")
        return SubmitResult(voice_store.SKIPPED, rid)

    try:
        status, text = post(api_url, body)
    except Exception as e:  # noqa: BLE001 - every outcome must be recorded
        state = voice_store.FAILED if _definitely_not_sent(e) else voice_store.UNKNOWN
        logger.warning("voice_demo_post_error | rid=%s state=%s err=%s", rid[-8:], state, type(e).__name__)
        _finish(st, rid, state, f"{type(e).__name__}: {e}")
        return SubmitResult(state, rid)

    if 200 <= status < 300:
        state = voice_store.SUCCEEDED
    elif 400 <= status < 500:
        state = voice_store.FAILED
    else:
        state = voice_store.UNKNOWN
    logger.info("voice_demo_post_done | rid=%s status=%s state=%s", rid[-8:], status, state)
    _finish(st, rid, state, f"HTTP {status}: {(text or '')[:300]}")
    return SubmitResult(state, rid)


def _finish(st: voice_store.VoiceStore, rid: str, state: str, detail: str) -> None:
    try:
        st.finish_demo(rid, state, detail)
    except Exception:
        logger.exception("voice_demo_finish_failed | rid=%s state=%s", rid[-8:], state)
