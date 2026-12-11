"""One caller turn: route to the demo wizard or the website RAG, stream text back.

Routing (the ticket wizard is never called on voice):
1. Explicit ticket/bug-report requests -> a fixed "not on this call" reply.
2. An active demo flow, or a demo request -> ``demo_booking.try_process(channel="voice")``.
   A product question asked in the middle of the flow is answered by RAG and the
   current demo question is asked again, so the flow is not lost.
3. Everything else -> ``RAGPipeline.stream`` on the website corpus with the voice prompt.

The demo call runs in a thread under ``asyncio.shield``: if the caller interrupts while
a confirmed request is being submitted, the submission still finishes and is recorded.

History: the RAG chain saves "question + full answer" only when its stream completes.
``history_marker`` / ``record_history`` fix that up for voice, so memory holds what the
caller actually heard (or an "[interrupted]" marker), never an unheard answer.
"""

from __future__ import annotations

import asyncio
import threading
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from app.config.settings import VoiceConfig
from app.services import demo_booking
from app.services.chat_memory import get_message_history
from app.utils.logger import get_logger

logger = get_logger(__name__)

Route = Literal["rag", "demo", "fixed"]

_TICKET = re.compile(
    r"\b(raise|create|open|file|log|submit|report|make)\b.{0,30}\b(ticket|bug|jira|complaint|issue)\b",
    re.IGNORECASE,
)


# The caller is ending the conversation: say goodbye and hang up.
_BYE = re.compile(
    r"\b(bye|goodbye|good bye|bye bye|see you|talk (to you )?later|hang up|end (the |this )?call|disconnect)\b",
    re.IGNORECASE,
)
_CLOSING = re.compile(
    r"^\s*(?:(?:no|nope|nah|okay|ok|alright|great|perfect)[\s,.!]*)?"
    r"(?:(?:no,?\s+)?(?:thanks|thank you)(?: so much| a lot| very much)?[\s,.!]*)?"
    r"(?:that's all|that is all|that's it|that is it|nothing else|nothing more|i'm good|i am good|all good"
    r"|no more questions|i'm done|i am done|we're done|that will be all)"
    r"(?:[\s,.!]*(?:thanks|thank you|bye|goodbye)(?: so much| a lot| very much)?)*[\s,.!]*$"
    r"|^\s*(?:no|nope|nah)[\s,.!]+(?:thanks|thank you)(?: so much| a lot| very much)?[\s,.!]*$",
    re.IGNORECASE,
)
# "Thank you." on its own: people often thank and keep asking, so don't hang up.
_BARE_THANKS = re.compile(
    r"^\s*(?:okay|ok|great|perfect|alright)?[\s,.!]*(?:thanks|thank you)(?: so much| a lot| very much)?[\s,.!]*$",
    re.IGNORECASE,
)
_YOURE_WELCOME = "You're welcome. Is there anything else I can help you with?"
# "Hello? Am I audible?" / "Can you hear me?" / a bare "Hello": a line check, not a question
# about Stupa. Answer at once instead of searching the website with the model.
_HEARING_CHECK = re.compile(
    r"\b(am i audible|audible|can you hear me|could you hear me|are you hearing me|do you hear me|"
    r"you can hear me|are you there|is anyone there|anybody there|is this working|can you listen)\b",
    re.IGNORECASE,
)
_GREETING_ONLY = re.compile(
    r"^\s*(?:(?:hello|hi|hey|hii|hallo|helo|namaste|good (?:morning|afternoon|evening))[\s,.!?]*)+$",
    re.IGNORECASE,
)
_LINE_OK = "Yes, I can hear you clearly. How can I help you with Stupa today?"


def is_hearing_check(text: str) -> bool:
    """A short "can you hear me?" / greeting with no real question in it."""
    if _GREETING_ONLY.match(text):
        return True
    return bool(_HEARING_CHECK.search(text)) and len(text.split()) <= 10
# "Okay, stop." / "Wait." / "Hold on": the caller wants silence, not an answer.
_STOP = re.compile(
    r"^\s*(?:(?:okay|ok|no|sorry|please)[\s,.!]*)*"
    r"(?:stop|stop it|stop talking|wait|wait a second|hold on|one second|one moment|pause|shut up|be quiet|quiet)"
    r"(?:[\s,.!]*(?:please|now|for a second|a second|a minute))*[\s,.!]*$",
    re.IGNORECASE,
)
_ANYTHING_ELSE = re.compile(
    r"\s*(is there anything else i can help (you )?with\??|what else can i help you with\??)\s*$",
    re.IGNORECASE,
)

def is_goodbye(text: str) -> bool:
    return bool(_BYE.search(text) or _CLOSING.match(text))


@dataclass
class TurnEvent:
    # "hangup": end the call once this reply has been heard.
    kind: Literal["route", "text", "hangup"]
    text: str = ""
    route: Route | None = None


TurnFn = Callable[[str, str], AsyncIterator[TurnEvent]]


def make_turn_fn(rag: Any, cfg: VoiceConfig, *, demo: Any = demo_booking) -> TurnFn:
    """Build the per-call turn function around a ``RAGPipeline``-like object."""

    async def rag_answer(session_id: str, text: str) -> AsyncIterator[str]:
        async for ev in rag.stream(
            text,
            session_id,
            "website",
            prompt_template=cfg.voice_prompt_template,
            no_answer_text=cfg.no_answer_text,
            use_history=True,
            website_cleanup=True,
        ):
            kind = ev.get("type")
            if kind == "token":
                yield str(ev.get("text") or "")
            elif kind == "error":
                logger.warning("voice_rag_error | %s", str(ev.get("message"))[:200])
                yield " " + cfg.error_text
                return

    async def demo_turn(session_id: str, text: str):
        # Shielded so a confirmed submission finishes even if the caller talks over it; if the
        # turn is cut off (the caller kept talking), the wizard discards its slow model result
        # instead of applying it, so the joined sentence can be processed cleanly.
        stop = threading.Event()
        task = asyncio.ensure_future(
            asyncio.to_thread(demo.try_process, session_id, text, channel="voice", cancelled=stop.is_set),
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            raise

    async def turn(session_id: str, text: str) -> AsyncIterator[TurnEvent]:
        state = await asyncio.to_thread(demo.current_state, session_id)

        if state is None and is_goodbye(text):
            yield TurnEvent("route", route="fixed")
            yield TurnEvent("text", cfg.goodbye_text)
            yield TurnEvent("hangup")
            return
        if state is None and _STOP.match(text):
            # The barge-in already stopped the audio; stay quiet and listen.
            yield TurnEvent("route", route="fixed")
            return
        if state is None and is_hearing_check(text):
            yield TurnEvent("route", route="fixed")
            yield TurnEvent("text", _LINE_OK)
            return
        if state is None and _BARE_THANKS.match(text):
            yield TurnEvent("route", route="fixed")
            yield TurnEvent("text", _YOURE_WELCOME)
            return

        if state is None and _TICKET.search(text):
            yield TurnEvent("route", route="fixed")
            yield TurnEvent("text", cfg.ticket_reply)
            return

        result = await demo_turn(session_id, text)
        if result is not None and not result.defer_to_rag and _BYE.search(text):
            # "Thanks, that's all. Bye." during a demo request: do what the wizard decided
            # (e.g. submit), then hang up if the request is finished.
            yield TurnEvent("route", route="demo")
            if await asyncio.to_thread(demo.current_state, session_id) is None:
                # Don't ask "anything else?" and then hang up.
                yield TurnEvent("text", _ANYTHING_ELSE.sub("", result.answer).strip())
                yield TurnEvent("text", " " + cfg.goodbye_text)
                yield TurnEvent("hangup")
            else:
                yield TurnEvent("text", result.answer)
            return
        if result is not None and result.defer_to_rag:
            # A question about Stupa in the middle of a demo request (the wizard decided):
            # answer from the website, then repeat the wizard's question. Flow state unchanged.
            yield TurnEvent("route", route="rag")
            async for tok in rag_answer(session_id, text):
                yield TurnEvent("text", tok)
            yield TurnEvent("text", " " + result.answer)
            return
        if result is not None:
            yield TurnEvent("route", route="demo")
            yield TurnEvent("text", result.answer)
            return

        yield TurnEvent("route", route="rag")
        async for tok in rag_answer(session_id, text):
            yield TurnEvent("text", tok)

    return turn


def history_marker(session_id: str) -> BaseMessage | None:
    """The last message in memory before a turn starts (identity, not equality)."""
    msgs = get_message_history(session_id).messages
    return msgs[-1] if msgs else None


def record_history(
    session_id: str,
    marker: BaseMessage | None,
    user_text: str,
    *,
    spoken_text: str,
    heard_text: str,
    interrupted: bool,
) -> None:
    """Make memory reflect what the caller heard for a RAG turn."""
    hist = get_message_history(session_id)
    msgs = hist.messages
    committed = bool(msgs) and msgs[-1] is not marker and isinstance(msgs[-1], AIMessage)
    if interrupted:
        heard = heard_text.strip()
        ai_text = f"{heard} ... [interrupted]" if heard else "[interrupted before the answer was heard]"
    else:
        ai_text = spoken_text.strip()
    if committed:
        if interrupted:
            msgs[-1] = AIMessage(content=ai_text)
        return
    if ai_text:
        hist.add_messages([HumanMessage(content=user_text), AIMessage(content=ai_text)])
