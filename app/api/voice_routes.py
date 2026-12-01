"""Browser voice assistant routes ("Talk to Stupa").

All routes return 404 (WebSocket: close 4404) unless ``voice.enabled`` is true.

Browser protocol (contract for the website widget)
--------------------------------------------------
1. ``POST /voice/web/session`` (no body) from an allowed origin. 200 ->
   ``{"session_id", "token", "ws_url", "expires_in"}``; 503 ``{"code": "busy" |
   "unavailable"}`` -> show "Voice is temporarily unavailable. Please use text chat.";
   429 -> too many attempts.
2. Open ``ws_url`` within ``expires_in`` seconds and send, as the first message,
   ``{"type": "hello", "token": "<token>"}`` (within ``voice.hello_timeout_seconds``).
3. Server -> ``{"type": "ready", "input": {"format": "pcm16", "sample_rate": 16000,
   "channels": 1}, "output": {"format": "pcm16", "sample_rate": <tts rate>, ...},
   "max_call_seconds", "silence_timeout_seconds"}``.
4. Browser -> binary frames: mono signed 16-bit little-endian PCM at 16 kHz,
   at most ``voice.max_frame_bytes`` each (20-100 ms frames recommended).
5. Server -> JSON:
   * ``transcript {final: bool, text}``      caller captions (interim / committed turn)
   * ``assistant_text {generation_id, text}`` assistant caption for the next audio
   * ``audio_start {generation_id, sample_rate}`` following binary frames belong to it
   * ``clear {generation_id}``              stop playback now and drop queued audio;
     ignore binary frames until the next ``audio_start``
   * ``error {code, message}``, ``end {reason}``
   Server -> binary frames: PCM16 mono at ``output.sample_rate``.
6. Browser -> JSON: ``mute {on: bool}`` (audio is ignored while muted; the call
   duration limit keeps running), ``playback_ack {generation_id, done: true}`` when the
   queued audio of a generation finished playing, ``end`` to hang up.

Close codes: 4400 bad message, 4401 bad/expired token, 4403 origin not allowed,
4404 disabled, 4409 busy, 4429 rate limit, 4503 voice unavailable.
"""

from __future__ import annotations

import asyncio
import threading
import json
import uuid
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.api.dependencies import get_rag_pipeline
from app.config.settings import Settings, VoiceConfig, get_settings
from app.services.rag_pipeline import RAGPipeline
from app.services.voice import session_tokens, usage
from app.services.voice import store as voice_store
from app.services.voice import providers as voice_providers
from app.services.voice.session import TransportClosed, VoiceSession
from app.services.voice.voice_turn import make_turn_fn
from app.utils.logger import get_logger
from app.utils.rate_limit import check_rate_limit

logger = get_logger(__name__)

router = APIRouter(prefix="/voice", tags=["voice"])


# --------------------------------------------------------------------------- helpers


def readiness(s: Settings) -> list[str]:
    """Reasons voice cannot take calls (empty = ready). Never contains secret values."""
    problems: list[str] = []
    if not s.voice.enabled:
        problems.append("disabled")
    if not s.deepgram_api_key or not s.deepgram_api_key.get_secret_value().strip():
        problems.append("DEEPGRAM_API_KEY missing")
    key = s.voice_session_signing_key.get_secret_value() if s.voice_session_signing_key else ""
    if len(key.strip()) < 32:
        problems.append("VOICE_SESSION_SIGNING_KEY missing or shorter than 32 characters")
    if not usage.caps_configured(s.voice):
        problems.append("usage caps not configured")
    if not warm_gate.is_ready():
        problems.append("warming up")
    return problems


class _WarmGate:
    """Closed while startup warm-up runs (see app.main._start_voice_warm_up); open otherwise."""

    def __init__(self) -> None:
        self._ready = threading.Event()
        self._ready.set()

    def begin(self) -> None:
        self._ready.clear()

    def done(self) -> None:
        self._ready.set()

    def is_ready(self) -> bool:
        return self._ready.is_set()


warm_gate = _WarmGate()


def _allowed_origins(s: Settings) -> list[str]:
    return list(s.voice.allowed_origins or s.cors.allow_origins)


def _origin_ok(origin: str | None, s: Settings) -> bool:
    return bool(origin) and origin in _allowed_origins(s)


def _ws_url(request: Request, cfg: VoiceConfig) -> str:
    """WebSocket URL for the browser, from ``public_base_url`` or the request."""
    prefix = "/api" if request.url.path.startswith("/api/") else ""
    if cfg.public_base_url:
        parts = urlsplit(cfg.public_base_url)
        scheme, netloc, base_path = parts.scheme, parts.netloc, parts.path.rstrip("/")
    else:
        scheme, netloc, base_path = request.url.scheme, request.url.netloc, ""
    ws_scheme = "wss" if scheme in ("https", "wss") else "ws"
    return urlunsplit((ws_scheme, netloc, f"{base_path}{prefix}/voice/web/stream", "", ""))


class _Admission:
    """Global cap on concurrent calls (single worker, so a process-local counter)."""

    def __init__(self) -> None:
        self.active = 0
        self._lock = asyncio.Lock()

    async def try_acquire(self, limit: int) -> bool:
        async with self._lock:
            if self.active >= limit:
                return False
            self.active += 1
            return True

    async def release(self) -> None:
        async with self._lock:
            self.active = max(0, self.active - 1)


admission = _Admission()


def make_providers(cfg: VoiceConfig, s: Settings):
    """STT/TTS factory (tests replace this module attribute with fakes)."""
    return voice_providers.make_providers(cfg, s)


class WebSocketTransport:
    def __init__(self, ws: WebSocket, cfg: VoiceConfig) -> None:
        self.ws = ws
        self.cfg = cfg
        self._send_lock = asyncio.Lock()
        self._window_start = 0.0
        self._window_count = 0

    async def receive(self) -> bytes | dict:
        try:
            msg = await self.ws.receive()
        except (WebSocketDisconnect, RuntimeError) as e:
            raise TransportClosed() from e
        if msg.get("type") == "websocket.disconnect":
            raise TransportClosed()
        data = msg.get("bytes")
        if data is not None:
            if len(data) > self.cfg.max_frame_bytes:
                raise _ProtocolViolation(4400, "audio frame too large")
            return data
        text = msg.get("text")
        loop_time = asyncio.get_running_loop().time()
        if loop_time - self._window_start >= 1.0:
            self._window_start, self._window_count = loop_time, 0
        self._window_count += 1
        if self._window_count > self.cfg.max_messages_per_second:
            raise _ProtocolViolation(4429, "too many control messages")
        try:
            obj = json.loads(text or "")
        except ValueError as e:
            raise _ProtocolViolation(4400, "invalid JSON") from e
        if not isinstance(obj, dict):
            raise _ProtocolViolation(4400, "message must be an object")
        return obj

    async def send_json(self, data: dict) -> None:
        async with self._send_lock:
            if self.ws.application_state != WebSocketState.CONNECTED:
                raise TransportClosed()
            try:
                await self.ws.send_text(json.dumps(data))
            except (WebSocketDisconnect, RuntimeError) as e:
                raise TransportClosed() from e

    async def send_audio(self, data: bytes) -> None:
        async with self._send_lock:
            if self.ws.application_state != WebSocketState.CONNECTED:
                raise TransportClosed()
            try:
                await self.ws.send_bytes(data)
            except (WebSocketDisconnect, RuntimeError) as e:
                raise TransportClosed() from e


class _ProtocolViolation(TransportClosed):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


async def _close(ws: WebSocket, code: int, reason: str = "") -> None:
    try:
        if ws.application_state == WebSocketState.CONNECTED:
            await ws.close(code=code, reason=reason[:120])
        elif ws.application_state == WebSocketState.CONNECTING:
            await ws.close(code=code)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- routes


@router.get("/health")
async def voice_health():
    s = get_settings()
    if not s.voice.enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    return {"enabled": True, "ready": not readiness(s)}


@router.post("/web/session")
async def create_web_session(request: Request):
    s = get_settings()
    cfg = s.voice
    if not cfg.enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    if not _origin_ok(request.headers.get("origin"), s):
        return JSONResponse(status_code=403, content={"code": "origin_not_allowed"})
    client = request.client.host if request.client else "unknown"
    try:
        check_rate_limit(
            f"voice-session:{client}",
            max_calls=cfg.bootstrap_max_calls,
            window_seconds=cfg.bootstrap_window_seconds,
        )
    except ValueError:
        return JSONResponse(status_code=429, content={"code": "rate_limited"})
    problems = readiness(s)
    if problems:
        logger.warning("voice_not_ready | %s", "; ".join(problems))
        return JSONResponse(status_code=503, content={"code": "unavailable"})
    if admission.active >= cfg.max_concurrent_calls:
        return JSONResponse(status_code=503, content={"code": "busy"})
    adm = await asyncio.to_thread(usage.can_admit, voice_store.get_store(), cfg)
    if not adm.ok:
        logger.warning("voice_admission_refused | %s", adm.reason)
        return JSONResponse(status_code=503, content={"code": "unavailable"})

    session_id = f"voice-{uuid.uuid4().hex}"
    token = session_tokens.issue(
        session_id, s.voice_session_signing_key.get_secret_value(), cfg.session_token_ttl_seconds,
    )
    return {
        "session_id": session_id,
        "token": token,
        "ws_url": _ws_url(request, cfg),
        "expires_in": cfg.session_token_ttl_seconds,
    }


@router.websocket("/web/stream")
async def web_stream(ws: WebSocket, rag: RAGPipeline = Depends(get_rag_pipeline)):
    s = get_settings()
    cfg = s.voice
    if not cfg.enabled:
        await _close(ws, 4404)
        return
    if not _origin_ok(ws.headers.get("origin"), s):
        await _close(ws, 4403)
        return
    if readiness(s):
        await _close(ws, 4503)
        return
    await ws.accept()

    # 1. Authenticate before any paid provider connection.
    try:
        hello = await asyncio.wait_for(ws.receive_json(), cfg.hello_timeout_seconds)
    except (asyncio.TimeoutError, WebSocketDisconnect, ValueError, KeyError, RuntimeError):
        await _close(ws, 4401, "hello required")
        return
    if not isinstance(hello, dict) or hello.get("type") != "hello":
        await _close(ws, 4400, "first message must be hello")
        return
    try:
        session_id = session_tokens.redeem(
            str(hello.get("token") or ""), s.voice_session_signing_key.get_secret_value(),
        )
    except session_tokens.TokenError as e:
        logger.info("voice_token_rejected | %s", e)
        await _close(ws, 4401, "invalid token")
        return

    # 2. Capacity and usage budget.
    if not await admission.try_acquire(cfg.max_concurrent_calls):
        await ws.send_json({"type": "error", "code": "busy",
                            "message": "Voice is busy right now. Please use text chat or try again shortly."})
        await _close(ws, 4409, "busy")
        return
    store = voice_store.get_store()
    session: VoiceSession | None = None
    close_code = 1000
    try:
        adm = await asyncio.to_thread(usage.can_admit, store, cfg)
        if not adm.ok:
            logger.warning("voice_admission_refused | %s", adm.reason)
            await ws.send_json({"type": "error", "code": "unavailable",
                                "message": "Voice is temporarily unavailable. Please use text chat."})
            close_code = 4503
            return

        # 3. The call.
        stt, tts = make_providers(cfg, s)
        session = VoiceSession(
            session_id=session_id,
            transport=WebSocketTransport(ws, cfg),
            stt=stt,
            tts=tts,
            turn_fn=make_turn_fn(rag, cfg),
            cfg=cfg,
        )
        result = await session.run()
        if result.reason == "provider_unavailable":
            close_code = 4503
        if isinstance(session.transport_error, _ProtocolViolation):
            close_code = session.transport_error.code
        if result.first_audio_latencies:
            lat = sorted(result.first_audio_latencies)
            logger.info(
                "voice_latency | sid=%s turns=%d p50=%.2fs max=%.2fs",
                session_id[:12], len(lat), lat[len(lat) // 2], lat[-1],
            )
    except _ProtocolViolation as e:
        close_code = e.code
    finally:
        if session is not None:
            stt_s, tts_c = session.stt_bytes / 32000, session.tts_chars
            await asyncio.to_thread(usage.record, store, stt_s, tts_c)
        await admission.release()
        await _close(ws, close_code)
