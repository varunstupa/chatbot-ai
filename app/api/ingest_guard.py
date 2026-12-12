"""Who may call /ingest-website and /crawl (they change what the website chat answers).

Allowed:
- calls from inside the container (127.0.0.1 / ::1), e.g. the seed crawler;
- calls with header ``X-Ingest-Key`` equal to env ``INGEST_API_KEY`` (when it is set).

Everything else gets 403, so an open port cannot be used to inject content.
"""

from __future__ import annotations

import hmac
import os

from fastapi import HTTPException, Request

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def require_ingest_access(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host in _LOOPBACK:
        return
    expected = os.environ.get("INGEST_API_KEY", "").strip()
    given = request.headers.get("X-Ingest-Key", "").strip()
    if expected and given and hmac.compare_digest(given, expected):
        return
    raise HTTPException(status_code=403, detail="Forbidden")
