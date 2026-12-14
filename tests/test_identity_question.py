"""'Who are you?' in the website chat gets the fixed identity reply."""

from __future__ import annotations

import pytest

from app.services.identity_question import is_identity_question


@pytest.mark.parametrize("q", [
    "Who are you", "who are you?", "Who r u", "hi, who are you?", "What are you?",
    "What is your name?", "whats ur name", "Are you a bot?", "are you human",
    "Tell me about yourself", "tum kaun ho", "Aap kaun hai?", "kon ho tum", "aapka naam kya hai",
])
def test_identity_questions(q):
    assert is_identity_question(q)


@pytest.mark.parametrize("q", [
    "Who are you working with at Stupa?", "Who is the CEO of Stupa?", "What are your products?",
    "Who are the advisors?", "What does Stupa do?", "",
])
def test_other_questions_go_to_the_model(q):
    assert not is_identity_question(q)


def test_pipeline_uses_the_fixed_reply(monkeypatch):
    from app.services import rag_pipeline

    monkeypatch.setattr(rag_pipeline, "_record_turn", lambda *a: None)
    monkeypatch.setattr(rag_pipeline, "_retrieve_with", lambda *a, **k: pytest.fail("model path used"))
    text, sources = rag_pipeline._answer_question_impl("Who are you?", "s1", "website", website_cleanup=True)
    assert text.startswith("I am Stupa voice assistant") and sources == []
