"""LLM_PROVIDER switch and the Bedrock (Converse) chat model, without calling AWS."""

from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.config.settings import Settings
from app.services import bedrock_chat, rag_pipeline


def test_llm_provider_switch_overrides_yaml():
    assert Settings(LLM_PROVIDER="local").llm.provider == "local"
    assert Settings(LLM_PROVIDER="bedrock").llm.provider == "bedrock"
    assert Settings(LLM_PROVIDER="local").llm.model_name == Settings(LLM_PROVIDER="local").llm.local_model_name


def test_unknown_provider_is_refused():
    with pytest.raises(ValueError):
        Settings(LLM_PROVIDER="openai")


def test_switch_picks_the_model(monkeypatch):
    llm_cfg = rag_pipeline.get_settings().llm
    monkeypatch.setattr(llm_cfg, "provider", "bedrock")
    assert type(rag_pipeline._build_llm()).__name__ == "ChatBedrock"
    monkeypatch.setattr(llm_cfg, "provider", "local")
    assert type(rag_pipeline._build_llm()).__name__ == "ChatOllama"


def test_request_joins_turns_of_one_role():
    system, msgs = bedrock_chat._to_request([
        SystemMessage(content="Be brief."),
        HumanMessage(content="first"),
        HumanMessage(content="second"),
        AIMessage(content="answer"),
        HumanMessage(content="next"),
    ])
    assert system == [{"text": "Be brief."}]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[0]["content"][0]["text"] == "first\n\nsecond"


class _FakeRuntime:
    def __init__(self):
        self.calls = []

    def converse(self, **kw):
        self.calls.append(kw)
        return {
            "output": {"message": {"content": [{"text": "Hello"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12},
        }

    def converse_stream(self, **kw):
        self.calls.append(kw)
        return {"stream": [
            {"messageStart": {"role": "assistant"}},
            {"contentBlockDelta": {"delta": {"text": "Hel"}}},
            {"contentBlockDelta": {"delta": {"text": "lo"}}},
            {"messageStop": {"stopReason": "end_turn"}},
        ]}


def _model():
    m = bedrock_chat.ChatBedrock(model="mistral.ministral-3-8b-instruct", region="ap-south-1",
                                 temperature=0, max_tokens=50)
    fake = _FakeRuntime()
    m._client = fake
    return m, fake


def test_invoke_sends_model_and_settings():
    m, fake = _model()
    reply = m.invoke([("system", "Be brief."), ("human", "Hi")])
    assert reply.content == "Hello"
    assert reply.usage_metadata["input_tokens"] == 10
    sent = fake.calls[0]
    assert sent["modelId"] == "mistral.ministral-3-8b-instruct"
    assert sent["inferenceConfig"] == {"maxTokens": 50, "temperature": 0}
    assert sent["system"] == [{"text": "Be brief."}]


def test_sync_and_async_streams_yield_the_text():
    m, _ = _model()
    assert "".join(c.content for c in m.stream("Hi")) == "Hello"

    async def collect():
        return "".join([c.content async for c in m.astream("Hi")])

    assert asyncio.run(collect()) == "Hello"


def test_stream_error_reaches_the_caller():
    m, fake = _model()

    def broken(**kw):
        raise RuntimeError("bedrock down")

    fake.converse_stream = broken

    async def collect():
        return [c async for c in m.astream("Hi")]

    with pytest.raises(RuntimeError, match="bedrock down"):
        asyncio.run(collect())
