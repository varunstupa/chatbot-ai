"""Chroma stores: uploads vs crawled website (separate persist dirs)."""

from __future__ import annotations

from pathlib import Path
from threading import Lock
from typing import Literal

from langchain_chroma import Chroma
from langchain_core.documents import Document

from app.config.settings import get_settings
from app.services.embedding import get_embeddings

CorpusMode = Literal["merged", "website", "uploads"]

_lock = Lock()
_store: Chroma | None = None
_website_store: Chroma | None = None


def _persist_path() -> Path:
    s = get_settings()
    path = Path(s.vector_store.persist_directory).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _website_persist_path() -> Path:
    s = get_settings()
    path = Path(s.website_vector_store.persist_directory).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _build_store() -> Chroma:
    return Chroma(
        persist_directory=str(_persist_path()),
        collection_name=get_settings().vector_store.collection_name,
        embedding_function=get_embeddings(),
    )


def _build_website_store() -> Chroma:
    s = get_settings()
    return Chroma(
        persist_directory=str(_website_persist_path()),
        collection_name=s.website_vector_store.collection_name,
        embedding_function=get_embeddings(),
    )


def get_vector_store() -> Chroma:
    """Uploads and other non-crawl ingestion (``vector_store`` in config)."""
    global _store
    with _lock:
        if _store is None:
            _store = _build_store()
        return _store


def get_website_vector_store() -> Chroma:
    """Crawled site pages only (``website_vector_store`` in config)."""
    global _website_store
    with _lock:
        if _website_store is None:
            _website_store = _build_website_store()
        return _website_store


def add_documents(documents: list[Document]) -> None:
    if not documents:
        raise ValueError("No documents to index")
    store = get_vector_store()
    store.add_documents(documents)


def add_website_documents(documents: list[Document]) -> None:
    if not documents:
        raise ValueError("No documents to index")
    store = get_website_vector_store()
    store.add_documents(documents)
    _invalidate_website_keywords()


def delete_website_source(source: str) -> int:
    """Remove every website chunk whose ``source`` is this page URL (before re-indexing it)."""
    store = get_website_vector_store()
    ids = store.get(where={"source": source}).get("ids") or []
    if ids:
        store.delete(ids=ids)
        _invalidate_website_keywords()
    return len(ids)


# Keyword (BM25) index over the website chunks, built from Chroma on first use and
# rebuilt after a page is (re)indexed.
_website_keywords = None
_website_keywords_lock = Lock()


def _invalidate_website_keywords() -> None:
    global _website_keywords
    with _website_keywords_lock:
        _website_keywords = None


def _website_keyword_index():
    from app.knowledge.keyword_index import KeywordIndex

    global _website_keywords
    with _website_keywords_lock:
        if _website_keywords is None:
            got = get_website_vector_store().get(include=["documents", "metadatas"])
            rows = [
                (cid, (meta or {}).get("source", ""), doc or "")
                for cid, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
            ]
            _website_keywords = (KeywordIndex(rows), rows)
        return _website_keywords


def _website_search(q: str) -> list[Document]:
    """Semantic results, then the best keyword matches they missed; repeated passages dropped."""
    cfg = get_settings().website_vector_store
    store = get_website_vector_store()
    if cfg.max_distance > 0:
        docs = [
            d
            for d, dist in store.similarity_search_with_score(q, k=cfg.top_k)
            if dist <= cfg.max_distance
        ]
    else:
        docs = store.similarity_search(q, k=cfg.top_k)
    out: list[Document] = []
    seen: set[str] = set()

    def keep(doc: Document) -> bool:
        key = " ".join(doc.page_content.split())
        if key in seen:
            return False
        seen.add(key)
        out.append(doc)
        return True

    for d in docs:
        keep(d)
    if cfg.keyword_search and cfg.keyword_pool > 0:
        index, rows = _website_keyword_index()
        sources = {r[1] for r in rows}
        added = 0
        for hit in index.search(q, sources, cfg.keyword_pool + cfg.top_k):
            if added >= cfg.keyword_pool:
                break
            got = store.get(ids=[hit.chunk_id], include=["documents", "metadatas"])
            doc = Document(
                page_content=(got.get("documents") or [""])[0] or "",
                metadata=dict((got.get("metadatas") or [{}])[0] or {}),
            )
            if keep(doc):
                added += 1
    return out


def similarity_search(
    query: str,
    *,
    corpus: CorpusMode = "merged",
) -> list[Document]:
    """Retrieve chunks: ``merged`` (uploads + site), ``website`` only, or ``uploads`` only."""
    s = get_settings()
    q = (query or "").strip()
    if not q:
        return []
    if corpus == "website":
        return _website_search(q)
    if corpus == "uploads":
        return get_vector_store().similarity_search(
            q,
            k=s.vector_store.top_k,
        )
    if corpus != "merged":
        raise ValueError(f"unknown corpus: {corpus!r}")
    upload_store = get_vector_store()
    docs_up = upload_store.similarity_search(
        q,
        k=s.vector_store.top_k,
    )
    docs_web = _website_search(q)
    return docs_up + docs_web


def reset_vector_store_for_tests() -> None:
    global _store, _website_store
    with _lock:
        _store = None
        _website_store = None
    _invalidate_website_keywords()
