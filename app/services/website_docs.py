"""Load the hand-written website knowledge files (docs/website/*.md) into the website corpus.

Runs on every start of the website profile, so a deploy is enough: no manual
/ingest-website call. Re-ingesting is safe, because each file replaces its own
chunks (same source URL).
"""

from __future__ import annotations

from pathlib import Path

from app.utils.logger import get_logger

logger = get_logger(__name__)

DOCS_DIR = Path(__file__).resolve().parent.parent.parent / "docs" / "website"

# The source URL each file is stored under (shown as the answer's source link).
SOURCE_URLS = {
    "stupa-team.md": "https://stupasports.ai/about#team-directory",
    "stupa-facts.md": "https://stupasports.ai/#key-facts",
}


def source_url(path: Path) -> str:
    return SOURCE_URLS.get(path.name, f"https://stupasports.ai/#{path.stem}")


def ingest_all(docs_dir: Path = DOCS_DIR) -> dict[str, int]:
    """Index every .md file in ``docs_dir``; returns chunks per file. Never raises."""
    from app.services import ingestion

    done: dict[str, int] = {}
    if not docs_dir.is_dir():
        logger.warning("website_docs | folder missing: %s", docs_dir)
        return done
    for path in sorted(docs_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
            done[path.name] = ingestion.ingest_website_page(source_url(path), text)
            logger.info("website_docs | %s: %d chunk(s)", path.name, done[path.name])
        except Exception:
            logger.exception("website_docs | failed to index %s", path.name)
    return done
