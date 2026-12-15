"""A model on Amazon Bedrock (Converse API) as a LangChain chat model.

Used when llm.provider is "bedrock". Works for any Bedrock chat model that supports Converse
(e.g. mistral.ministral-3-8b-instruct). Credentials: the Bedrock API key (AWS_BEARER_TOKEN_BEDROCK);
without it, the usual AWS credential chain. Region: llm.bedrock_region.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Any, Optional

from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    SystemMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr, SecretStr

_client_lock = threading.Lock()


def _text_of(message: BaseMessage) -> str:
    c = message.content
    if isinstance(c, str):
        return c
    parts = []
    for block in c or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
    return "".join(parts)


def _to_request(messages: list[BaseMessage]) -> tuple[list[dict], list[dict]]:
    """LangChain messages -> (Converse system blocks, Converse messages).

    Converse wants user/assistant turns to alternate, so consecutive turns of one role are joined.
    """
    system: list[dict] = []
    out: list[dict] = []
    for m in messages:
        text = _text_of(m)
        if isinstance(m, SystemMessage):
            if text.strip():
                system.append({"text": text})
            continue
        if not text.strip():
            continue
        role = "assistant" if isinstance(m, AIMessage) else "user"
        if out and out[-1]["role"] == role:
            out[-1]["content"][0]["text"] += "\n\n" + text
        else:
            out.append({"role": role, "content": [{"text": text}]})
    return system, out


class ChatBedrock(BaseChatModel):
    model: str
    region: Optional[str] = None
    temperature: float = 0
    max_tokens: int = 1024
    api_key: Optional[SecretStr] = None

    _client: Any = PrivateAttr(default=None)

    @property
    def _llm_type(self) -> str:
        return "bedrock-converse"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model": self.model, "region": self.region}

    def _runtime(self):
        with _client_lock:
            if self._client is None:
                import boto3

                key = self.api_key.get_secret_value().strip() if self.api_key else ""
                if key:
                    # boto3 reads the Bedrock API key only from the environment; .env is not
                    # exported by the settings loader. Only Bedrock clients use this variable.
                    os.environ["AWS_BEARER_TOKEN_BEDROCK"] = key
                self._client = boto3.client("bedrock-runtime", region_name=self.region)
            return self._client

    def _params(self, messages: list[BaseMessage], stop: Optional[list[str]]) -> dict[str, Any]:
        system, msgs = _to_request(messages)
        cfg: dict[str, Any] = {"maxTokens": self.max_tokens, "temperature": self.temperature}
        if stop:
            cfg["stopSequences"] = stop
        params: dict[str, Any] = {"modelId": self.model, "messages": msgs, "inferenceConfig": cfg}
        if system:
            params["system"] = system
        return params

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        r = self._runtime().converse(**self._params(messages, stop))
        blocks = r.get("output", {}).get("message", {}).get("content", [])
        text = "".join(b.get("text", "") for b in blocks)
        u = r.get("usage") or {}
        msg = AIMessage(
            content=text,
            response_metadata={"model": self.model, "stop_reason": r.get("stopReason")},
            usage_metadata={
                "input_tokens": u.get("inputTokens", 0),
                "output_tokens": u.get("outputTokens", 0),
                "total_tokens": u.get("totalTokens", 0),
            },
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        return await asyncio.to_thread(self._generate, messages, stop)

    def _text_stream(self, messages: list[BaseMessage], stop: Optional[list[str]]) -> Iterator[str]:
        r = self._runtime().converse_stream(**self._params(messages, stop))
        for event in r["stream"]:
            delta = event.get("contentBlockDelta", {}).get("delta", {})
            text = delta.get("text")
            if text:
                yield text

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        for text in self._text_stream(messages, stop):
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=text))
            if run_manager:
                run_manager.on_llm_new_token(text, chunk=chunk)
            yield chunk

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        # boto3 is blocking: read the stream in a thread and hand the pieces over a queue.
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        done = object()

        def pump() -> None:
            try:
                for text in self._text_stream(messages, stop):
                    loop.call_soon_threadsafe(queue.put_nowait, text)
            except BaseException as e:  # re-raised in the event loop below
                loop.call_soon_threadsafe(queue.put_nowait, e)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, done)

        threading.Thread(target=pump, name="bedrock-stream", daemon=True).start()
        while True:
            item = await queue.get()
            if item is done:
                break
            if isinstance(item, BaseException):
                raise item
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=item))
            if run_manager:
                await run_manager.on_llm_new_token(item, chunk=chunk)
            yield chunk
