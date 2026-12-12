"""Load limits for the public website chat (stupa_chat.questions_per_hour, max_concurrent).

In-memory and per process. The website's Next.js route calls this service from its own
server, so the visitor IP is not available here: the per-hour limit counts per chat session.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from threading import Lock
from typing import Iterator

from app.config.settings import get_settings

_WINDOW_SECONDS = 3600
_MAX_SESSIONS = 50_000

_lock = Lock()
_asked: OrderedDict[str, deque[float]] = OrderedDict()
_in_flight = 0


def over_hourly_limit(session_id: str) -> bool:
    """Record one question for the session; True when it is over the hourly limit."""
    limit = get_settings().stupa_chat.questions_per_hour
    if limit <= 0:
        return False
    now = time.monotonic()
    with _lock:
        times = _asked.get(session_id)
        if times is None:
            times = _asked[session_id] = deque()
            while len(_asked) > _MAX_SESSIONS:
                _asked.popitem(last=False)
        _asked.move_to_end(session_id)
        while times and now - times[0] > _WINDOW_SECONDS:
            times.popleft()
        if len(times) >= limit:
            return True
        times.append(now)
        return False


@contextmanager
def answer_slot() -> Iterator[bool]:
    """Yields True when a slot is free (held until the block ends), False when busy."""
    global _in_flight
    cap = get_settings().stupa_chat.max_concurrent
    with _lock:
        ok = cap <= 0 or _in_flight < cap
        if ok:
            _in_flight += 1
    try:
        yield ok
    finally:
        if ok:
            with _lock:
                _in_flight -= 1


def reset_for_tests() -> None:
    global _in_flight
    with _lock:
        _asked.clear()
        _in_flight = 0
