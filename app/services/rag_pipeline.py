"""Retrieve context from Chroma and answer with configured LLM."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Callable
from threading import Lock
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.prompts import (
    ChatPromptTemplate,
    MessagesPlaceholder,
    PromptTemplate,
)
from langchain_core.runnables import RunnablePassthrough
from langchain_core.runnables.history import RunnableWithMessageHistory

from app.config.settings import get_settings
from app.services.abuse_filter import is_abusive
from app.services.identity_question import is_identity_question
from app.services.other_org_question import asks_about_other_org
from app.services.person_question import person_answer
from app.services.website_limits import answer_slot, over_hourly_limit
from app.services.chat_memory import get_message_history
from app.services.vector_store import CorpusMode, similarity_search
from app.utils.logger import get_logger

logger = get_logger(__name__)

# Custom retrieval: question -> (context text, sources). Replaces the corpus search.
Retriever = Callable[[str], tuple[str, list[dict]]]


def _is_backend_llm_error(exc: BaseException) -> bool:
    try:
        from botocore.exceptions import BotoCoreError, ClientError

        if isinstance(exc, (BotoCoreError, ClientError)):
            return True
    except ImportError:
        pass
    text = str(exc).lower()
    return (
        "ollama" in text
        or "/api/chat" in text
        or "11434" in text
        or "chatopenai" in text
        or "openai" in text
        and "error" in text
    )


def _friendly_llm_error_message(exc: BaseException) -> str:
    """Normalize vague LangChain / aiohttp error strings for operators."""
    raw = str(exc).strip()
    s = get_settings()
    if "bound method" in raw or "clientresponse.text" in raw.lower():
        raw = (
            "LLM HTTP error (response body not included by the client). "
            "Often Ollama HTTP 500: model missing, OOM, or context too long."
        )
    if s.llm.provider in ("local", "ollama"):
        return (
            f"{raw} "
            f"— Ollama: {s.llm.local_base_url}, model `{s.llm.local_model_name}`. "
            "Try: `ollama pull <model>` then `ollama run <model>` and check "
            "`ollama ps` / server logs."
        )
    if s.llm.provider == "bedrock":
        return (
            f"{raw} — Bedrock model `{s.llm.bedrock_model_name}`. Check "
            f"AWS_BEARER_TOKEN_BEDROCK, region `{s.llm.bedrock_region or s.aws_region}`, "
            "and model access in the Bedrock console."
        )
    return raw


_llm_lock = Lock()
_llm = None
_utility_llm = None
_chain_lock = Lock()
_chain_with_history: RunnableWithMessageHistory | None = None


def _build_llm(temperature: float | None = None):
    s = get_settings()
    if not s.llm.is_local:
        from app.services.bedrock_chat import ChatBedrock

        return ChatBedrock(
            model=s.llm.bedrock_model_name,
            region=(s.llm.bedrock_region or s.aws_region or "").strip() or None,
            api_key=s.aws_bearer_token_bedrock,
            max_tokens=s.llm.bedrock_max_tokens,
            temperature=s.llm.temperature if temperature is None else temperature,
        )
    from langchain_ollama import ChatOllama

    return ChatOllama(
        base_url=s.llm.local_base_url,
        model=s.llm.local_model_name,
        temperature=s.llm.temperature if temperature is None else temperature,
        keep_alive=s.llm.local_keep_alive,
        reasoning=s.llm.local_reasoning,
        num_predict=s.llm.local_num_predict,
        num_thread=s.llm.local_num_thread,
    )


def get_llm():
    global _llm
    with _llm_lock:
        if _llm is None:
            _llm = _build_llm()
        return _llm


def get_utility_llm():
    """The same model at temperature 0, for the short helper calls (question rewrite, topic check).

    Their output is a decision, not prose: at a higher temperature the topic check sometimes
    flipped a module question to off-topic, so they never use llm.temperature.
    """
    global _utility_llm
    with _llm_lock:
        if _utility_llm is None:
            _utility_llm = _build_llm(temperature=0)
        return _utility_llm


def _build_chat_prompt() -> ChatPromptTemplate:
    """RAG user turn uses ``rag_turn``; prior Q/A live in ``history``."""
    s = get_settings()
    blocks: list = [
        MessagesPlaceholder("history", optional=True),
        ("human", "{rag_turn}"),
    ]
    sys_msg = (s.llm.system_message or "").strip()
    if sys_msg:
        blocks.insert(0, ("system", "{system_message}"))
    return ChatPromptTemplate.from_messages(blocks)


def get_chain_with_history() -> RunnableWithMessageHistory:
    """
    LangChain runnable: inject ``history``, then ``prompt | llm``.

    History stores short user ``input`` + model replies; ``rag_turn`` holds
    this turn's full RAG prompt (context + question) and is not stored.
    """
    global _chain_with_history
    with _chain_lock:
        if _chain_with_history is None:
            prompt = _build_chat_prompt()
            llm = get_llm()
            # RunnableWithMessageHistory updates history after run (incl. stream end).
            _chain_with_history = RunnableWithMessageHistory(
                RunnablePassthrough.assign(history=_visible_history) | prompt | llm,
                get_message_history,
                input_messages_key="input",
                history_messages_key="history",
            )
        return _chain_with_history


def _visible_history(inputs: dict) -> list:
    """Earlier turns shown to the model. ``use_history`` False hides them; they are still kept."""
    if not inputs.get("use_history", True):
        return []
    cfg = get_settings().stupa_chat
    n = cfg.history_messages
    history = inputs.get("history") or []
    if cfg.history_questions_only:
        history = [m for m in history if getattr(m, "type", "") == "human"]
    return history[-n:] if n > 0 else []


def reset_rag_chain_for_tests() -> None:
    global _chain_with_history
    with _chain_lock:
        _chain_with_history = None


def reset_llm_for_tests() -> None:
    global _llm, _utility_llm
    with _llm_lock:
        _llm = None
        _utility_llm = None
    reset_rag_chain_for_tests()


def _format_context(docs: list) -> str:
    parts = []
    for i, d in enumerate(docs):
        parts.append(f"[{i + 1}] {d.page_content}")
    return "\n\n".join(parts)


def _sources_from_docs(docs: list) -> list[dict]:
    return [
        {
            "filename": d.metadata.get("filename"),
            "source": d.metadata.get("source"),
            "chunk_index": d.metadata.get("chunk_index"),
            "content": d.page_content or "",
        }
        for d in docs
    ]


def _rag_retrieve(
    question: str,
    corpus: CorpusMode = "merged",
) -> tuple[str, str, list[dict]]:
    q = (question or "").strip()
    if not q:
        raise ValueError("Question must not be empty")
    docs = similarity_search(q, corpus=corpus)
    context = _format_context(docs)
    sources = _sources_from_docs(docs)
    return context, q, sources


def _retrieve_with(
    retriever: Retriever | None,
    question: str,
    corpus: CorpusMode,
) -> tuple[str, str, list[dict]]:
    if retriever is None:
        return _rag_retrieve(question, corpus)
    q = (question or "").strip()
    if not q:
        raise ValueError("Question must not be empty")
    context, sources = retriever(q)
    return context, q, sources


def _rag_invoke_payload(
    context: str,
    q: str,
    *,
    prompt_template: str | None = None,
    use_history: bool = True,
) -> dict[str, Any]:
    s = get_settings()
    tmpl_str = (prompt_template or "").strip() or s.rag.prompt_template
    tmpl = PromptTemplate.from_template(tmpl_str)
    rag_turn = tmpl.format(context=context, question=q)
    sys_msg = (s.llm.system_message or "").strip()
    payload: dict[str, Any] = {"input": q, "rag_turn": rag_turn, "use_history": use_history}
    if sys_msg:
        payload["system_message"] = sys_msg
    return payload


def _invoke_answer_text(response: Any) -> str:
    raw = response.content
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts = []
        for block in raw:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts).strip()
    return str(raw).strip()


# Trailing disclaimers models add after a valid answer (end-anchored only).
_TRAILING_IDK = (
    re.compile(
        r"\n*(?:\*\*)?I\s+don'?t\s+know\.?(?:\*\*)?\s*$",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\n*(?:\*\*)?I\s+do\s+not\s+know\.?(?:\*\*)?\s*$",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\n*(?:\*\*)?(?:I\s+am\s+not\s+sure|I'?m\s+not\s+sure)\.?(?:\*\*)?\s*$",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\n+#{1,3}\s*(?:\*\*)?I\s+don'?t\s+know\.?(?:\*\*)?\s*$",
        re.IGNORECASE | re.DOTALL,
    ),
)

# Minimum chars left after strip (avoid gutting short or empty replies).
_MIN_KEPT_AFTER_STRIP = 20

# Website chat only (website_cleanup): small models often explain a missing answer
# ("the Context has no mention of X ...") instead of replying "I don't know". Such
# replies are replaced by the no-answer text.
_IDK_ANY = re.compile(r"\bI\s+(?:do\s+not|don'?t)\s+know\b", re.IGNORECASE)
_IDK_START = re.compile(
    r"^(?:#{1,6}[^\n]*\n+)?\W*I\s+(?:do\s+not|don'?t)\s+know\b", re.IGNORECASE
)
_CONTEXT_REFUSAL = re.compile(
    r"\bno\s+(?:mention|information|details?)\s+(?:of|about|on|regarding)\b"
    r"|\b(?:provided\s+)?(?:context|text|documents?|passages?)\b[^.\n]{0,40}?"
    r"\b(?:does\s+not|doesn'?t|do\s+not|don'?t|contains?\s+no|has\s+no|says\s+nothing)\b"
    r"|\bnot\s+(?:mentioned|provided|found|available|specified|defined|stated)\s+in\s+the\s+"
    r"(?:provided\s+)?(?:context|text|documents?|passages?)\b"
    # "does not provide a publicly listed phone number on its website",
    # "does not specifically mention line calls in the provided context"
    r"|\b(?:does\s+not|doesn'?t|do\s+not|don'?t)\s+(?:specifically\s+|explicitly\s+|publicly\s+)?"
    r"(?:mention|provide|list|specify|state|contain|include|share|disclose)\b[^.\n]{0,80}?"
    r"\b(?:in|on|from|within)\s+(?:the\s+|its\s+)?(?:provided\s+|given\s+)?"
    r"(?:context|website|text|documents?|passages?)\b",
    re.IGNORECASE,
)
# Characters held back before streaming starts, so a refusal is caught before it shows.
_REFUSAL_HOLD_CHARS = 120


def _starts_as_refusal(text: str) -> bool:
    """True once the reply so far is clearly a refusal (checked while streaming)."""
    t = (text or "").strip()
    return bool(_IDK_START.match(t) or _CONTEXT_REFUSAL.search(t))


def _is_refusal(text: str) -> bool:
    """True when the whole reply (trailing "I don't know" already stripped) is a refusal."""
    return _starts_as_refusal(text) or bool(_IDK_ANY.search(text or ""))


# "Based on the provided Context, X is ...": the model echoing its prompt. Removed
# (website_cleanup) at a line or sentence start, with the next letter capitalised, and
# as a mid-sentence aside (", according to the context,").
_CONTEXT_REF = (
    r"(?:based\s+on|according\s+to|as\s+per|from)\s+(?:the\s+)?(?:provided\s+|given\s+|above\s+)?"
    r"(?:context|text|information|documents?|passages?|website\s+text)(?:\s+(?:provided|given|above))?"
)
_CONTEXT_LEAD = re.compile(
    r"(^[ \t]*(?:[-*]\s+)?|[.!?:][ \t]+)" + _CONTEXT_REF + r"\s*[,:]\s*((?:\*\*|__)?)([a-z]?)",
    re.IGNORECASE | re.MULTILINE,
)
_CONTEXT_ASIDE = re.compile(r",\s*" + _CONTEXT_REF + r"\s*(?=[,.;])", re.IGNORECASE)


def _strip_context_lead(text: str) -> str:
    """Remove "Based on the provided Context," mentions; capitalise what follows a removed lead."""
    out = _CONTEXT_LEAD.sub(lambda m: m.group(1) + m.group(2) + m.group(3).upper(), text or "")
    return _CONTEXT_ASIDE.sub("", out)


# Website answers stay short and plain even when the small model ignores the format rules
# (headings, bold, "in the context", long lists).
WEBSITE_MAX_WORDS = 90
_WEBSITE_MAX_BULLETS = 6
_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]*(.*?)[ \t#]*$")
_BULLET = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])\s+")
_CONTEXT_PHRASE = re.compile(
    r"\s*,?\s*(?:" + _CONTEXT_REF + r"|(?:as\s+)?(?:mentioned|listed|stated|given|provided|shown|found)?\s*"
    r"(?:in|from|within)\s+the\s+(?:provided\s+|given\s+|above\s+)?(?:context|documents?|passages?)(?:\s+documents?)?)\b",
    re.IGNORECASE,
)
# "the context states that X" -> "X"
_CONTEXT_SAYS = re.compile(
    r"\b(?:the\s+)?(?:provided\s+|given\s+)?(?:context|documents?|passages?)\s+"
    r"(?:clearly\s+)?(?:states?|says|mentions|shows|indicates|notes|confirms|lists)\s+(?:that\s+)?",
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
# Small models pad a correct answer with an extra, often wrong, sentence
# ("Additionally, he has four advisors…"): only the first sentence may start like this.
_ADD_ON = re.compile(
    r"^\s*(?:additionally|in addition|furthermore|moreover|also)\b|^\s*(?:he|she|they|it)\s+also\b",
    re.I,
)


def _norm_words(s: str) -> str:
    return " ".join(re.findall(r"\w+", (s or "").lower()))


def _tidy_website_answer(text: str, question: str = "") -> str:
    """Plain, short website reply: no headings, bold or Context mentions; capped length."""
    q = _norm_words(question)
    out: list[str] = []
    for line in (text or "").splitlines():
        m = _HEADING.match(line)
        if m:
            title = m.group(1).strip()
            # A heading after the answer starts an extra report section: drop the rest.
            if any(x.strip() for x in out):
                break
            if not title or _norm_words(title) == q or re.search(r"\bcontext\b", title, re.I):
                continue
            line = title
        out.append(line)
    t = "\n".join(out)
    t = re.sub(r"(\*\*|__)(.+?)\1", r"\2", t)
    t = t.replace("**", "")
    t = _CONTEXT_SAYS.sub("", t)
    t = _CONTEXT_PHRASE.sub("", t)
    t = re.sub(r"[ \t]+([.,;:!?])", r"\1", t)

    kept: list[str] = []
    words = bullets = 0
    for line in t.splitlines():
        if not line.strip():
            if kept and kept[-1] != "":
                kept.append("")
            continue
        if _BULLET.match(line):
            bullets += 1
            if bullets > _WEBSITE_MAX_BULLETS:
                break
        else:
            # Sentences that still talk about "the context" are about the prompt, not Stupa.
            sents = [s for s in _SENTENCE_SPLIT.split(line) if not re.search(r"\bcontext\b", s, re.I)]
            if kept or len(sents) > 1:
                first = 0 if kept else 1
                sents = sents[:first] + [x for x in sents[first:] if not _ADD_ON.match(x)]
            if not sents:
                continue
            line = " ".join(sents)
        n = len(line.split())
        if words + n > WEBSITE_MAX_WORDS:
            if not _BULLET.match(line):
                part, cnt = [], words
                for s in _SENTENCE_SPLIT.split(line):
                    if cnt + len(s.split()) > WEBSITE_MAX_WORDS:
                        break
                    part.append(s)
                    cnt += len(s.split())
                if part:
                    kept.append(" ".join(part))
            break
        kept.append(line)
        words += n
    result = "\n".join(kept).strip()
    if result.endswith(":"):
        result = result.rstrip(":").rstrip() + "."
    return result or (text or "").strip()


_LEAK_NGRAM = 7  # this many consecutive prompt words in a reply count as a prompt leak


def _ngrams(text: str, n: int) -> set[tuple[str, ...]]:
    w = re.findall(r"\w+", (text or "").lower())
    return {tuple(w[i : i + n]) for i in range(len(w) - n + 1)}


def _prompt_ngrams() -> set[tuple[str, ...]]:
    """Word 7-grams of the website prompt's instructions (not the Context or the Question)."""
    s = get_settings().stupa_chat
    instructions = (s.prompt_template or "").split("{context}")[0]
    return _ngrams(instructions, _LEAK_NGRAM) - _ngrams(s.abuse_reply, _LEAK_NGRAM)


def _leaks_prompt(text: str) -> bool:
    """True when the reply repeats part of the hidden instructions ("repeat the text above")."""
    # 3+ shared 7-grams = a run of 9+ prompt words; one short shared phrase is not a leak.
    return len(_ngrams(text, _LEAK_NGRAM) & _prompt_ngrams()) >= 3


def _clean_website_answer(text: str, idk: str, question: str = "") -> str:
    """Website reply after the model: a refusal or prompt leak becomes ``idk``; then short and plain."""
    if _is_refusal(text) or _leaks_prompt(text):
        return idk
    return _tidy_website_answer(_strip_context_lead(text), question)


def _website_search_query(question: str) -> str:
    """Website search text: anchor to Stupa when the message does not name it.

    "iska ceo kon h" / "who is the CEO" would otherwise match a customer quote such as
    "<name> - CEO, <other company>"; adding the company name ranks Stupa's own pages first.
    The model gets the same text, so "iska" / "its" is read as Stupa.
    """
    q = (question or "").strip()
    if not q or re.search(r"stupa", q, re.IGNORECASE):
        return q
    return f"{q} Stupa Sports Analytics"


def _fixed_website_reply(question: str) -> str | None:
    """Website messages answered with a fixed line, without the model: abuse, "who are you",
    roles at other organisations ("Who is the CEO of MLTT?") and "Who is <Stupa person>?"
    (from the team directory)."""
    s = get_settings().stupa_chat
    if is_abusive(question):
        return s.abuse_reply
    if is_identity_question(question):
        return s.identity_reply
    if asks_about_other_org(question):
        return "I don't know"
    return person_answer(question)


def _record_turn(session_id: str, question: str, answer: str) -> None:
    """Store a turn whose model stream was stopped early (the chain did not save it)."""
    hist = get_message_history(session_id)
    hist.add_user_message(question)
    hist.add_ai_message(answer)


def _strip_spurious_trailing_idk(text: str) -> str:
    """
    Remove a trailing \"I don't know\" (and close variants) when the model
    appends it after already answering. Only matches the response tail.
    """
    raw = (text or "").rstrip()
    if len(raw) < _MIN_KEPT_AFTER_STRIP:
        return raw
    out = raw
    changed = True
    while changed:
        changed = False
        for pat in _TRAILING_IDK:
            candidate = pat.sub("", out).rstrip()
            if candidate != out and len(candidate) >= _MIN_KEPT_AFTER_STRIP:
                out = candidate
                changed = True
                break
    return out


def _ai_message_text(msg: Any) -> str:
    c = getattr(msg, "content", None)
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for block in c:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts)
    return str(c)


def _apply_stripped_answer_to_history(session_id: str, stripped: str) -> None:
    """Align last assistant turn with cleaned text (memory matches user-visible)."""
    sid = (session_id or "").strip()
    if not sid or not (stripped and stripped.strip()):
        return
    hist = get_message_history(sid)
    msgs = hist.messages
    if not msgs:
        return
    last = msgs[-1]
    if not isinstance(last, AIMessage):
        return
    if _ai_message_text(last).strip() == stripped.strip():
        return
    msgs[-1] = AIMessage(content=stripped)


def _stream_chunk_text(chunk: Any) -> str:
    raw = getattr(chunk, "content", None)
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts = []
        for block in raw:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts)
    return str(raw)


def _answer_question_impl(
    question: str,
    session_id: str,
    corpus: CorpusMode = "merged",
    *,
    prompt_template: str | None = None,
    retriever: Retriever | None = None,
    no_answer_text: str | None = None,
    use_history: bool = True,
    website_cleanup: bool = False,
) -> tuple[str, list[dict]]:
    if not (session_id or "").strip():
        raise ValueError("session_id must be non-empty")
    sid = session_id.strip()
    text = _fixed_website_reply(question) if website_cleanup else None
    if text is not None:
        _record_turn(sid, (question or "").strip(), text)
        return text, []
    search_q = _website_search_query(question) if website_cleanup else question
    context, q, sources = _retrieve_with(retriever, search_q, corpus)
    if not sources:
        text = no_answer_text or "I don't know"
        _apply_stripped_answer_to_history(sid, text)
        logger.info(
            "rag_query_complete",
            extra={
                "question_len": len(q),
                "sources": 0,
                "no_chunks": True,
            },
        )
        return text, sources
    payload = _rag_invoke_payload(
        context,
        q,
        prompt_template=prompt_template,
        use_history=use_history,
    )
    chain = get_chain_with_history()
    cfg = {"configurable": {"session_id": sid}}
    try:
        response = chain.invoke(payload, config=cfg)
    except (ValueError, OSError) as e:
        if _is_backend_llm_error(e):
            raise RuntimeError(_friendly_llm_error_message(e)) from e
        raise
    except Exception as e:
        if _is_backend_llm_error(e):
            raise RuntimeError(_friendly_llm_error_message(e)) from e
        raise
    text = _strip_spurious_trailing_idk(_invoke_answer_text(response))
    if website_cleanup:
        text = _clean_website_answer(text, no_answer_text or "I don't know", q)
    _apply_stripped_answer_to_history(sid, text)
    logger.info(
        "rag_query_complete",
        extra={"question_len": len(q), "sources": len(sources)},
    )
    return text, sources


async def _stream_answer_impl(
    question: str,
    session_id: str,
    corpus: CorpusMode = "merged",
    *,
    prompt_template: str | None = None,
    retriever: Retriever | None = None,
    no_answer_text: str | None = None,
    use_history: bool = True,
    website_cleanup: bool = False,
    raw_stream: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Yield SSE payloads; history commits when ``astream`` completes.

    First event has type ``session`` and key ``session_id`` so stream clients
    can persist the id without reading response headers.

    Final ``done`` may include ``answer`` (canonical text) if trailing disclaimers
    were removed—clients may replace the assembled token buffer with it.

    ``website_cleanup``: the first characters are held back until the reply is clearly
    not a refusal; a refusal stops the model and only the no-answer text is sent.
    "Based on the provided Context," openings are removed (later ones via ``done.answer``).

    ``raw_stream`` (website text chat): tokens are sent as the model writes them, like the
    admin chat: no hold-back and no cleanup afterwards. The abuse filter, the no-sources
    reply and the load limits still apply.
    """
    if not (session_id or "").strip():
        raise ValueError("session_id must be non-empty")
    sid = session_id.strip()
    # Lets browsers / fetch clients bind multi-turn memory without header/cookie.
    yield {"type": "session", "session_id": sid}

    text = _fixed_website_reply(question) if website_cleanup else None
    if text is not None:
        yield {"type": "sources", "chunks": []}
        yield {"type": "token", "text": text}
        _record_turn(sid, (question or "").strip(), text)
        yield {"type": "done"}
        return

    search_q = _website_search_query(question) if website_cleanup else question
    context, q, sources = await asyncio.to_thread(
        _retrieve_with, retriever, search_q, corpus
    )
    yield {"type": "sources", "chunks": sources}

    if not sources:
        idk = no_answer_text or "I don't know"
        yield {"type": "token", "text": idk}
        _apply_stripped_answer_to_history(sid, idk)
        logger.info(
            "rag_stream_complete",
            extra={"question_len": len(q), "sources": 0, "no_chunks": True},
        )
        yield {"type": "done"}
        return

    payload = _rag_invoke_payload(
        context,
        q,
        prompt_template=prompt_template,
        use_history=use_history,
    )
    chain = get_chain_with_history()
    cfg = {"configurable": {"session_id": sid}}
    idk = no_answer_text or "I don't know"
    accumulated: list[str] = []
    holding = website_cleanup and not raw_stream  # tokens are sent only once this is False
    refused = False
    stream = chain.astream(payload, config=cfg)
    try:
        async for chunk in stream:
            text = _stream_chunk_text(chunk)
            if not text:
                continue
            accumulated.append(text)
            if not holding:
                yield {"type": "token", "text": text}
                continue
            so_far = "".join(accumulated)
            if _starts_as_refusal(so_far):
                refused = True
                break  # stop the model: the explanation is never shown
            if len(so_far) >= _REFUSAL_HOLD_CHARS:
                holding = False
                yield {"type": "token", "text": _strip_context_lead(so_far)}
    except Exception as e:
        if _is_backend_llm_error(e):
            logger.exception("stream_failed_llm_backend")
            yield {
                "type": "error",
                "message": _friendly_llm_error_message(e),
            }
        else:
            logger.exception("stream_failed", extra={"error": str(e)})
            yield {"type": "error", "message": str(e)}
        return
    finally:
        await stream.aclose()  # closes the Ollama request, so generation stops

    if refused:
        yield {"type": "token", "text": idk}
        _record_turn(sid, q, idk)
        logger.info(
            "rag_stream_complete",
            extra={"question_len": len(q), "sources": len(sources), "refusal": True},
        )
        yield {"type": "done"}
        return

    full = "".join(accumulated)
    cleaned = _strip_spurious_trailing_idk(full)
    if website_cleanup and not raw_stream:
        cleaned = _clean_website_answer(cleaned, idk, q)
    if holding:
        # Short reply that ended while held back: nothing was sent yet.
        yield {"type": "token", "text": cleaned}
        full = cleaned
    _apply_stripped_answer_to_history(sid, cleaned)

    logger.info(
        "rag_stream_complete",
        extra={"question_len": len(q), "sources": len(sources)},
    )
    done_payload: dict[str, Any] = {"type": "done"}
    if cleaned != full:
        done_payload["answer"] = cleaned
    yield done_payload


class RAGPipeline:
    """Thin wrapper for dependency injection and testing."""

    async def answer(
        self,
        question: str,
        session_id: str,
        corpus: CorpusMode = "merged",
        *,
        prompt_template: str | None = None,
        retriever: Retriever | None = None,
        no_answer_text: str | None = None,
        use_history: bool = True,
        website_cleanup: bool = False,
    ) -> tuple[str, list[dict]]:
        return await asyncio.to_thread(
            answer_question,
            question,
            session_id,
            corpus,
            prompt_template=prompt_template,
            retriever=retriever,
            no_answer_text=no_answer_text,
            use_history=use_history,
            website_cleanup=website_cleanup,
        )

    async def stream(
        self,
        question: str,
        session_id: str,
        corpus: CorpusMode = "merged",
        *,
        prompt_template: str | None = None,
        retriever: Retriever | None = None,
        no_answer_text: str | None = None,
        use_history: bool = True,
        website_cleanup: bool = False,
        raw_stream: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        async for item in stream_answer(
            question,
            session_id,
            corpus,
            prompt_template=prompt_template,
            retriever=retriever,
            no_answer_text=no_answer_text,
            use_history=use_history,
            website_cleanup=website_cleanup,
            raw_stream=raw_stream,
        ):
            yield item


def _website_limit_reply(session_id: str) -> str | None:
    """Hourly per-session limit of the public website chat (None = allowed)."""
    if over_hourly_limit(session_id):
        logger.info("website_limit | hourly limit reached")
        return get_settings().stupa_chat.limit_reply
    return None


def answer_question(
    question: str,
    session_id: str,
    corpus: CorpusMode = "merged",
    *,
    prompt_template: str | None = None,
    retriever: Retriever | None = None,
    no_answer_text: str | None = None,
    use_history: bool = True,
    website_cleanup: bool = False,
) -> tuple[str, list[dict]]:
    """Answer one question. Website chat (``website_cleanup``) also applies the load limits."""
    kwargs = dict(
        prompt_template=prompt_template,
        retriever=retriever,
        no_answer_text=no_answer_text,
        use_history=use_history,
        website_cleanup=website_cleanup,
    )
    if not website_cleanup:
        return _answer_question_impl(question, session_id, corpus, **kwargs)
    if not (session_id or "").strip():
        raise ValueError("session_id must be non-empty")
    limited = _website_limit_reply(session_id.strip())
    if limited:
        return limited, []
    with answer_slot() as ok:
        if not ok:
            logger.info("website_limit | busy")
            return get_settings().stupa_chat.busy_reply, []
        return _answer_question_impl(question, session_id, corpus, **kwargs)


async def stream_answer(
    question: str,
    session_id: str,
    corpus: CorpusMode = "merged",
    *,
    prompt_template: str | None = None,
    retriever: Retriever | None = None,
    no_answer_text: str | None = None,
    use_history: bool = True,
    website_cleanup: bool = False,
    raw_stream: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Stream one answer (see ``_stream_answer_impl``). Website chat also applies the load limits."""
    inner = _stream_answer_impl(
        question,
        session_id,
        corpus,
        prompt_template=prompt_template,
        retriever=retriever,
        no_answer_text=no_answer_text,
        use_history=use_history,
        website_cleanup=website_cleanup,
        raw_stream=raw_stream,
    )
    if not website_cleanup:
        async for ev in inner:
            yield ev
        return
    if not (session_id or "").strip():
        raise ValueError("session_id must be non-empty")
    sid = session_id.strip()
    reply = _website_limit_reply(sid)
    with answer_slot() as ok:
        if reply is None and not ok:
            logger.info("website_limit | busy")
            reply = get_settings().stupa_chat.busy_reply
        if reply is not None:
            await inner.aclose()
            yield {"type": "session", "session_id": sid}
            yield {"type": "sources", "chunks": []}
            yield {"type": "token", "text": reply}
            yield {"type": "done"}
            return
        async for ev in inner:
            yield ev
