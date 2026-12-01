"""One voice call: caller audio -> STT -> turn (demo / RAG) -> TTS -> caller audio.

Four supervised tasks run for the whole call:

* input     browser audio frames -> STT; control messages (mute, playback_ack, end)
* stt       transcript events -> captions, barge-in, complete turns
* tts       synthesized audio -> browser (tagged by an ``audio_start`` marker)
* watchdog  playback completion, keepalive, max duration, silence, usage cap, errors

The audio reader never waits for the LLM: each response runs in its own task with a
monotonically increasing ``generation_id``. When the caller speaks over the assistant
(``barge_in_min_chars`` of transcript), the active generation is invalidated, its task
cancelled, Deepgram's TTS buffer cleared, and the browser told to ``clear`` its queue.
Late audio from an old generation is dropped until Deepgram confirms ``Cleared``.

"Finished sending" is not "finished hearing": a response ends when synthesis is done
and its audio duration has elapsed since the first chunk was sent (or the browser acks
playback). Only then does the call go back to LISTENING and the silence timer restart.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from app.config.settings import VoiceConfig
from app.services import demo_booking
from app.services.voice import voice_turn
from app.services.voice.providers import (
    STT_SAMPLE_RATE,
    ProviderError,
    StreamingSTT,
    StreamingTTS,
)
from app.services.voice.text_for_speech import SpeechChunker
from app.services.voice.utterance import UtteranceAssembler
from app.utils.logger import get_logger

logger = get_logger(__name__)

_KEEPALIVE_SECONDS = 4.0
_PLAYBACK_GRACE_SECONDS = 0.3
_CLEAR_CONFIRM_TIMEOUT = 2.0
_GOODBYE_MAX_SECONDS = 8.0
_STT_RECONNECTS = 3  # dropped speech-to-text connections reopened per call
_JOIN_WINDOW_SECONDS = 5.0  # speech within this time after an unanswered turn started joins it
_FILLER_HOLD_SECONDS = 1.5  # how long "Okay." alone waits for the rest of the sentence
# Utterances that are only a discourse marker; the real sentence usually follows.
_FILLER_ONLY = re.compile(
    r"^\s*(?:(?:okay|ok|fine|hmm+|so|actually|alright|right|well|see|achha|acha|accha|um+|uh+)[\s,.!]*)+$",
    re.IGNORECASE,
)
_FLUSH_INTERVAL_SECONDS = 2.5
_MAX_STREAMING_FLUSHES_PER_MINUTE = 15  # Deepgram allows 20; 5 kept for end-of-answer


class State(str, Enum):
    CONNECTING = "CONNECTING"
    LISTENING = "LISTENING"
    GENERATING = "GENERATING"
    SPEAKING = "SPEAKING"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


class TransportClosed(Exception):
    """The browser connection is gone."""


class Transport(Protocol):
    async def receive(self) -> bytes | dict: ...
    async def send_json(self, data: dict) -> None: ...
    async def send_audio(self, data: bytes) -> None: ...


@dataclass
class _Generation:
    id: int
    user_text: str | None          # None: assistant-initiated speech (greeting, goodbye)
    started_at: float
    route: str | None = None
    task: asyncio.Task | None = None
    marker: Any = None
    sent: list[str] = field(default_factory=list)
    unflushed: int = 0             # Speak messages since the last Flush
    flushes_sent: int = 0
    flushes_done: int = 0
    final_flush: bool = False
    last_flush_at: float = 0.0
    synthesis_done: bool = False
    audio_ms: float = 0.0
    first_audio_at: float | None = None
    finished: bool = False
    hangup_after: bool = False     # end the call once this reply has been heard
    demo_snapshot: Any = None      # demo (phase, step) when this turn started (for joining)


@dataclass
class CallResult:
    reason: str
    stt_seconds: float
    tts_chars: int
    duration_seconds: float
    turns: int
    first_audio_latencies: list[float] = field(default_factory=list)


class VoiceSession:
    def __init__(
        self,
        *,
        session_id: str,
        transport: Transport,
        stt: StreamingSTT,
        tts: StreamingTTS,
        turn_fn: voice_turn.TurnFn,
        cfg: VoiceConfig,
        clock: Callable[[], float] = time.monotonic,
        tick_seconds: float = 0.1,
        chars_per_second: float = 15.0,
    ) -> None:
        self.session_id = session_id
        self.transport = transport
        self.stt = stt
        self.tts = tts
        self.turn_fn = turn_fn
        self.cfg = cfg
        self.clock = clock
        self.tick = tick_seconds
        self.chars_per_second = chars_per_second

        self.state = State.CONNECTING
        self.assembler = UtteranceAssembler(cfg.max_utterance_chars)
        self.gen: _Generation | None = None
        self._next_gen_id = 0
        self._drop_audio = False
        self._drop_since = 0.0
        self._ack_done_gen: int | None = None
        self._fatal: BaseException | None = None
        self._tts_cap_hit = False
        self._flush_times: deque[float] = deque()
        self.muted = False
        self.transport_error: TransportClosed | None = None
        self._stt_reconnects = 0
        self._tts_reconnects = 0
        self._stt_reconnecting = False
        # (text, route, start time, demo snapshot) of a turn interrupted before any reply.
        self._unanswered: tuple[str, str | None, float, Any] | None = None
        # A filler-only utterance ("Okay.") waiting briefly for the rest of the sentence.
        self._held: tuple[str, asyncio.Task] | None = None
        # Set when a goodbye reply has finished playing; the watchdog then ends the call.
        self._hangup_requested = False

        self.started_at = 0.0
        self.last_activity = 0.0
        self._last_stt_send = 0.0
        self.stt_bytes = 0
        self.tts_chars = 0
        self.turns = 0
        self.latencies: list[float] = []

    # ------------------------------------------------------------------ lifecycle

    async def run(self) -> CallResult:
        self.started_at = self.clock()
        reason = "internal_error"
        tasks: list[asyncio.Task] = []
        try:
            try:
                await asyncio.wait_for(
                    asyncio.gather(self.stt.connect(), self.tts.connect()),
                    self.cfg.provider_timeout_seconds,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("voice_provider_connect_failed | %s", e)
                await self._send({"type": "error", "code": "provider_unavailable",
                                  "message": "Voice is temporarily unavailable. Please use text chat."})
                reason = "provider_unavailable"
                return self._result(reason)

            now = self.clock()
            self.last_activity = self._last_stt_send = now
            self.state = State.LISTENING
            await self._send({
                "type": "ready",
                "session_id": self.session_id,
                "input": {"format": "pcm16", "sample_rate": STT_SAMPLE_RATE, "channels": 1},
                "output": {"format": "pcm16", "sample_rate": self.tts.sample_rate, "channels": 1},
                "max_call_seconds": self.cfg.max_call_seconds,
                "silence_timeout_seconds": self.cfg.silence_timeout_seconds,
            })
            tasks = [
                asyncio.create_task(self._input_loop(), name="voice-input"),
                asyncio.create_task(self._stt_loop(), name="voice-stt"),
                asyncio.create_task(self._tts_loop(), name="voice-tts"),
                asyncio.create_task(self._watchdog(), name="voice-watchdog"),
            ]
            try:
                await self._speak_system(self.cfg.greeting)
            except ProviderError as e:
                self._fatal = e
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            reason = self._reason_from(done.pop())
            return self._result(reason)
        finally:
            self.state = State.CLOSING
            await self._cancel_generation()
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for closer in (self.stt.close, self.tts.close):
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    logger.warning("voice_provider_close_failed", exc_info=True)
            await self._send({"type": "end", "reason": reason})
            self.state = State.CLOSED
            logger.info(
                "voice_call_end | sid=%s reason=%s duration=%.1fs stt=%.1fs tts_chars=%d turns=%d",
                self.session_id[:12], reason, self.clock() - self.started_at,
                self.stt_bytes / (STT_SAMPLE_RATE * 2), self.tts_chars, self.turns,
            )

    def _reason_from(self, task: asyncio.Task) -> str:
        if task.cancelled():
            return "cancelled"
        exc = task.exception()
        if exc is None:
            return str(task.result() or "ended")
        if isinstance(exc, TransportClosed):
            self.transport_error = exc
            return "protocol_violation" if getattr(exc, "code", None) else "disconnected"
        if isinstance(exc, ProviderError):
            logger.warning("voice_provider_error | sid=%s %s", self.session_id[:12], exc)
            asyncio.ensure_future(self._send({
                "type": "error", "code": "provider_error",
                "message": "The voice connection had a problem. Please try again or use text chat.",
            }))
            return "provider_error"
        logger.error("voice_session_failed | sid=%s", self.session_id[:12], exc_info=exc)
        return "internal_error"

    def _result(self, reason: str) -> CallResult:
        return CallResult(
            reason=reason,
            stt_seconds=self.stt_bytes / (STT_SAMPLE_RATE * 2),
            tts_chars=self.tts_chars,
            duration_seconds=self.clock() - self.started_at,
            turns=self.turns,
            first_audio_latencies=list(self.latencies),
        )

    async def _send(self, data: dict) -> None:
        try:
            await asyncio.shield(self.transport.send_json(data))
        except (TransportClosed, RuntimeError, ConnectionError):
            pass

    # ------------------------------------------------------------------ loops

    async def _input_loop(self) -> str:
        while True:
            msg = await self.transport.receive()
            if isinstance(msg, (bytes, bytearray)):
                if self.muted or self.state == State.CLOSING:
                    continue
                self.stt_bytes += len(msg)
                self._last_stt_send = self.clock()
                try:
                    await self.stt.send_audio(bytes(msg))
                except ProviderError:
                    # Connection dropped: the STT loop reconnects (or ends the call if it can't).
                    continue
                continue
            kind = msg.get("type")
            if kind == "end":
                return "client_end"
            if kind == "mute":
                self.muted = bool(msg.get("on"))
            elif kind == "playback_ack" and msg.get("done"):
                gid = msg.get("generation_id")
                if isinstance(gid, int):
                    self._ack_done_gen = gid

    async def _stt_loop(self) -> str:
        """Speech-to-text events; a dropped Deepgram connection is reconnected, not fatal.

        Deepgram connections occasionally close mid-call (code 1006, no reason) - in testing
        after ~75-100 s, and real callers have network blips. Up to _STT_RECONNECTS times per
        call the connection is reopened and the call continues; words spoken during the
        reconnect gap (about a second) are lost, and the caller is not told.
        """
        while True:
            try:
                return await self._stt_events()
            except ProviderError as e:
                if self.state == State.CLOSING or self._stt_reconnects >= _STT_RECONNECTS:
                    raise
                self._stt_reconnects += 1
                logger.warning(
                    "voice_stt_reconnect | sid=%s attempt=%d after: %s",
                    self.session_id[:12], self._stt_reconnects, e,
                )
                self._stt_reconnecting = True
                try:
                    try:
                        await self.stt.close()
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.wait_for(self.stt.connect(), self.cfg.provider_timeout_seconds)
                except Exception as err:  # noqa: BLE001
                    raise ProviderError(f"STT reconnect failed: {err}") from e
                finally:
                    self._stt_reconnecting = False
                self.assembler.reset()
                self._last_stt_send = self.clock()

    async def _stt_events(self) -> str:
        async for ev in self.stt.events():
            now = self.clock()
            if ev.kind == "speech_started":
                self.last_activity = now
                continue
            if ev.kind == "utterance_end":
                utt = self.assembler.on_utterance_end()
                if utt:
                    await self._on_utterance(utt)
                continue
            text = ev.text.strip()
            if text and ev.confidence < self.cfg.stt_min_confidence:
                # Background voices / whispers: Deepgram is unsure. Drop the words but keep
                # the endpoint, so earlier confident words of this turn still commit.
                if self.cfg.log_transcripts:
                    logger.info("voice_low_confidence_dropped | conf=%.2f text=%r", ev.confidence, text)
                text = ""
            if text:
                self.last_activity = now
            out = self.assembler.on_transcript(text, is_final=ev.is_final, speech_final=ev.speech_final)
            if out.caption and not out.utterance:
                await self._send({"type": "transcript", "final": False, "text": out.caption})
            if (
                len(text) >= self.cfg.barge_in_min_chars
                and self.gen is not None
                and self.state in (State.GENERATING, State.SPEAKING)
            ):
                await self._barge_in()
            if out.utterance:
                await self._on_utterance(out.utterance)
        return "stt_closed"

    async def _tts_loop(self) -> str:
        """Synthesized audio; a dropped TTS connection is reconnected, not fatal.

        The reply being spoken when it drops loses its remaining audio (it is marked
        finished so the call moves on); the next reply uses the new connection.
        """
        while True:
            try:
                return await self._tts_events()
            except ProviderError as e:
                if self.state == State.CLOSING or self._tts_reconnects >= _STT_RECONNECTS:
                    raise
                self._tts_reconnects += 1
                logger.warning(
                    "voice_tts_reconnect | sid=%s attempt=%d after: %s",
                    self.session_id[:12], self._tts_reconnects, e,
                )
                try:
                    try:
                        await self.tts.close()
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.wait_for(self.tts.connect(), self.cfg.provider_timeout_seconds)
                except Exception as err:  # noqa: BLE001
                    raise ProviderError(f"TTS reconnect failed: {err}") from e
                self._drop_audio = False
                gen = self.gen
                if gen is not None and gen.sent:
                    gen.synthesis_done = True   # its remaining audio is gone; let playback finish

    async def _tts_events(self) -> str:
        async for ev in self.tts.events():
            gen = self.gen
            if ev.kind == "cleared":
                self._drop_audio = False
                continue
            if ev.kind == "flushed":
                if gen is not None:
                    gen.flushes_done += 1
                    if gen.final_flush and gen.flushes_done >= gen.flushes_sent:
                        gen.synthesis_done = True
                continue
            if self._drop_audio or gen is None or not ev.audio:
                continue
            now = self.clock()
            if gen.first_audio_at is None:
                gen.first_audio_at = now
                if self.state == State.GENERATING:
                    self.state = State.SPEAKING
                if gen.user_text is not None:
                    self.latencies.append(now - gen.started_at)
                await self._send({"type": "audio_start", "generation_id": gen.id,
                                  "sample_rate": self.tts.sample_rate})
            gen.audio_ms += len(ev.audio) / 2 / self.tts.sample_rate * 1000
            # A "playback done" ack only counts if no audio was sent after it (the
            # browser may drain its queue in a gap between chunks).
            self._ack_done_gen = None
            await asyncio.shield(self.transport.send_audio(ev.audio))
        return "tts_closed"

    async def _watchdog(self) -> str:
        while True:
            await asyncio.sleep(self.tick)
            now = self.clock()
            if self._fatal is not None:
                raise self._fatal
            if self._drop_audio and now - self._drop_since > _CLEAR_CONFIRM_TIMEOUT:
                self._drop_audio = False
            await self._check_playback(now)
            if self._hangup_requested:
                return "caller_goodbye"
            if now - self._last_stt_send >= _KEEPALIVE_SECONDS:
                self._last_stt_send = now
                try:
                    await self.stt.keepalive()
                except ProviderError:
                    pass  # handled by the STT loop's reconnect
            if now - self.started_at >= self.cfg.max_call_seconds:
                return await self._goodbye(self.cfg.goodbye_text, "max_duration")
            if self._tts_cap_hit and self.gen is None:
                return await self._goodbye(self.cfg.goodbye_text, "usage_cap")
            if (
                self.state == State.LISTENING
                and not self.assembler.has_pending
                and now - self.last_activity >= self.cfg.silence_timeout_seconds
            ):
                return await self._goodbye(self.cfg.silence_goodbye_text, "silence")

    # ------------------------------------------------------------------ turns

    def _new_gen(self, user_text: str | None) -> _Generation:
        self._next_gen_id += 1
        gen = _Generation(id=self._next_gen_id, user_text=user_text, started_at=self.clock())
        self.gen = gen
        self._ack_done_gen = None
        return gen

    async def _on_utterance(self, text: str) -> None:
        if self.state == State.CLOSING:
            return
        await self._send({"type": "transcript", "final": True, "text": text})
        held, self._held = self._held, None
        if held is not None:
            held[1].cancel()
            text = f"{held[0]} {text}"
        elif _FILLER_ONLY.match(text):
            # "Okay." / "Fine." / "Actually," on its own: callers pause after these and then say
            # the real sentence. Wait briefly for it instead of answering "okay" by itself.
            timer = asyncio.create_task(self._release_held(text))
            self._held = (text, timer)
            return
        if self.gen is not None:
            await self._barge_in()
        unanswered, self._unanswered = self._unanswered, None
        if unanswered and self.clock() - unanswered[2] <= _JOIN_WINDOW_SECONDS:
            # The caller paused mid-sentence and kept talking before we said anything (the
            # first half was cut off by the barge-in): answer the whole sentence - unless the
            # cut-off turn already changed the demo request (then the first half stands).
            try:
                demo_now = await asyncio.to_thread(demo_booking.current_state, self.session_id)
            except Exception:  # noqa: BLE001
                demo_now = ("unknown",)
            if demo_now == unanswered[3]:
                text = f"{unanswered[0]} {text}"
        await self._start_turn(text)

    async def _release_held(self, text: str) -> None:
        """No continuation came: answer the filler on its own after all."""
        await asyncio.sleep(_FILLER_HOLD_SECONDS)
        if self._held is not None and self._held[0] == text:
            self._held = None
            await self._on_utterance_now(text)

    async def _start_turn(self, text: str) -> None:
        try:
            demo_snapshot = await asyncio.to_thread(demo_booking.current_state, self.session_id)
        except Exception:  # noqa: BLE001
            demo_snapshot = ("unknown",)
        self.turns += 1
        gen = self._new_gen(text)
        gen.demo_snapshot = demo_snapshot
        gen.marker = voice_turn.history_marker(self.session_id)
        self.state = State.GENERATING
        if self.cfg.log_transcripts:
            logger.info("voice_caller | sid=%s gen=%d text=%r", self.session_id[:12], gen.id, text)
        gen.task = asyncio.create_task(self._run_turn(gen), name=f"voice-turn-{gen.id}")

    async def _on_utterance_now(self, text: str) -> None:
        if self.state == State.CLOSING:
            return
        if self.gen is not None:
            await self._barge_in()
        self._unanswered = None
        await self._start_turn(text)

    async def _run_turn(self, gen: _Generation) -> None:
        chunker = SpeechChunker(self.cfg.max_chunk_chars, self.cfg.first_chunk_min_chars)
        try:
            async for ev in self.turn_fn(self.session_id, gen.user_text or ""):
                if gen is not self.gen:
                    return
                if ev.kind == "route":
                    gen.route = ev.route
                    continue
                if ev.kind == "hangup":
                    gen.hangup_after = True
                    continue
                for chunk in chunker.feed(ev.text):
                    await self._say(gen, chunk)
            for chunk in chunker.flush():
                await self._say(gen, chunk)
        except asyncio.CancelledError:
            raise
        except ProviderError as e:
            self._fatal = e
            return
        except Exception:  # noqa: BLE001
            logger.exception("voice_turn_failed | sid=%s gen=%d", self.session_id[:12], gen.id)
            try:
                await self._say(gen, self.cfg.error_text)
            except ProviderError as e:
                self._fatal = e
                return
        try:
            await self._end_synthesis(gen)
        except ProviderError as e:
            self._fatal = e

    async def _say(self, gen: _Generation, text: str, *, force: bool = False) -> None:
        if gen is not self.gen or not text.strip():
            return
        if not force and self.tts_chars + len(text) > self.cfg.max_tts_chars_per_call:
            self._tts_cap_hit = True
            return
        self.tts_chars += len(text)
        gen.sent.append(text)
        # Shielded: a barge-in cancel must not cut a provider/browser frame in half.
        try:
            await asyncio.shield(self.tts.speak(text))
        except ProviderError:
            # The TTS connection is down; _tts_loop reconnects (or ends the call if it can't).
            logger.warning("voice_tts_speak_skipped | sid=%s gen=%d", self.session_id[:12], gen.id)
        gen.unflushed += 1
        await self._send({"type": "assistant_text", "generation_id": gen.id, "text": text})
        # Deepgram buffers Speak text until Flush: flush the first sentence at once so
        # speech starts early, then at most every _FLUSH_INTERVAL_SECONDS while streaming.
        if gen.flushes_sent == 0 or self.clock() - gen.last_flush_at >= _FLUSH_INTERVAL_SECONDS:
            await self._flush(gen, final=False)

    async def _flush(self, gen: _Generation, *, final: bool) -> None:
        """Send Flush within Deepgram's limit (20 per 60 s); the final flush ends synthesis."""
        if final:
            gen.final_flush = True
        if gen.unflushed == 0:
            if final and gen.flushes_done >= gen.flushes_sent:
                gen.synthesis_done = True
            return
        now = self.clock()
        while self._flush_times and now - self._flush_times[0] >= 60:
            self._flush_times.popleft()
        if not final and len(self._flush_times) >= _MAX_STREAMING_FLUSHES_PER_MINUTE:
            return  # keep the remaining budget for end-of-answer flushes
        self._flush_times.append(now)
        gen.flushes_sent += 1
        gen.unflushed = 0
        gen.last_flush_at = now
        try:
            await asyncio.shield(self.tts.flush())
        except ProviderError:
            if final:
                gen.synthesis_done = True   # nothing more will arrive; let the turn finish

    async def _end_synthesis(self, gen: _Generation) -> None:
        if gen is not self.gen:
            return
        if gen.sent:
            await self._flush(gen, final=True)
        else:
            self._finish_gen(gen, interrupted=False, heard="")

    async def _speak_system(self, text: str) -> None:
        if self.gen is not None:
            await self._barge_in()
        gen = self._new_gen(None)
        self.state = State.GENERATING
        await self._say(gen, text, force=True)
        await self._end_synthesis(gen)

    async def _check_playback(self, now: float) -> None:
        gen = self.gen
        if gen is None or not gen.synthesis_done or self.state not in (State.GENERATING, State.SPEAKING):
            return
        end_at = (gen.first_audio_at or now) + gen.audio_ms / 1000 + _PLAYBACK_GRACE_SECONDS
        if self._ack_done_gen == gen.id or now >= end_at:
            self._finish_gen(gen, interrupted=False, heard=" ".join(gen.sent))

    def _heard(self, gen: _Generation) -> str:
        if not gen.sent or gen.first_audio_at is None:
            return ""
        full = " ".join(gen.sent)
        played_ms = min(gen.audio_ms, (self.clock() - gen.first_audio_at) * 1000)
        if gen.synthesis_done and played_ms >= gen.audio_ms - 1:
            return full
        n = int(played_ms / 1000 * self.chars_per_second)
        if n >= len(full):
            return full
        cut = full.rfind(" ", 0, n)
        return full[: cut if cut > 0 else n].strip()

    def _finish_gen(self, gen: _Generation, *, interrupted: bool, heard: str) -> None:
        if gen.finished:
            return
        gen.finished = True
        if gen.route == "rag" and gen.user_text:
            try:
                voice_turn.record_history(
                    self.session_id, gen.marker, gen.user_text,
                    spoken_text=" ".join(gen.sent), heard_text=heard, interrupted=interrupted,
                )
            except Exception:  # noqa: BLE001
                logger.warning("voice_history_update_failed", exc_info=True)
        if self.cfg.log_transcripts and gen.sent:
            logger.info(
                "voice_assistant | sid=%s gen=%d interrupted=%s text=%r",
                self.session_id[:12], gen.id, interrupted, heard if interrupted else " ".join(gen.sent),
            )
        if gen is self.gen:
            self.gen = None
        if gen.hangup_after and not interrupted:
            # The goodbye was heard in full: end the call (the watchdog closes it).
            self._hangup_requested = True
            self.state = State.CLOSING
            return
        if self.state != State.CLOSING:
            self.state = State.LISTENING
            self.last_activity = self.clock()

    async def _barge_in(self) -> None:
        gen = self.gen
        if gen is None:
            return
        heard = self._heard(gen)
        self.gen = None
        # Interrupted before saying anything: keep the question so a continuation joins it.
        # Time = when that turn STARTED: only a continuation spoken right after it may join it.
        self._unanswered = (
            (gen.user_text, gen.route, gen.started_at, gen.demo_snapshot)
            if gen.user_text and not gen.sent else None
        )
        if gen.task is not None and not gen.task.done():
            gen.task.cancel()
            await asyncio.wait({gen.task}, timeout=2)
        if gen.sent:
            self._drop_audio = True
            self._drop_since = self.clock()
            try:
                await asyncio.shield(self.tts.clear())
            except ProviderError as e:
                self._fatal = e
        self._finish_gen(gen, interrupted=True, heard=heard)
        await self._send({"type": "clear", "generation_id": gen.id})

    async def _cancel_generation(self) -> None:
        gen = self.gen
        if gen is not None and gen.task is not None and not gen.task.done():
            gen.task.cancel()
            await asyncio.wait({gen.task}, timeout=2)

    async def _goodbye(self, text: str, reason: str) -> str:
        if self.gen is not None:
            await self._barge_in()
        self.state = State.CLOSING
        gen = self._new_gen(None)
        await self._say(gen, text, force=True)
        if gen.sent:
            await self._flush(gen, final=True)
        deadline = self.clock() + _GOODBYE_MAX_SECONDS
        while self.clock() < deadline:
            if self._fatal is not None:
                break
            if gen.synthesis_done:
                end_at = (gen.first_audio_at or self.clock()) + gen.audio_ms / 1000 + _PLAYBACK_GRACE_SECONDS
                if self._ack_done_gen == gen.id or self.clock() >= end_at:
                    break
            await asyncio.sleep(self.tick)
        self.gen = None
        return reason
