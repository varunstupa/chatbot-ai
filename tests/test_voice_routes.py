"""Voice routes: bootstrap, WebSocket auth, origin, capacity, usage caps, full call."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from app.api import voice_routes
from app.api.dependencies import get_rag_pipeline
from app.config.settings import get_settings
from app.main import app
from app.services.voice import session_tokens
from app.services.voice import store as voice_store
from app.services.voice.store import PILOT_KEY
from app.services.voice.usage import day_key
from app.utils.rate_limit import reset_rate_limits_for_tests
from tests.voice_fakes import FakeSTT, FakeTTS

ORIGIN = "http://localhost:3000"


class FakeRag:
    async def stream(self, question, session_id, corpus, **kw):
        yield {"type": "token", "text": "Stupa builds tournament software."}
        yield {"type": "done"}


@pytest.fixture
def voice_on(monkeypatch):
    import app.main as app_main

    # No real startup warm-up in tests (it embeds the guides and loads models).
    monkeypatch.setattr(app_main, "_start_voice_warm_up", lambda *a, **kw: None)
    voice_routes.warm_gate.done()
    s = get_settings()
    v = s.voice
    for k, val in dict(
        enabled=True, store="memory", allowed_origins=[ORIGIN], public_base_url="",
        daily_stt_seconds_cap=3600.0, daily_tts_chars_cap=200000,
        pilot_stt_seconds_cap=36000.0, pilot_tts_chars_cap=2000000,
        greeting="Hi.", hello_timeout_seconds=2,
    ).items():
        monkeypatch.setattr(v, k, val)
    monkeypatch.setattr(s, "deepgram_api_key", SecretStr("dg-test"))
    monkeypatch.setattr(s, "voice_session_signing_key", SecretStr("s" * 40))
    store = voice_store.MemoryVoiceStore()
    voice_store.set_store(store)
    session_tokens.reset_for_tests()
    reset_rate_limits_for_tests()
    voice_routes.admission.active = 0

    fakes: dict = {}

    def make(cfg, settings):
        stt, tts = FakeSTT(), FakeTTS()
        # The caller "speaks" as soon as the first audio frame arrives.
        stt.on_audio = lambda pcm: stt.say("What is Stupa?") if len(stt.audio) == 1 else None
        fakes["stt"], fakes["tts"] = stt, tts
        return stt, tts

    monkeypatch.setattr(voice_routes, "make_providers", make)
    app.dependency_overrides[get_rag_pipeline] = lambda: FakeRag()
    yield store, fakes
    app.dependency_overrides.pop(get_rag_pipeline, None)
    voice_store.set_store(None)
    voice_routes.admission.active = 0


def bootstrap(client, path="/voice/web/session", origin=ORIGIN):
    return client.post(path, headers={"origin": origin} if origin else {})


def test_disabled_voice_is_invisible():
    with TestClient(app) as c:
        assert c.get("/voice/health").status_code == 404
        assert bootstrap(c).status_code == 404
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}):
                pass
        assert e.value.code == 4404


def test_bootstrap_returns_token_and_ws_url(voice_on, monkeypatch):
    with TestClient(app) as c:
        assert c.get("/voice/health").json() == {"enabled": True, "ready": True}
        r = bootstrap(c)
        assert r.status_code == 200
        body = r.json()
        assert body["session_id"].startswith("voice-")
        assert body["ws_url"] == "ws://testserver/voice/web/stream"
        assert bootstrap(c, "/api/voice/web/session").json()["ws_url"] == "ws://testserver/api/voice/web/stream"
        monkeypatch.setattr(get_settings().voice, "public_base_url", "https://chat.example.com/bot")
        assert bootstrap(c).json()["ws_url"] == "wss://chat.example.com/bot/voice/web/stream"


def test_bootstrap_refusals(voice_on, monkeypatch):
    store, _ = voice_on
    with TestClient(app) as c:
        assert bootstrap(c, origin="https://evil.example").status_code == 403
        assert bootstrap(c, origin=None).status_code == 403
        voice_routes.admission.active = 1
        assert bootstrap(c).json() == {"code": "busy"}
        voice_routes.admission.active = 0
        store.add_usage([day_key()], 3500, 0)          # one more 300 s call no longer fits
        assert bootstrap(c).json() == {"code": "unavailable"}


def test_bootstrap_rate_limit(voice_on, monkeypatch):
    monkeypatch.setattr(get_settings().voice, "bootstrap_max_calls", 2)
    with TestClient(app) as c:
        assert [bootstrap(c).status_code for _ in range(3)] == [200, 200, 429]


def test_not_ready_without_secrets_or_caps(voice_on, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "deepgram_api_key", None)
    with TestClient(app) as c:
        assert c.get("/voice/health").json() == {"enabled": True, "ready": False}
        assert bootstrap(c).status_code == 503
    monkeypatch.setattr(s, "deepgram_api_key", SecretStr("dg"))
    monkeypatch.setattr(s.voice, "pilot_tts_chars_cap", 0)
    assert "usage caps not configured" in voice_routes.readiness(s)


def _expect_close(ws, code):
    """Read (and skip audio/JSON) until the server closes; check the close code."""
    for _ in range(500):
        msg = ws.receive()
        if msg["type"] == "websocket.close":
            assert msg.get("code") == code
            return
    raise AssertionError("server did not close the WebSocket")


def test_ws_rejects_bad_origin_and_bad_tokens(voice_on):
    store, fakes = voice_on
    with TestClient(app) as c:
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect("/voice/web/stream", headers={"origin": "https://evil.example"}):
                pass
        assert e.value.code == 4403
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "hello", "token": "forged.token"})
            _expect_close(ws, 4401)
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "something-else"})
            _expect_close(ws, 4400)
    assert "stt" not in fakes   # no provider was ever opened


def test_ws_token_is_single_use(voice_on):
    with TestClient(app) as c:
        token = bootstrap(c).json()["token"]
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "hello", "token": token})
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "end"})
            _expect_close(ws, 1000)
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "hello", "token": token})
            _expect_close(ws, 4401)


def test_ws_busy_when_a_call_is_active(voice_on):
    with TestClient(app) as c:
        token = bootstrap(c).json()["token"]
        voice_routes.admission.active = 1
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "hello", "token": token})
            assert ws.receive_json()["code"] == "busy"
            _expect_close(ws, 4409)


def test_ws_oversized_frame_closes_the_call(voice_on, monkeypatch):
    monkeypatch.setattr(get_settings().voice, "max_frame_bytes", 1000)
    with TestClient(app) as c:
        token = bootstrap(c).json()["token"]
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "hello", "token": token})
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(b"\x00" * 5000)
            _expect_close(ws, 4400)
    assert voice_routes.admission.active == 0


def test_full_call_over_websocket_records_usage(voice_on):
    store, fakes = voice_on
    with TestClient(app) as c:
        token = bootstrap(c).json()["token"]
        with c.websocket_connect("/voice/web/stream", headers={"origin": ORIGIN}) as ws:
            ws.send_json({"type": "hello", "token": token})
            ready = ws.receive_json()
            assert ready["type"] == "ready" and ready["input"]["sample_rate"] == 16000
            ws.send_bytes(b"\x00\x00" * 1600)          # 0.1 s of audio -> caller turn
            # The caller's turn may interrupt the greeting (its audio is then dropped),
            # so wait for the answer's own caption and audio.
            answer_gen = None
            current_gen = None
            answer_frames = 0
            for _ in range(200):
                msg = ws.receive()
                if msg.get("bytes"):
                    if answer_gen is not None and current_gen == answer_gen:
                        answer_frames += 1
                        break
                    continue
                data = json.loads(msg["text"])
                if data.get("type") == "assistant_text" and "tournament software" in data["text"]:
                    answer_gen = data["generation_id"]
                elif data.get("type") == "audio_start":
                    current_gen = data["generation_id"]
            assert answer_gen is not None and answer_frames == 1
            ws.send_json({"type": "end"})
            _expect_close(ws, 1000)
    assert voice_routes.admission.active == 0
    day, pilot = store.usage(day_key()), store.usage(PILOT_KEY)
    assert day.calls == 1 and pilot.calls == 1
    assert day.stt_seconds == pytest.approx(0.1)
    assert day.tts_chars == len("Hi.") + len("Stupa builds tournament software."), fakes["tts"].spoken


def test_calls_are_refused_while_startup_warm_up_runs(voice_on):
    with TestClient(app) as c:
        voice_routes.warm_gate.begin()
        try:
            assert c.get("/voice/health").json() == {"enabled": True, "ready": False}
            assert bootstrap(c).json() == {"code": "unavailable"}
        finally:
            voice_routes.warm_gate.done()
        assert bootstrap(c).status_code == 200
