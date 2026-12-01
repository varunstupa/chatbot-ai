"""Voice turn routing (demo / RAG / fixed) and voice history bookkeeping."""

from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.config.settings import VoiceConfig
from app.services import demo_booking, ticket_workflow
from app.services.chat_memory import get_message_history, reset_chat_memory_for_tests
from app.services.voice import store as voice_store
from app.services.voice.voice_turn import history_marker, make_turn_fn, record_history


class FakeRag:
    def __init__(self, tokens=("Stupa builds ", "tournament software."), error=None):
        self.calls: list[dict] = []
        self.tokens = tokens
        self.error = error

    async def stream(self, question, session_id, corpus, **kw):
        self.calls.append({"question": question, "corpus": corpus, **kw})
        yield {"type": "session", "session_id": session_id}
        if self.error:
            yield {"type": "error", "message": self.error}
            return
        for t in self.tokens:
            yield {"type": "token", "text": t}
        yield {"type": "done"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(demo_booking, "_sessions_dir", lambda: tmp_path)
    demo_booking._store.clear()
    voice_store.set_store(voice_store.MemoryVoiceStore())
    reset_chat_memory_for_tests()

    def no_tickets(*a, **kw):
        raise AssertionError("the ticket wizard must never run on voice")

    monkeypatch.setattr(ticket_workflow, "try_process", no_tickets)
    yield
    demo_booking._store.clear()
    voice_store.set_store(None)
    reset_chat_memory_for_tests()


def run(turn, sid, text):
    async def go():
        return [ev async for ev in turn(sid, text)]

    events = asyncio.run(go())
    route = next(e.route for e in events if e.kind == "route")
    return route, "".join(e.text for e in events if e.kind == "text")


def test_questions_go_to_website_rag_with_voice_prompt():
    rag = FakeRag()
    cfg = VoiceConfig()
    route, text = run(make_turn_fn(rag, cfg), "s1", "What is Stupa?")
    assert (route, text) == ("rag", "Stupa builds tournament software.")
    call = rag.calls[0]
    assert call["corpus"] == "website"
    assert call["prompt_template"] == cfg.voice_prompt_template
    assert call["no_answer_text"] == cfg.no_answer_text


def test_ticket_requests_get_a_fixed_reply():
    rag = FakeRag()
    cfg = VoiceConfig()
    route, text = run(make_turn_fn(rag, cfg), "s2", "I want to raise a ticket for a bug")
    assert (route, text) == ("fixed", cfg.ticket_reply)
    assert rag.calls == []


def test_demo_request_goes_to_the_wizard():
    rag = FakeRag()
    route, text = run(make_turn_fn(rag, VoiceConfig()), "s3", "Can I book a demo?")
    assert route == "demo" and "full name" in text
    assert rag.calls == []


def test_product_question_mid_flow_keeps_the_demo_step():
    rag = FakeRag(tokens=("Live Cast AI streams matches.",))
    turn = make_turn_fn(rag, VoiceConfig())
    for line in ("book a demo", "Priya Sharma", "skip", "priya at gmail dot com"):
        run(turn, "s4", line)
    assert demo_booking.current_state("s4") == ("collecting", "interest")
    route, text = run(turn, "s4", "What is Live Cast AI?")
    assert route == "rag"
    assert text.startswith("Live Cast AI streams matches.")
    assert "Which product are you interested in" in text
    assert demo_booking.current_state("s4") == ("collecting", "interest")


def test_rag_error_is_spoken_politely():
    cfg = VoiceConfig()
    _, text = run(make_turn_fn(FakeRag(error="ollama down"), cfg), "s5", "What is Stupa?")
    assert cfg.error_text in text and "ollama" not in text


def test_history_for_an_uncommitted_interrupted_answer():
    marker = history_marker("h1")
    record_history("h1", marker, "What is Stupa?", spoken_text="Stupa builds software. It also",
                   heard_text="Stupa builds", interrupted=True)
    msgs = get_message_history("h1").messages
    assert [type(m) for m in msgs] == [HumanMessage, AIMessage]
    assert msgs[1].content == "Stupa builds ... [interrupted]"


def test_history_committed_by_the_chain_is_trimmed_to_what_was_heard():
    hist = get_message_history("h2")
    hist.add_messages([HumanMessage(content="old"), AIMessage(content="old answer")])
    marker = history_marker("h2")
    hist.add_messages([HumanMessage(content="What is Stupa?"), AIMessage(content="Full long answer.")])
    record_history("h2", marker, "What is Stupa?", spoken_text="Full long answer.",
                   heard_text="", interrupted=True)
    assert hist.messages[-1].content == "[interrupted before the answer was heard]"
    assert hist.messages[1].content == "old answer"


def test_history_completed_turn_is_not_duplicated():
    hist = get_message_history("h3")
    marker = history_marker("h3")
    hist.add_messages([HumanMessage(content="Q"), AIMessage(content="A.")])
    record_history("h3", marker, "Q", spoken_text="A.", heard_text="A.", interrupted=False)
    assert len(hist.messages) == 2


@pytest.mark.parametrize("text", [
    "No. Thank you.", "No thanks", "Nope, that's all.", "That's all, thanks.", "Nothing else.",
    "I'm good, thank you", "Okay bye", "Thanks, bye!", "Goodbye", "No, that's it.", "You can end the call now",
])
def test_goodbyes_are_detected(text):
    from app.services.voice.voice_turn import is_goodbye
    assert is_goodbye(text)


@pytest.mark.parametrize("text", [
    "Thank you.", "Thanks", "No, what about pricing?", "That's all I wanted to know about pricing, how much is it?",
    "Is there anything else in Live Cast?", "Who is the CEO?",
])
def test_non_goodbyes_are_not_detected(text):
    from app.services.voice.voice_turn import is_goodbye
    assert not is_goodbye(text)


def run_events(turn, sid, text):
    async def go():
        return [ev async for ev in turn(sid, text)]
    return asyncio.run(go())


def test_goodbye_says_farewell_and_hangs_up():
    rag = FakeRag()
    cfg = VoiceConfig()
    events = run_events(make_turn_fn(rag, cfg), "g1", "No. Thank you.")
    assert [e.kind for e in events] == ["route", "text", "hangup"]
    assert events[1].text == cfg.goodbye_text and rag.calls == []


def test_bare_thanks_keeps_the_call_open():
    events = run_events(make_turn_fn(FakeRag(), VoiceConfig()), "g2", "Thank you.")
    assert "hangup" not in [e.kind for e in events]
    assert "anything else" in "".join(e.text for e in events)


def test_bye_that_finishes_a_demo_request_submits_then_hangs_up():
    from app.services.demo_booking import DemoTurnResult

    class FakeDemo:
        state = ("confirming", "confirm")

        def current_state(self, sid):
            return self.state

        def try_process(self, sid, text, channel="text", **kw):
            self.state = None   # submitted
            return DemoTurnResult(
                "Your demo request has been submitted. The Stupa team will contact you by email. "
                "Is there anything else I can help with?", None)

    cfg = VoiceConfig()
    events = run_events(make_turn_fn(FakeRag(), cfg, demo=FakeDemo()), "g3", "Thanks, that's all. Bye.")
    text = "".join(e.text for e in events)
    assert "has been submitted" in text and "anything else" not in text
    assert text.endswith(cfg.goodbye_text) and events[-1].kind == "hangup"


@pytest.mark.parametrize("text", ["Okay. Stop.", "Wait.", "Hold on please", "stop talking"])
def test_stop_commands_stay_silent(text):
    rag = FakeRag()
    events = run_events(make_turn_fn(rag, VoiceConfig()), "s-stop", text)
    assert "".join(e.text for e in events) == "" and rag.calls == []


def test_stupa_cast_is_live_cast_ai():
    from app.services.demo_booking import _v_match_interest
    assert _v_match_interest("Stupa Cast AI.") == "Live Cast AI"


@pytest.mark.parametrize("text", ["Hello? Am I audible?", "Hello.", "Hi, can you hear me?", "Hello hello", "Are you there?"])
def test_line_checks_get_an_instant_reply_without_the_model(text):
    rag = FakeRag()
    events = run_events(make_turn_fn(rag, VoiceConfig()), "hc", text)
    assert "".join(e.text for e in events).startswith("Yes, I can hear you clearly.") and rag.calls == []


@pytest.mark.parametrize("text", ["Hello, what does Stupa do?", "Who is the CEO?"])
def test_real_questions_are_not_line_checks(text):
    rag = FakeRag()
    run_events(make_turn_fn(rag, VoiceConfig()), "hc2", text)
    assert rag.calls
