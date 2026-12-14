"""Ingest endpoints refuse outside callers; website docs files are indexed on start."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import crawl
from app.services import website_docs


def _client(host: str) -> TestClient:
    app = FastAPI()
    app.include_router(crawl.router)
    return TestClient(app, client=(host, 5000))


@pytest.fixture
def fake_ingest(monkeypatch):
    calls = []
    monkeypatch.setattr(crawl.ingestion, "ingest_website_page", lambda u, c: calls.append(u) or 2)
    return calls


def test_remote_without_key_is_forbidden(monkeypatch, fake_ingest):
    monkeypatch.delenv("INGEST_API_KEY", raising=False)
    r = _client("34.1.2.3").post("/ingest-website", json={"url": "https://x", "content": "y"})
    assert r.status_code == 403
    assert _client("34.1.2.3").post("/crawl", json={"domain": "x.com"}).status_code == 403
    assert fake_ingest == []


def test_remote_with_wrong_key_is_forbidden(monkeypatch, fake_ingest):
    monkeypatch.setenv("INGEST_API_KEY", "secret")
    r = _client("34.1.2.3").post(
        "/ingest-website", json={"url": "https://x", "content": "y"}, headers={"X-Ingest-Key": "nope"}
    )
    assert r.status_code == 403


def test_remote_with_key_is_allowed(monkeypatch, fake_ingest):
    monkeypatch.setenv("INGEST_API_KEY", "secret")
    r = _client("34.1.2.3").post(
        "/ingest-website", json={"url": "https://x", "content": "y"}, headers={"X-Ingest-Key": "secret"}
    )
    assert r.status_code == 200
    assert fake_ingest == ["https://x"]


def test_loopback_is_allowed(monkeypatch, fake_ingest):
    monkeypatch.delenv("INGEST_API_KEY", raising=False)
    r = _client("127.0.0.1").post("/ingest-website", json={"url": "https://x", "content": "y"})
    assert r.status_code == 200


def test_ingest_all_indexes_each_file(monkeypatch, tmp_path):
    (tmp_path / "stupa-team.md").write_text("team", encoding="utf-8")
    (tmp_path / "other.md").write_text("other", encoding="utf-8")
    (tmp_path / "skip.txt").write_text("no", encoding="utf-8")
    seen = {}
    from app.services import ingestion

    monkeypatch.setattr(ingestion, "ingest_website_page", lambda u, c: seen.setdefault(u, c) and 3)
    assert website_docs.ingest_all(tmp_path) == {"other.md": 3, "stupa-team.md": 3}
    assert seen == {
        "https://stupasports.ai/#other": "other",
        "https://stupasports.ai/about#team-directory": "team",
    }


def test_ingest_all_survives_errors(monkeypatch, tmp_path):
    (tmp_path / "a.md").write_text("a", encoding="utf-8")
    from app.services import ingestion

    def boom(u, c):
        raise RuntimeError("chroma down")

    monkeypatch.setattr(ingestion, "ingest_website_page", boom)
    assert website_docs.ingest_all(tmp_path) == {}


def test_bundled_docs_exist():
    names = {p.name for p in website_docs.DOCS_DIR.glob("*.md")}
    assert {"stupa-team.md", "stupa-facts.md"} <= names


def test_tidy_drops_add_on_sentences_after_the_first():
    from app.services.rag_pipeline import _tidy_website_answer

    a = (
        "The people under Kamal are Ayush and Ritesh. "
        "Additionally, the team has four advisors: Jonas and Ashwin."
    )
    assert _tidy_website_answer(a, "Who works under Kamal?") == "The people under Kamal are Ayush and Ritesh."
    b = "Melvin works under Amit Kumar. He also writes reports. Moreover, he fixes hardware."
    assert _tidy_website_answer(b, "") == "Melvin works under Amit Kumar."
    # The first sentence is always kept, and plain follow-up sentences stay.
    c = "Also, Stupa was founded in 2020. It is based in Gurugram."
    assert _tidy_website_answer(c, "") == c


def _stupa_stream_events(monkeypatch, events):
    import asyncio
    import json

    from starlette.requests import Request

    from app.api import routes
    from app.models.schemas import QueryRequest

    monkeypatch.setattr(routes.ticket_workflow, "try_process", lambda *a, **k: None)
    monkeypatch.setattr(routes.demo_booking, "try_process", lambda *a, **k: None)

    class FakePipeline:
        async def stream(self, *a, **k):
            for ev in events:
                yield dict(ev)

    req = Request({"type": "http", "headers": [(b"x-session-id", b"s1")], "query_string": b""})
    resp = routes.build_stupa_stream_response(QueryRequest(question="what are the products?"), req, FakePipeline())

    async def collect():
        out = []
        async for chunk in resp.body_iterator:
            text = chunk if isinstance(chunk, str) else chunk.decode()
            for line in text.splitlines():
                if line.startswith("data: "):
                    out.append(json.loads(line[6:]))
        return out

    return asyncio.run(collect())


def test_stupa_chat_stream_sends_the_final_answer_once(monkeypatch):
    out = _stupa_stream_events(monkeypatch, [
        {"type": "session", "session_id": "s1"},
        {"type": "sources", "chunks": []},
        {"type": "token", "text": "Stupa offers Event AI. "},
        {"type": "token", "text": "Additionally, something wrong."},
        {"type": "done", "answer": "Stupa offers Event AI."},
    ])
    assert [e["type"] for e in out] == ["session", "sources", "token", "done"]
    assert out[2]["text"] == "Stupa offers Event AI."
    assert "answer" not in out[3]


def test_stupa_chat_stream_joins_tokens_when_unchanged(monkeypatch):
    out = _stupa_stream_events(monkeypatch, [
        {"type": "token", "text": "Kamal "},
        {"type": "token", "text": "Kishore Tiwari."},
        {"type": "done"},
    ])
    assert out == [{"type": "token", "text": "Kamal Kishore Tiwari."}, {"type": "done"}]
