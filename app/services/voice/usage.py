"""Usage caps that keep the pilot inside the free Deepgram credit.

Before a call opens provider sockets, ``can_admit`` checks that one more full-length
call (``max_call_seconds`` of audio, ``max_tts_chars_per_call`` characters) still fits
under the daily and total pilot caps. After the call, ``record`` adds what was actually
used. This is a conservative local estimate, not Deepgram's billing meter. An
unreadable store refuses new calls (unknown usage must not admit paid work).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from app.config.settings import VoiceConfig
from app.services.voice.store import PILOT_KEY, VoiceStore
from app.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class Admission:
    ok: bool
    reason: str = ""


def day_key(now: datetime | None = None) -> str:
    d = (now or datetime.now(timezone.utc)).date().isoformat()
    return f"day:{d}"


def caps_configured(cfg: VoiceConfig) -> bool:
    return (
        cfg.daily_stt_seconds_cap > 0
        and cfg.daily_tts_chars_cap > 0
        and cfg.pilot_stt_seconds_cap > 0
        and cfg.pilot_tts_chars_cap > 0
    )


def can_admit(store: VoiceStore, cfg: VoiceConfig, *, now: datetime | None = None) -> Admission:
    if not caps_configured(cfg):
        return Admission(False, "caps_not_configured")
    try:
        day = store.usage(day_key(now))
        pilot = store.usage(PILOT_KEY)
    except Exception:
        logger.exception("voice_usage_unreadable")
        return Admission(False, "usage_unknown")
    stt_next = float(cfg.max_call_seconds)
    tts_next = int(cfg.max_tts_chars_per_call)
    if day.stt_seconds + stt_next > cfg.daily_stt_seconds_cap or day.tts_chars + tts_next > cfg.daily_tts_chars_cap:
        return Admission(False, "daily_cap")
    if pilot.stt_seconds + stt_next > cfg.pilot_stt_seconds_cap or pilot.tts_chars + tts_next > cfg.pilot_tts_chars_cap:
        return Admission(False, "pilot_cap")
    return Admission(True)


def record(store: VoiceStore, stt_seconds: float, tts_chars: int, *, now: datetime | None = None) -> None:
    try:
        store.add_usage([day_key(now), PILOT_KEY], stt_seconds, tts_chars)
    except Exception:
        # The call already happened; log loudly so the operator can reconcile by hand.
        logger.exception(
            "voice_usage_record_failed | stt_seconds=%.1f tts_chars=%d", stt_seconds, tts_chars,
        )
