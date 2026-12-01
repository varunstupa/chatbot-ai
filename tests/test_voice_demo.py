"""Voice demo requests: spoken flow, corrections, deduplicated submission, text unchanged."""

from __future__ import annotations

import socket
import urllib.error

import pytest

from app.services import demo_booking
from app.services.voice import store as voice_store


@pytest.fixture
def posts(tmp_path, monkeypatch):
    """Temp session dir, memory store, recorded (fake) send-email calls."""
    monkeypatch.setattr(demo_booking, "_sessions_dir", lambda: tmp_path)
    monkeypatch.delenv("DEMO_BOOKING_SEND_EMAIL_ENABLED", raising=False)
    monkeypatch.setenv("DEMO_BOOKING_SEND_EMAIL_URL", "https://example.invalid/send-email")
    demo_booking._store.clear()
    voice_store.set_store(voice_store.MemoryVoiceStore())
    calls: list[dict] = []
    outcome = {"fn": lambda: (200, '{"success": true}')}

    def fake_post(url, body):
        calls.append(body)
        return outcome["fn"]()

    monkeypatch.setattr(demo_booking, "_post_stupa_send_email", fake_post)
    yield calls, outcome
    demo_booking._store.clear()
    voice_store.set_store(None)


def say(sid: str, text: str) -> str:
    r = demo_booking.try_process(sid, text, channel="voice")
    assert r is not None, f"not handled: {text!r}"
    return r.answer


def fill_to_confirm(sid: str) -> str:
    assert "full name" in say(sid, "I'd like to book a demo")
    assert "phone number" in say(sid, "My name is Priya Sharma.")
    assert "email" in say(sid, "nine eight seven six five four three two one zero")
    assert "Which product" in say(sid, "priya dot sharma at gmail dot com")
    assert "anything you'd like" in say(sid, "live cast")
    return say(sid, "Skip.")


def test_full_spoken_flow_submits_once(posts):
    calls, _ = posts
    preview = fill_to_confirm("v1")
    assert "Name: Priya Sharma" in preview
    assert "9 8 7 6 5 4 3 2 1 0" in preview
    assert "p r i y a dot s h a r m a, at gmail dot com" in preview
    assert "Interest: Live Cast AI" in preview
    assert "has been submitted" in say("v1", "Yes, please.")
    assert calls == [{
        "fullName": "Priya Sharma",
        "contact": "9876543210",
        "email": "priya.sharma@gmail.com",
        "interests": ["Live Cast AI"],
        "description": "",
    }]
    # The flow is over: another "yes" is not a demo turn and sends nothing.
    assert demo_booking.try_process("v1", "yes", channel="voice") is None
    assert len(calls) == 1


def test_change_email_returns_to_read_back(posts):
    fill_to_confirm("v2")
    assert "email" in say("v2", "Can you change my email?")
    preview = say("v2", "p dot s at outlook dot com")
    # After a correction only the change is read back.
    assert "I've updated your email address to p dot s, at outlook dot com" in preview
    assert "Shall I submit" in preview


def test_invalid_email_and_phone_are_asked_again(posts):
    say("v3", "book a demo")
    say("v3", "Ravi Kumar")
    assert "didn't get a phone number" in say("v3", "I don't remember")
    assert "email" in say("v3", "skip")
    assert "complete email" in say("v3", "ravi at")


def test_repeat_restart_and_cancel(posts):
    say("v4", "can I get a demo")
    say("v4", "Asha Rao")
    assert "phone number" in say("v4", "repeat that")
    assert "start again" in say("v4", "start over")
    assert demo_booking.current_state("v4") == ("collecting", "full_name")
    assert "cancelled" in say("v4", "Cancel.")
    assert demo_booking.current_state("v4") is None


def test_no_at_confirmation_does_not_submit(posts):
    calls, _ = posts
    fill_to_confirm("v5")
    assert "change something" in say("v5", "no")
    assert calls == []
    assert demo_booking.current_state("v5") == ("confirming", "confirm")


def test_definite_failure_can_be_retried(posts):
    calls, outcome = posts

    def refused():
        raise urllib.error.URLError(ConnectionRefusedError())

    outcome["fn"] = refused
    fill_to_confirm("v6")
    assert "couldn't submit" in say("v6", "yes")
    outcome["fn"] = lambda: (200, "{}")
    assert "has been submitted" in say("v6", "yes")
    assert len(calls) == 2


def test_timeout_is_unknown_and_never_resent(posts):
    calls, outcome = posts

    def timeout():
        raise socket.timeout("timed out")

    outcome["fn"] = timeout
    fill_to_confirm("v7")
    reply = say("v7", "yes")
    assert "couldn't confirm" in reply and "submitted" not in reply
    # Same caller, same details again: the earlier, possibly delivered request wins.
    fill_to_confirm("v7")
    say("v7", "yes")
    assert len(calls) == 1


def test_server_error_is_unknown(posts):
    calls, outcome = posts
    outcome["fn"] = lambda: (502, "bad gateway")
    fill_to_confirm("v8")
    assert "couldn't confirm" in say("v8", "yes")


def test_disabled_send_email_is_not_reported_as_submitted(posts, monkeypatch):
    calls, _ = posts
    monkeypatch.setenv("DEMO_BOOKING_SEND_EMAIL_ENABLED", "false")
    fill_to_confirm("v9")
    reply = say("v9", "yes")
    assert "can't send demo requests" in reply and "submitted" not in reply
    assert calls == []


def test_text_flow_is_unchanged(posts):
    r = demo_booking.try_process("t1", "book a demo")
    assert r is not None and r.answer == "## Book a demo\n\nWhat is your **full name**?"
    r = demo_booking.try_process("t1", "Priya Sharma")
    assert r.answer.startswith("Thanks. What is your **contact** number?")
    # Spoken-style input is not normalised on the text channel.
    demo_booking.try_process("t1", "skip")
    r = demo_booking.try_process("t1", "priya dot sharma at gmail dot com")
    assert r.answer == "That does not look like a valid e-mail. Please try again."
