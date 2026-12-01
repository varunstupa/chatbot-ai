"""Durable voice state: usage ledger and confirmed demo requests.

MongoDB (the chat store's server and database, collections ``voice_usage`` and
``voice_demo_requests``) in production; an in-memory store for tests. The interface is
synchronous: callers on the event loop wrap it in ``asyncio.to_thread``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Protocol

PILOT_KEY = "pilot"

# Demo request states (see demo_submission.py).
CONFIRMED = "CONFIRMED"
SUBMITTING = "SUBMITTING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"
SKIPPED = "SKIPPED"


@dataclass
class Usage:
    stt_seconds: float = 0.0
    tts_chars: int = 0
    calls: int = 0


@dataclass
class DemoClaim:
    """Result of trying to claim a demo request for submission."""

    claimed: bool          # True: caller may submit now
    state: str             # current state when not claimed


class VoiceStore(Protocol):
    def usage(self, key: str) -> Usage: ...
    def add_usage(self, keys: list[str], stt_seconds: float, tts_chars: int) -> None: ...
    def claim_demo(self, request_id: str, session_id: str, fields: dict[str, Any]) -> DemoClaim: ...
    def finish_demo(self, request_id: str, state: str, detail: str = "") -> None: ...
    def demo_state(self, request_id: str) -> str | None: ...


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryVoiceStore:
    def __init__(self) -> None:
        self._usage: dict[str, Usage] = {}
        self._demo: dict[str, dict[str, Any]] = {}
        self._lock = Lock()

    def usage(self, key: str) -> Usage:
        with self._lock:
            u = self._usage.get(key, Usage())
            return Usage(u.stt_seconds, u.tts_chars, u.calls)

    def add_usage(self, keys: list[str], stt_seconds: float, tts_chars: int) -> None:
        with self._lock:
            for k in keys:
                u = self._usage.setdefault(k, Usage())
                u.stt_seconds += stt_seconds
                u.tts_chars += tts_chars
                u.calls += 1

    def claim_demo(self, request_id: str, session_id: str, fields: dict[str, Any]) -> DemoClaim:
        with self._lock:
            row = self._demo.get(request_id)
            if row is None:
                self._demo[request_id] = {"state": SUBMITTING, "session_id": session_id, "fields": dict(fields)}
                return DemoClaim(True, SUBMITTING)
            if row["state"] == FAILED:
                row["state"] = SUBMITTING
                return DemoClaim(True, SUBMITTING)
            return DemoClaim(False, row["state"])

    def finish_demo(self, request_id: str, state: str, detail: str = "") -> None:
        with self._lock:
            row = self._demo.setdefault(request_id, {})
            row["state"] = state
            row["detail"] = detail

    def demo_state(self, request_id: str) -> str | None:
        with self._lock:
            row = self._demo.get(request_id)
            return row["state"] if row else None


class MongoVoiceStore:
    """Synchronous pymongo client (small, rare writes; called through ``to_thread``)."""

    def __init__(self, uri: str, database: str, *, timeout_ms: int = 3000, demo_retention_days: int = 90) -> None:
        from pymongo import ASCENDING, MongoClient

        self._client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms, tz_aware=True)
        db = self._client[database]
        self._usage = db["voice_usage"]
        self._demo = db["voice_demo_requests"]
        self._demo.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=demo_retention_days * 86400,
            name="created_at_ttl",
        )

    def close(self) -> None:
        self._client.close()

    def usage(self, key: str) -> Usage:
        doc = self._usage.find_one({"_id": key}) or {}
        return Usage(float(doc.get("stt_seconds", 0)), int(doc.get("tts_chars", 0)), int(doc.get("calls", 0)))

    def add_usage(self, keys: list[str], stt_seconds: float, tts_chars: int) -> None:
        for k in keys:
            self._usage.update_one(
                {"_id": k},
                {
                    "$inc": {"stt_seconds": float(stt_seconds), "tts_chars": int(tts_chars), "calls": 1},
                    "$set": {"updated_at": _now()},
                },
                upsert=True,
            )

    def claim_demo(self, request_id: str, session_id: str, fields: dict[str, Any]) -> DemoClaim:
        from pymongo.errors import DuplicateKeyError

        try:
            self._demo.insert_one({
                "_id": request_id,
                "session_id": session_id,
                "fields": fields,
                "state": SUBMITTING,
                "created_at": _now(),
                "updated_at": _now(),
            })
            return DemoClaim(True, SUBMITTING)
        except DuplicateKeyError:
            pass
        # A definite earlier failure may be retried; everything else is left alone.
        retried = self._demo.find_one_and_update(
            {"_id": request_id, "state": FAILED},
            {"$set": {"state": SUBMITTING, "updated_at": _now()}},
        )
        if retried is not None:
            return DemoClaim(True, SUBMITTING)
        return DemoClaim(False, self.demo_state(request_id) or UNKNOWN)

    def finish_demo(self, request_id: str, state: str, detail: str = "") -> None:
        self._demo.update_one(
            {"_id": request_id},
            {"$set": {"state": state, "detail": detail[:500], "updated_at": _now()}},
        )

    def demo_state(self, request_id: str) -> str | None:
        doc = self._demo.find_one({"_id": request_id}, {"state": 1})
        return str(doc["state"]) if doc else None


_store: VoiceStore | None = None
_store_lock = Lock()


def get_store() -> VoiceStore:
    """The configured store, created on first use (Mongo connects lazily)."""
    global _store
    with _store_lock:
        if _store is None:
            from app.config.settings import get_settings

            s = get_settings()
            if s.voice.store == "memory":
                _store = MemoryVoiceStore()
            else:
                uri = (
                    s.chat_store_mongodb_uri.get_secret_value()
                    if s.chat_store_mongodb_uri
                    else s.chat_store.mongodb_uri
                )
                _store = MongoVoiceStore(uri, s.chat_store.database)
        return _store


def set_store(store: VoiceStore | None) -> None:
    """Replace the store (tests) or drop it so the next call recreates it."""
    global _store
    with _store_lock:
        old, _store = _store, store
    close = getattr(old, "close", None)
    if close and old is not store:
        close()
