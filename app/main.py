"""FastAPI application entrypoint."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.app_chat import router as app_chat_router
from app.api.crawl import router as crawl_router
from app.api.knowledge_manage import router as knowledge_manage_router
from app.api.routes import router
from app.api.voice_routes import router as voice_router
from app.config.settings import get_settings
from app.utils.logger import configure_logging, get_logger

logger = get_logger(__name__)


def _start_voice_warm_up(s, app_warm_thread) -> None:
    """Voice takes calls only once startup work is done.

    The admin-chat warm-up embeds ~1,400 questions on CPU; a call during it starved the
    event loop and the Deepgram connection dropped. So: wait for that warm-up, load the
    website search (model + vector store) once, then open voice for calls.
    """
    import threading

    from app.api.voice_routes import readiness as voice_readiness
    from app.api.voice_routes import warm_gate

    problems = voice_readiness(s)
    if problems:
        logger.warning("startup | voice enabled but not ready: %s", "; ".join(problems))
        return
    warm_gate.begin()
    logger.info("startup | voice assistant warming up (max %d concurrent calls)", s.voice.max_concurrent_calls)

    def warm_voice() -> None:
        from app.services.vector_store import similarity_search

        try:
            if app_warm_thread is not None:
                app_warm_thread.join()
            similarity_search("Stupa", corpus="website")
        except Exception:
            logger.warning("startup | voice website corpus warm-up failed", exc_info=True)
        finally:
            warm_gate.done()
            logger.info("startup | voice assistant ready")

    threading.Thread(target=warm_voice, daemon=True).start()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    s = get_settings()
    logger.info(
        "startup | %s v%s | listen %s:%s",
        s.app.name,
        s.app.version,
        s.server.host,
        s.server.port,
    )
    from app.services.jira_service import JiraService

    ok, err = JiraService().validate_configuration()
    if ok:
        logger.info("startup | jira ticket creation configured")
    else:
        logger.warning(
            "startup | jira not configured (%s) — copy .env.example to .env "
            "and set JIRA_* variables",
            err,
        )
    website_only = s.server.profile == "website"
    if website_only:
        logger.info("startup | profile website: public website APIs only (no admin app chat)")
    from app.services import chat_store

    await chat_store.start()
    from app.services.chat_limits import limits as chat_limits

    await chat_limits.start()
    from app.services import tracing

    tracing.start()
    import asyncio

    from app.knowledge import documents as knowledge_documents
    from app.knowledge import manage as knowledge_manage

    try:
        # The website chat does not use the documents uploaded from the admin panel.
        if not website_only and await asyncio.to_thread(knowledge_documents.start) is not None:
            # Before the warm-ups, so uploaded documents are searchable and suggested from the start.
            await asyncio.to_thread(knowledge_manage.restore)
    except Exception:
        # Chat keeps answering from the last registry copy; uploads are refused until MongoDB is back.
        logger.exception("startup | knowledge documents unavailable (MongoDB)")
        knowledge_documents.stop()
    if s.app_chat.rerank and not website_only:
        from app.services import reranker

        # Load the cross-encoder now, so the first question does not wait for it.
        await asyncio.to_thread(reranker.warm_up)
    if s.app_chat.suggest_count > 0 and not website_only:
        import threading

        from app.knowledge import service as knowledge

        def warm_up() -> None:
            # Suggested questions for "Did you mean", then the question routes to their answers.
            knowledge.warm_up_suggestions()
            knowledge.warm_up_routes()

        app_warm_thread = threading.Thread(target=warm_up, daemon=True)
        app_warm_thread.start()
    else:
        app_warm_thread = None
    if website_only:
        import threading

        from app.services import website_docs

        # Team directory + key facts (docs/website/*.md): loaded on every start, so a
        # deploy is enough. In the background, so the API is up meanwhile.
        threading.Thread(target=website_docs.ingest_all, daemon=True).start()
    if s.voice.enabled:
        _start_voice_warm_up(s, app_warm_thread)
    yield
    tracing.stop()
    from app.services.voice import store as voice_store

    voice_store.set_store(None)
    knowledge_documents.stop()
    await chat_limits.stop()
    await chat_store.stop()
    logger.info("shutdown")


def create_app() -> FastAPI:
    s = get_settings()
    configure_logging(s)
    application = FastAPI(
        title=s.app.name,
        version=s.app.version,
        lifespan=lifespan,
    )

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        logger.warning(
            "request_validation_failed | %s %s | errors=%s",
            request.method,
            request.url.path,
            exc.errors(),
        )
        return JSONResponse(
            status_code=422,
            content={
                "detail": exc.errors(),
                "code": "validation_error",
                "hint": (
                    "POST JSON with non-empty ``question`` (or ``message``) "
                    "and optional ``session_id``."
                ),
            },
        )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors.allow_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Session-Id"],
    )
    application.include_router(router)
    application.include_router(crawl_router)
    # Same routes under /api for SPAs and proxies (e.g. /api/query/stream).
    application.include_router(router, prefix="/api")
    application.include_router(crawl_router, prefix="/api")
    if s.server.profile != "website":
        # Admin app chat and its document management; not mounted in the website-only container.
        application.include_router(app_chat_router)
        application.include_router(app_chat_router, prefix="/api")
        application.include_router(knowledge_manage_router)
        application.include_router(knowledge_manage_router, prefix="/api")
    # Browser voice assistant (404 unless voice.enabled).
    application.include_router(voice_router)
    application.include_router(voice_router, prefix="/api")
    return application


app = create_app()


def _uvicorn_reload_enabled() -> bool:
    """Auto-reload on file changes (dev only)."""
    flag = (os.environ.get("UVICORN_RELOAD") or "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    env = (os.environ.get("APP_ENV") or "").strip().lower()
    return env == "development"


def main() -> None:
    from app.knowledge.guide_loader import main as load_guides

    load_guides()
    s = get_settings()
    uvicorn.run(
        "app.main:app",
        host=s.server.host,
        port=s.server.port,
        reload=_uvicorn_reload_enabled(),
    )


if __name__ == "__main__":
    main()
