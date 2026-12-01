"""Fake STT / TTS / browser transport for the voice tests (no network, no Deepgram)."""

from __future__ import annotations

import asyncio
import time

from app.services.voice.providers import ProviderError, STTEvent, TTSEvent
from app.services.voice.session import TransportClosed


class FakeSTT:
    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.audio: list[bytes] = []
        self.keepalives = 0
        self.connected = False
        self.closed = False
        self.on_audio = None  # optional callback(bytes) -> None

    async def connect(self) -> None:
        self.connected = True
        self.connects = getattr(self, "connects", 0) + 1
        # A reconnect after close(): drop the end-of-stream marker close() queued.
        kept = [ev for ev in list(self.queue._queue) if ev is not None]
        self.queue = asyncio.Queue()
        for ev in kept:
            self.queue.put_nowait(ev)

    async def send_audio(self, pcm16: bytes) -> None:
        self.audio.append(pcm16)
        if self.on_audio:
            self.on_audio(pcm16)

    async def keepalive(self) -> None:
        self.keepalives += 1

    def push(self, ev: STTEvent | Exception | None) -> None:
        self.queue.put_nowait(ev)

    def say(self, text: str) -> None:
        """A complete caller turn."""
        self.push(STTEvent("transcript", text=text, is_final=True, speech_final=True))

    async def events(self):
        while True:
            ev = await self.queue.get()
            if ev is None:
                return
            if isinstance(ev, Exception):
                raise ev
            yield ev

    async def close(self) -> None:
        self.closed = True
        self.queue.put_nowait(None)


class FakeTTS:
    """Each spoken character becomes 1 ms of audio (16 kHz PCM16 = 32 bytes/ms)."""

    def __init__(self, sample_rate: int = 16000, *, auto_audio: bool = True, auto_clear: bool = True) -> None:
        self.sample_rate = sample_rate
        self.queue: asyncio.Queue = asyncio.Queue()
        self.spoken: list[str] = []
        self.flushes = 0
        self.clears = 0
        self.auto_audio = auto_audio
        self.auto_clear = auto_clear
        self.closed = False
        self.fail_connect = False

    async def connect(self) -> None:
        if self.fail_connect:
            raise ProviderError("no connection")
        self.connects = getattr(self, "connects", 0) + 1
        kept = [ev for ev in list(self.queue._queue) if ev is not None]
        self.queue = asyncio.Queue()
        for ev in kept:
            self.queue.put_nowait(ev)

    async def speak(self, text: str) -> None:
        self.spoken.append(text)
        if self.auto_audio:
            self.queue.put_nowait(TTSEvent("audio", audio=b"\x00\x00" * 16 * len(text)))

    async def flush(self) -> None:
        self.flushes += 1
        self.queue.put_nowait(TTSEvent("flushed"))

    async def clear(self) -> None:
        self.clears += 1
        if self.auto_clear:
            self.queue.put_nowait(TTSEvent("cleared"))

    def push(self, ev: TTSEvent | Exception | None) -> None:
        self.queue.put_nowait(ev)

    async def events(self):
        while True:
            ev = await self.queue.get()
            if ev is None:
                return
            if isinstance(ev, Exception):
                raise ev
            yield ev

    async def close(self) -> None:
        self.closed = True
        self.queue.put_nowait(None)


class FakeTransport:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.json: list[dict] = []
        self.audio: list[bytes] = []

    async def receive(self):
        item = await self.incoming.get()
        if item is None:
            raise TransportClosed()
        return item

    async def send_json(self, data: dict) -> None:
        self.json.append(data)

    async def send_audio(self, data: bytes) -> None:
        self.audio.append(data)

    def of_type(self, kind: str) -> list[dict]:
        return [m for m in self.json if m.get("type") == kind]


class Clock:
    """Real monotonic time plus an offset tests can jump forward."""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.monotonic() + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds


async def until(cond, timeout: float = 3.0, step: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(step)
