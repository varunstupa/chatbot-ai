"""VoiceSession with fake STT/TTS/transport: turns, barge-in, limits, cleanup."""

from __future__ import annotations

import asyncio

import pytest

from app.config.settings import VoiceConfig
from app.services.chat_memory import get_message_history, reset_chat_memory_for_tests
from app.services.voice.providers import ProviderError, STTEvent, TTSEvent
from app.services.voice.session import State, VoiceSession
from app.services.voice.voice_turn import TurnEvent
from tests.voice_fakes import Clock, FakeSTT, FakeTransport, FakeTTS, until


def cfg(**kw) -> VoiceConfig:
    base = dict(greeting="Hi.", goodbye_text="Bye.", silence_goodbye_text="Bye now.",
                error_text="Sorry.", max_call_seconds=300, silence_timeout_seconds=60)
    base.update(kw)
    return VoiceConfig(**base)


def answer_turn(text="Stupa builds software. It runs tournaments.", route="rag", gate=None, gate_at=3):
    calls: list[str] = []

    async def turn(sid, user_text):
        calls.append(user_text)
        yield TurnEvent("route", route=route)
        words = text.split(" ")
        for i, w in enumerate(words):
            if gate is not None and i == gate_at:
                await gate.wait()
            yield TurnEvent("text", w + (" " if i < len(words) - 1 else ""))

    turn.calls = calls
    return turn


@pytest.fixture(autouse=True)
def _memory():
    reset_chat_memory_for_tests()
    yield
    reset_chat_memory_for_tests()


class Harness:
    def __init__(self, turn=None, clock=None, tts=None, **cfg_kw):
        self.stt = FakeSTT()
        self.tts = tts or FakeTTS()
        self.transport = FakeTransport()
        self.clock = clock or Clock()
        self.turn = turn or answer_turn()
        self.session = VoiceSession(
            session_id="voice-test", transport=self.transport, stt=self.stt, tts=self.tts,
            turn_fn=self.turn, cfg=cfg(**cfg_kw), clock=self.clock, tick_seconds=0.02,
        )
        self.task: asyncio.Task | None = None

    async def start(self):
        self.task = asyncio.create_task(self.session.run())
        # Greeting spoken and its playback finished.
        await until(lambda: bool(self.tts.spoken) and self.session.state == State.LISTENING
                    and self.session.gen is None)
        return self

    async def result(self, timeout=5.0):
        return await asyncio.wait_for(self.task, timeout)


def test_greeting_then_full_turn_and_history():
    async def go():
        h = await Harness().start()
        assert h.tts.spoken[0] == "Hi."
        ready = h.transport.of_type("ready")[0]
        assert ready["input"]["sample_rate"] == 16000 and ready["output"]["sample_rate"] == 16000
        h.stt.say("What is Stupa?")
        await until(lambda: len(h.tts.spoken) >= 3 and h.session.state == State.LISTENING
                    and h.session.gen is None)
        assert h.tts.spoken[1:] == ["Stupa builds software.", "It runs tournaments."]
        assert h.transport.of_type("transcript")[-1] == {"type": "transcript", "final": True,
                                                         "text": "What is Stupa?"}
        assert [m["text"] for m in h.transport.of_type("assistant_text")][1:] == h.tts.spoken[1:]
        assert len(h.transport.of_type("audio_start")) == 2
        msgs = get_message_history("voice-test").messages
        assert msgs[-1].content == "Stupa builds software. It runs tournaments."
        h.transport.incoming.put_nowait({"type": "end"})
        res = await h.result()
        assert res.reason == "client_end" and res.turns == 1
        assert h.stt.closed and h.tts.closed
        assert h.transport.json[-1] == {"type": "end", "reason": "client_end"}

    asyncio.run(go())


def test_barge_in_during_generation_cancels_and_clears():
    async def go():
        gate = asyncio.Event()  # never set: the answer stalls after 3 words
        h = await Harness(turn=answer_turn("Stupa builds software. It runs tournaments.", gate=gate)).start()
        h.stt.say("What is Stupa?")
        await until(lambda: "Stupa builds software." in h.tts.spoken)
        gen_id = h.session.gen.id
        h.stt.push(STTEvent("transcript", text="wait wait", is_final=False))
        await until(lambda: h.transport.of_type("clear"))
        assert h.transport.of_type("clear")[0]["generation_id"] == gen_id
        assert h.tts.clears == 1
        assert h.session.state == State.LISTENING and h.session.gen is None
        last = get_message_history("voice-test").messages[-1].content
        assert last.endswith("[interrupted]") or last.startswith("[interrupted")
        h.transport.incoming.put_nowait(None)
        assert (await h.result()).reason == "disconnected"

    asyncio.run(go())


def test_short_noise_does_not_interrupt():
    async def go():
        gate = asyncio.Event()
        h = await Harness(turn=answer_turn(gate=gate)).start()
        h.stt.say("What is Stupa?")
        await until(lambda: h.session.state in (State.GENERATING, State.SPEAKING))
        h.stt.push(STTEvent("transcript", text="uh", is_final=False))
        await asyncio.sleep(0.1)
        assert h.transport.of_type("clear") == []
        gate.set()
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_late_audio_of_an_interrupted_generation_is_dropped():
    async def go():
        tts = FakeTTS(auto_clear=False)
        gate = asyncio.Event()
        h = await Harness(turn=answer_turn(gate=gate), tts=tts).start()
        h.stt.say("What is Stupa?")
        await until(lambda: h.session.state == State.SPEAKING)
        h.stt.push(STTEvent("transcript", text="stop please", is_final=False))
        await until(lambda: h.transport.of_type("clear"))
        before = len(h.transport.audio)
        tts.push(TTSEvent("audio", audio=b"\x01\x00" * 100))   # still in flight
        await asyncio.sleep(0.1)
        assert len(h.transport.audio) == before
        tts.push(TTSEvent("cleared"))
        await until(lambda: not h.session._drop_audio)
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_new_turn_while_answering_interrupts_the_old_one():
    async def go():
        gate = asyncio.Event()
        turn = answer_turn(gate=gate)
        h = await Harness(turn=turn).start()
        h.stt.say("First question?")
        await until(lambda: h.session.state in (State.GENERATING, State.SPEAKING))
        gate.set()
        h.stt.say("Second question?")
        await until(lambda: turn.calls == ["First question?", "Second question?"])
        await until(lambda: h.session.gen is None)
        h.transport.incoming.put_nowait({"type": "end"})
        assert (await h.result()).turns == 2

    asyncio.run(go())


def test_silence_ends_the_call_with_goodbye():
    async def go():
        h = await Harness().start()
        h.clock.advance(61)
        res = await h.result()
        assert res.reason == "silence"
        assert h.tts.spoken[-1] == "Bye now."

    asyncio.run(go())


def test_max_duration_ends_the_call_even_while_muted():
    async def go():
        h = await Harness().start()
        h.transport.incoming.put_nowait({"type": "mute", "on": True})
        h.transport.incoming.put_nowait(b"\x00\x00" * 160)
        await asyncio.sleep(0.05)
        assert h.stt.audio == []          # muted audio is neither sent nor billed
        h.clock.advance(301)
        res = await h.result()
        assert res.reason == "max_duration" and h.tts.spoken[-1] == "Bye."

    asyncio.run(go())


def test_audio_is_forwarded_and_counted():
    async def go():
        h = await Harness().start()
        for _ in range(10):
            h.transport.incoming.put_nowait(b"\x00\x00" * 1600)   # 0.1 s each
        await until(lambda: len(h.stt.audio) == 10)
        h.transport.incoming.put_nowait({"type": "end"})
        res = await h.result()
        assert res.stt_seconds == pytest.approx(1.0)

    asyncio.run(go())


def test_keepalive_is_sent_when_no_audio():
    async def go():
        h = await Harness().start()
        h.clock.advance(5)
        await until(lambda: h.stt.keepalives >= 1)
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_provider_error_ends_the_call_and_tells_the_browser():
    async def go():
        h = await Harness().start()
        for _ in range(4):                                  # more drops than reconnects allowed
            h.stt.push(ProviderError("deepgram closed"))
        res = await h.result()
        assert res.reason == "provider_error" and h.stt.connects == 4
        await asyncio.sleep(0)
        assert any(m.get("code") == "provider_error" for m in h.transport.of_type("error"))
        assert h.stt.closed and h.tts.closed

    asyncio.run(go())


def test_provider_connect_failure():
    async def go():
        tts = FakeTTS()
        tts.fail_connect = True
        h = Harness(tts=tts)
        res = await h.session.run()
        assert res.reason == "provider_unavailable"
        assert h.transport.of_type("error")[0]["code"] == "provider_unavailable"

    asyncio.run(go())


def test_tts_usage_cap_ends_the_call():
    async def go():
        long = "This is a long sentence about Stupa. " * 10
        h = await Harness(turn=answer_turn(long), max_tts_chars_per_call=100).start()
        h.stt.say("Tell me everything")
        res = await h.result()
        assert res.reason == "usage_cap"
        assert h.session.tts_chars <= 100 + len("Bye.")

    asyncio.run(go())


def test_turn_failure_is_spoken_as_an_apology():
    async def go():
        async def broken(sid, text):
            yield TurnEvent("route", route="rag")
            raise RuntimeError("boom")

        h = await Harness(turn=broken).start()
        h.stt.say("What is Stupa?")
        await until(lambda: "Sorry." in h.tts.spoken)
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_playback_ack_ends_speaking_early():
    async def go():
        tts = FakeTTS(sample_rate=1000)   # 32 ms of audio per character: long playback
        h = await Harness(tts=tts).start()
        h.stt.say("What is Stupa?")
        await until(lambda: h.session.gen is not None and h.session.gen.synthesis_done)
        gid = h.session.gen.id
        h.transport.incoming.put_nowait({"type": "playback_ack", "generation_id": gid, "done": True})
        await until(lambda: h.session.gen is None, timeout=1.0)
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_first_sentence_is_flushed_immediately_then_once_at_the_end():
    async def go():
        h = await Harness().start()
        greeting_flushes = h.tts.flushes
        h.stt.say("What is Stupa?")
        await until(lambda: h.session.gen is None and len(h.tts.spoken) >= 3)
        # Answer = 2 sentences streamed quickly: flush after sentence 1, final flush for the rest.
        assert h.tts.flushes - greeting_flushes == 2
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_streaming_flushes_respect_the_deepgram_limit():
    async def go():
        h = await Harness().start()
        gen = h.session._new_gen("q")
        now = h.clock()
        h.session._flush_times.extend([now] * 15)
        gen.unflushed = 1
        before = h.tts.flushes
        await h.session._flush(gen, final=False)
        assert h.tts.flushes == before          # streaming flush skipped at the budget
        await h.session._flush(gen, final=True)
        assert h.tts.flushes == before + 1      # end-of-answer flush still sent
        h.session.gen = None
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_sentence_split_by_a_pause_is_answered_as_one_turn():
    async def go():
        gate = asyncio.Event()
        turn = answer_turn(gate=gate, gate_at=0)      # still thinking: nothing spoken yet
        h = await Harness(turn=turn).start()
        h.stt.say("We run forty tournaments a year")
        await until(lambda: turn.calls == ["We run forty tournaments a year"])
        h.stt.say("and we want live scoring.")       # before the assistant said anything
        await until(lambda: len(turn.calls) == 2)
        assert turn.calls[1] == "We run forty tournaments a year and we want live scoring."
        gate.set()
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def _goodbye_turn():
    async def turn(sid, text):
        yield TurnEvent("route", route="fixed")
        yield TurnEvent("text", "Thanks for talking with Stupa. Goodbye!")
        yield TurnEvent("hangup")
    return turn


def test_call_ends_after_the_goodbye_has_played():
    async def go():
        h = await Harness(turn=_goodbye_turn()).start()
        h.stt.say("No, thank you.")
        res = await h.result()
        assert res.reason == "caller_goodbye"
        assert " ".join(h.tts.spoken[-2:]) == "Thanks for talking with Stupa. Goodbye!"
        assert h.transport.json[-1] == {"type": "end", "reason": "caller_goodbye"}

    asyncio.run(go())


def test_speaking_over_the_goodbye_keeps_the_call_open():
    async def go():
        tts = FakeTTS(sample_rate=1000)   # long playback so the caller can interrupt
        h = await Harness(turn=_goodbye_turn(), tts=tts).start()
        h.stt.say("No, thank you.")
        await until(lambda: h.session.state == State.SPEAKING)
        h.stt.push(STTEvent("transcript", text="wait, one more thing", is_final=False))
        await until(lambda: h.transport.of_type("clear"))
        await asyncio.sleep(0.3)
        assert not h.task.done() and not h.session._hangup_requested
        h.transport.incoming.put_nowait({"type": "end"})
        assert (await h.result()).reason == "client_end"

    asyncio.run(go())


def test_low_confidence_background_speech_is_ignored():
    async def go():
        gate = asyncio.Event()
        turn = answer_turn(gate=gate)
        h = await Harness(turn=turn).start()
        h.stt.say("What is Stupa?")
        await until(lambda: h.session.state in (State.GENERATING, State.SPEAKING))
        # Whispers in the room: Deepgram is unsure -> no barge-in, no new turn.
        h.stt.push(STTEvent("transcript", text="five meter okay", is_final=True, speech_final=True,
                            confidence=0.3))
        await asyncio.sleep(0.2)
        assert h.transport.of_type("clear") == [] and turn.calls == ["What is Stupa?"]
        gate.set()
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_confident_words_survive_a_noisy_segment_in_the_same_turn():
    async def go():
        turn = answer_turn()
        h = await Harness(turn=turn).start()
        h.stt.push(STTEvent("transcript", text="What does Stupa Sports do?", is_final=True, confidence=0.95))
        h.stt.push(STTEvent("transcript", text="this website", is_final=True, speech_final=True, confidence=0.35))
        await until(lambda: turn.calls == ["What does Stupa Sports do?"])
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_a_new_question_long_after_an_unanswered_turn_is_not_joined_to_it():
    async def go():
        gate = asyncio.Event()
        turn = answer_turn(gate=gate, gate_at=0)      # first turn never gets to speak
        clock = Clock()
        h = await Harness(turn=turn, clock=clock).start()
        h.stt.say("Hello? Am I audible?")
        await until(lambda: turn.calls == ["Hello? Am I audible?"])
        clock.advance(30)                               # the caller waits, then asks something new
        h.stt.say("What all services Stupa is providing?")
        await until(lambda: len(turn.calls) == 2)
        assert turn.calls[1] == "What all services Stupa is providing?"
        gate.set()
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_a_dropped_stt_connection_is_reconnected_and_the_call_continues():
    async def go():
        turn = answer_turn()
        h = await Harness(turn=turn).start()
        h.stt.push(ProviderError("Deepgram STT closed: code=1006"))
        await until(lambda: h.stt.connects == 2)
        h.stt.say("What is Stupa?")
        await until(lambda: turn.calls == ["What is Stupa?"])
        assert not h.task.done()
        h.transport.incoming.put_nowait({"type": "end"})
        assert (await h.result()).reason == "client_end"

    asyncio.run(go())


def test_a_dropped_tts_connection_is_reconnected_and_the_call_continues():
    async def go():
        turn = answer_turn()
        h = await Harness(turn=turn).start()
        h.tts.push(ProviderError("Deepgram TTS closed: code=1006"))
        await until(lambda: h.tts.connects == 2)
        h.stt.say("What is Stupa?")
        await until(lambda: turn.calls == ["What is Stupa?"] and h.session.gen is None)
        assert "Stupa builds software." in h.tts.spoken and not h.task.done()
        h.transport.incoming.put_nowait({"type": "end"})
        assert (await h.result()).reason == "client_end"

    asyncio.run(go())


def test_filler_waits_for_the_rest_of_the_sentence():
    async def go():
        turn = answer_turn()
        h = await Harness(turn=turn).start()
        h.stt.say("Okay.")
        await asyncio.sleep(0.3)
        assert turn.calls == []                          # held, not answered on its own
        h.stt.say("Actually I wanted to know what all services Stupa is providing.")
        await until(lambda: len(turn.calls) == 1)
        assert turn.calls[0] == "Okay. Actually I wanted to know what all services Stupa is providing."
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())


def test_filler_alone_is_still_answered_after_a_short_wait():
    async def go():
        turn = answer_turn()
        h = await Harness(turn=turn).start()
        h.stt.say("Okay.")
        await until(lambda: turn.calls == ["Okay."], timeout=3)
        h.transport.incoming.put_nowait({"type": "end"})
        await h.result()

    asyncio.run(go())
