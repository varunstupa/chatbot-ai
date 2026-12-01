"""Speech provider interfaces and the Deepgram implementations.

Deepgram is reached directly over its streaming WebSocket APIs (``websockets``, which
ships with ``uvicorn[standard]``) instead of the SDK, so there is one small, testable
adapter per direction:

* STT  ``wss://api.deepgram.com/v1/listen``  in: PCM16 mono 16 kHz, out: JSON results.
* TTS  ``wss://api.deepgram.com/v1/speak``   in: Speak/Flush/Clear JSON, out: PCM16 audio.

The API key stays on the server. Recheck parameter names against the Deepgram docs
when upgrading models:
https://developers.deepgram.com/docs/understand-endpointing-interim-results/
https://developers.deepgram.com/reference/text-to-speech/speak-streaming
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlencode

from app.utils.logger import get_logger

logger = get_logger(__name__)

STT_SAMPLE_RATE = 16000
DEEPGRAM_STT_URL = "wss://api.deepgram.com/v1/listen"
DEEPGRAM_TTS_URL = "wss://api.deepgram.com/v1/speak"


class ProviderError(RuntimeError):
    pass


@dataclass
class STTEvent:
    kind: Literal["speech_started", "transcript", "utterance_end"]
    text: str = ""
    is_final: bool = False
    speech_final: bool = False
    confidence: float = 1.0


@dataclass
class TTSEvent:
    kind: Literal["audio", "flushed", "cleared"]
    audio: bytes = b""


class StreamingSTT(Protocol):
    async def connect(self) -> None: ...
    async def send_audio(self, pcm16: bytes) -> None: ...
    async def keepalive(self) -> None: ...
    def events(self) -> AsyncIterator[STTEvent]: ...
    async def close(self) -> None: ...


class StreamingTTS(Protocol):
    sample_rate: int

    async def connect(self) -> None: ...
    async def speak(self, text: str) -> None: ...
    async def flush(self) -> None: ...
    async def clear(self) -> None: ...
    def events(self) -> AsyncIterator[TTSEvent]: ...
    async def close(self) -> None: ...


# websockets logs request headers (including Authorization) at DEBUG; this logger never
# goes below INFO, so a global DEBUG log level cannot write the Deepgram key to logs.
_ws_logger = logging.getLogger("app.voice.deepgram_ws")
_ws_logger.setLevel(logging.INFO)


async def _connect(url: str, api_key: str, timeout: float):
    from websockets.asyncio.client import connect

    try:
        return await connect(
            url,
            additional_headers={"Authorization": f"Token {api_key}"},
            open_timeout=timeout,
            max_size=2**22,
            logger=_ws_logger,
            # No WebSocket pings: Deepgram is kept alive by audio and KeepAlive messages. Pings
            # timed out (and dropped the call) when startup work briefly starved the event loop.
            ping_interval=None,
        )
    except Exception as e:  # noqa: BLE001 - surface every connect failure the same way
        # Never include the URL's headers (key) in the message.
        raise ProviderError(f"Deepgram connect failed: {type(e).__name__}: {e}") from e


def _close_cause(e: BaseException) -> str:
    """Why a connection closed without a close frame (e.g. a reset by the network)."""
    cause = e.__cause__ or e.__context__
    return f" cause={type(cause).__name__}: {cause}" if cause else ""


class DeepgramSTT:
    def __init__(
        self,
        api_key: str,
        *,
        model: str,
        language: str,
        endpointing_ms: int,
        utterance_end_ms: int,
        timeout: float,
        keyterms: list[str] | None = None,
    ) -> None:
        self._key = api_key
        self._timeout = timeout
        params = {
            "model": model,
            "language": language,
            "encoding": "linear16",
            "sample_rate": STT_SAMPLE_RATE,
            "channels": 1,
            "interim_results": "true",
            "endpointing": endpointing_ms,
            "utterance_end_ms": utterance_end_ms,
            "vad_events": "true",
            "smart_format": "true",
            "punctuate": "true",
        }
        query = list(params.items())
        # nova-3 keyterm prompting: repeated "keyterm" parameters ("Stupa" not "stupid").
        query += [("keyterm", t) for t in (keyterms or []) if t.strip()]
        self._url = f"{DEEPGRAM_STT_URL}?{urlencode(query)}"
        self._ws = None
        self._closing = False

    async def connect(self) -> None:
        # Also used to reconnect after a dropped connection (see VoiceSession._stt_loop).
        self._closing = False
        self._ws = await _connect(self._url, self._key, self._timeout)

    async def send_audio(self, pcm16: bytes) -> None:
        if self._ws is not None and pcm16:
            try:
                await self._ws.send(pcm16)
            except Exception as e:  # noqa: BLE001
                raise ProviderError(f"Deepgram STT send failed: {type(e).__name__}") from e

    async def keepalive(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.send(json.dumps({"type": "KeepAlive"}))
            except Exception as e:  # noqa: BLE001
                raise ProviderError(f"Deepgram STT keepalive failed: {type(e).__name__}") from e

    async def events(self) -> AsyncIterator[STTEvent]:
        from websockets.exceptions import ConnectionClosed

        ws = self._ws
        if ws is None:
            raise ProviderError("STT not connected")
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    continue
                try:
                    data = json.loads(msg)
                except ValueError:
                    continue
                kind = data.get("type")
                if kind == "Results":
                    alts = (data.get("channel") or {}).get("alternatives") or [{}]
                    yield STTEvent(
                        "transcript",
                        text=str(alts[0].get("transcript") or ""),
                        is_final=bool(data.get("is_final")),
                        speech_final=bool(data.get("speech_final")),
                        confidence=float(alts[0].get("confidence", 1.0) or 0.0),
                    )
                elif kind == "SpeechStarted":
                    yield STTEvent("speech_started")
                elif kind == "UtteranceEnd":
                    yield STTEvent("utterance_end")
        except ConnectionClosed as e:
            if not self._closing:
                raise ProviderError(f"Deepgram STT closed: code={e.code} reason={e.reason!r}{_close_cause(e)}") from e
            return
        if not self._closing:
            raise ProviderError("Deepgram STT closed unexpectedly")

    async def close(self) -> None:
        self._closing = True
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            await asyncio.wait_for(ws.send(json.dumps({"type": "CloseStream"})), 2)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(ws.close(), 3)
        except Exception:  # noqa: BLE001
            pass


class DeepgramTTS:
    def __init__(self, api_key: str, *, voice: str, sample_rate: int, timeout: float) -> None:
        self._key = api_key
        self._timeout = timeout
        self.sample_rate = sample_rate
        params = {"model": voice, "encoding": "linear16", "sample_rate": sample_rate}
        self._url = f"{DEEPGRAM_TTS_URL}?{urlencode(params)}"
        self._ws = None
        self._closing = False
        self._send_lock: asyncio.Lock | None = None

    async def connect(self) -> None:
        self._ws = await _connect(self._url, self._key, self._timeout)

    async def _send(self, payload: dict) -> None:
        if self._ws is None:
            raise ProviderError("TTS not connected")
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        async with self._send_lock:  # turn task (Speak/Flush) and barge-in (Clear) both send
            try:
                await self._ws.send(json.dumps(payload))
            except Exception as e:  # noqa: BLE001
                raise ProviderError(f"Deepgram TTS send failed: {type(e).__name__}") from e

    async def speak(self, text: str) -> None:
        if text.strip():
            await self._send({"type": "Speak", "text": text})

    async def flush(self) -> None:
        await self._send({"type": "Flush"})

    async def clear(self) -> None:
        await self._send({"type": "Clear"})

    async def events(self) -> AsyncIterator[TTSEvent]:
        from websockets.exceptions import ConnectionClosed

        ws = self._ws
        if ws is None:
            raise ProviderError("TTS not connected")
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    yield TTSEvent("audio", audio=msg)
                    continue
                try:
                    data = json.loads(msg)
                except ValueError:
                    continue
                kind = data.get("type")
                if kind == "Flushed":
                    yield TTSEvent("flushed")
                elif kind == "Cleared":
                    yield TTSEvent("cleared")
                elif kind == "Warning":
                    logger.warning("deepgram_tts_warning | %s", str(data.get("description") or data)[:200])
                elif kind == "Error":
                    raise ProviderError(f"Deepgram TTS error: {str(data)[:300]}")
        except ConnectionClosed as e:
            if not self._closing:
                raise ProviderError(f"Deepgram TTS closed: code={e.code} reason={e.reason!r}{_close_cause(e)}") from e
            return
        if not self._closing:
            raise ProviderError("Deepgram TTS closed unexpectedly")

    async def close(self) -> None:
        self._closing = True
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            await asyncio.wait_for(ws.send(json.dumps({"type": "Close"})), 2)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(ws.close(), 3)
        except Exception:  # noqa: BLE001
            pass


def make_providers(cfg, settings) -> tuple[StreamingSTT, StreamingTTS]:
    """Build the STT/TTS pair for one call from ``VoiceConfig`` (+ the Deepgram key in ``settings``)."""
    api_key = settings.deepgram_api_key.get_secret_value()
    stt = DeepgramSTT(
        api_key,
        model=cfg.stt_model,
        language=cfg.language,
        endpointing_ms=cfg.endpointing_ms,
        utterance_end_ms=cfg.utterance_end_ms,
        timeout=cfg.provider_timeout_seconds,
        keyterms=cfg.stt_keyterms if cfg.stt_model.startswith("nova-3") else None,
    )
    tts = DeepgramTTS(
        api_key,
        voice=cfg.tts_voice,
        sample_rate=cfg.tts_sample_rate,
        timeout=cfg.provider_timeout_seconds,
    )
    return stt, tts
