"""Turn streamed LLM tokens into short, speakable chunks.

The model streams Markdown-ish text token by token. TTS should start on the first
complete sentence, and must never read Markdown symbols or URLs aloud. Cleaning runs
on whole chunks only (after the chunker has found a boundary), so markup split across
token boundaries is never half-processed.
"""

from __future__ import annotations

import re

# Abbreviations whose trailing dot does not end a sentence.
_ABBREVIATIONS = frozenset({
    "e.g", "i.e", "etc", "vs", "mr", "mrs", "ms", "dr", "prof", "inc", "ltd", "co",
    "approx", "no", "st", "jr", "sr", "fig", "u.s", "a.m", "p.m",
})

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_TAG = re.compile(r"</?think>", re.IGNORECASE)
_MD_LINK = re.compile(r"\[([^\]]*)\]\((?:[^)]*)\)")
_URL = re.compile(r"(?:https?://|www\.)\S*[^\s.,!?;:)]", re.IGNORECASE)
_CITATION = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.MULTILINE)
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}.*$", re.MULTILINE)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|`+|~~)")
_PIPES = re.compile(r"\s*\|\s*")
_SPACES = re.compile(r"\s+")


def clean_for_speech(text: str) -> str:
    """Strip Markdown, URLs, citations and reasoning tags; collapse whitespace."""
    t = _THINK_BLOCK.sub(" ", text or "")
    t = _THINK_TAG.sub(" ", t)
    t = _MD_LINK.sub(r"\1", t)
    t = _URL.sub("the Stupa website", t)
    t = _CITATION.sub("", t)
    t = _TABLE_RULE.sub(" ", t)
    t = _HEADING.sub("", t)
    t = _BULLET.sub("", t)
    t = _EMPHASIS.sub("", t)
    t = _PIPES.sub(", ", t)
    t = _SPACES.sub(" ", t).strip()
    t = re.sub(r"\s+([,.!?;:])", r"\1", t)
    t = re.sub(r"^[,;:\s]+", "", t)
    return t


def _is_sentence_end(buf: str, i: int) -> bool:
    """True if ``buf[i]`` ('.', '!' or '?') ends a sentence and whitespace follows."""
    if i + 1 >= len(buf) or not buf[i + 1].isspace():
        return False
    if buf[i] != ".":
        return True
    j = i - 1
    while j >= 0 and (buf[j].isalpha() or buf[j] == "."):
        j -= 1
    word = buf[j + 1:i].lower()
    if word in _ABBREVIATIONS:
        return False
    # A single capital letter followed by a dot is usually an initial ("J. Smith").
    if len(word) == 1 and buf[i - 1].isupper():
        return False
    return True


class SpeechChunker:
    """Accumulate tokens and release complete sentences (or bounded clauses).

    ``feed`` returns zero or more cleaned chunks ready for TTS; ``flush`` returns what
    is left at the end of the answer. The first chunk may break early at a comma once
    ``first_chunk_min_chars`` is reached, so speech starts sooner.
    """

    def __init__(self, max_chars: int = 220, first_chunk_min_chars: int = 40) -> None:
        self._buf = ""
        self._max = max_chars
        self._first_min = first_chunk_min_chars
        self._emitted = 0

    def feed(self, token: str) -> list[str]:
        self._buf += token or ""
        out: list[str] = []
        while True:
            cut = self._find_cut()
            if cut is None:
                break
            piece, self._buf = self._buf[:cut], self._buf[cut:]
            cleaned = clean_for_speech(piece)
            if cleaned:
                out.append(cleaned)
                self._emitted += 1
        return out

    def flush(self) -> list[str]:
        piece, self._buf = self._buf, ""
        cleaned = clean_for_speech(piece)
        if cleaned:
            self._emitted += 1
            return [cleaned]
        return []

    def _find_cut(self) -> int | None:
        buf = self._buf
        # Paragraph or list-item break.
        nl = buf.find("\n")
        while nl != -1:
            if buf[:nl].strip():
                return nl + 1
            nl = buf.find("\n", nl + 1)
        for i, ch in enumerate(buf):
            if ch in ".!?" and _is_sentence_end(buf, i):
                return i + 1
        if self._emitted == 0 and len(buf) >= self._first_min:
            k = buf.rfind(", ")
            if k >= self._first_min // 2:
                return k + 1
        if len(buf) >= self._max:
            for sep in (", ", "; ", ": ", " "):
                k = buf.rfind(sep, 0, self._max)
                if k > 0:
                    return k + 1
            return self._max
        return None
