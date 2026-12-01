"""Model-driven voice demo flow: the model reads intent/fields, code guards and decides."""

from __future__ import annotations

import pytest

from app.services import demo_booking
from app.services.voice import demo_understanding
from app.services.voice import store as voice_store
from app.services.voice.demo_understanding import Understanding, validate


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """Each call to understand() returns the next scripted Understanding."""
    monkeypatch.setattr(demo_booking, "_sessions_dir", lambda: tmp_path)
    monkeypatch.setenv("DEMO_BOOKING_SEND_EMAIL_URL", "https://example.invalid/send-email")
    monkeypatch.delenv("DEMO_BOOKING_SEND_EMAIL_ENABLED", raising=False)
    demo_booking._store.clear()
    voice_store.set_store(voice_store.MemoryVoiceStore())
    posts: list[dict] = []
    monkeypatch.setattr(demo_booking, "_post_stupa_send_email", lambda url, body: posts.append(body) or (200, "{}"))
    queue: list[Understanding] = []
    seen_asks: list[str] = []

    def fake(utterance, *, ask, collected):
        seen_asks.append(ask)
        return queue.pop(0)

    monkeypatch.setattr(demo_understanding, "understand", fake)
    yield queue, posts, seen_asks
    demo_booking._store.clear()
    voice_store.set_store(None)


def say(sid, text):
    r = demo_booking.try_process(sid, text, channel="voice")
    assert r is not None
    return r


def test_a_check_question_is_never_stored_as_the_name(scripted):
    queue, _, _ = scripted
    say("m1", "book a demo")
    queue.append(Understanding("check"))
    r = say("m1", "Are you getting my name?")
    assert r.answer.startswith("Yes, I can hear you.") and "full name" in r.answer
    assert demo_booking.current_state("m1") == ("collecting", "full_name")
    assert r.flow.slots["full_name"] == ""


def test_details_in_any_order_and_only_missing_ones_are_asked(scripted):
    queue, _, _ = scripted
    say("m2", "book a demo")
    queue.append(Understanding("answer", {"full_name": "Priya", "email": "priya@gmail.com"}))
    r = say("m2", "I'm Priya and my email is priya at gmail dot com")
    assert r.answer.startswith("Thanks, Priya.") and "phone number" in r.answer
    queue.append(Understanding("skip"))
    r = say("m2", "I'd rather not")
    assert "Which product" in r.answer            # email already known: not asked again
    queue.append(Understanding("skip"))
    say("m2", "the streaming one")                  # clean product name: no model call
    r = say("m2", "nothing else")
    assert r.answer.startswith("No problem. Let me read that back.")
    assert demo_booking.current_state("m2") == ("confirming", "confirm")


def test_product_question_mid_flow_defers_to_rag_without_changing_state(scripted):
    queue, _, _ = scripted
    say("m3", "book a demo")
    queue.append(Understanding("question"))
    r = say("m3", "What is Live Cast AI exactly?")
    assert r.defer_to_rag and "full name" in r.answer
    assert demo_booking.current_state("m3") == ("collecting", "full_name")


def test_naming_a_wrong_field_jumps_to_it_then_back_to_read_back(scripted):
    queue, posts, _ = scripted
    say("m4", "book a demo")
    queue.append(Understanding("answer", {"full_name": "Priya Sharma", "email": "p@gmail.com",
                                          "interest": "Live Cast AI"}))
    queue.append(Understanding("skip"))
    queue.append(Understanding("skip"))
    say("m4", "Priya Sharma, p at gmail dot com, live cast")
    say("m4", "skip")
    say("m4", "skip")
    queue.append(Understanding("deny", change_field="email"))
    r = say("m4", "actually my email is wrong")
    assert "email address" in r.answer
    queue.append(Understanding("answer", {"email": "priya.s@outlook.com"}))
    r = say("m4", "priya dot s at outlook dot com")
    assert "I've updated your email address to p r i y a dot s, at outlook dot com" in r.answer
    assert "Let me read that back" not in r.answer        # no full read-back after a correction
    queue.append(Understanding("confirm"))
    assert "has been submitted" in say("m4", "yes go ahead").answer
    assert posts[0]["email"] == "priya.s@outlook.com"


def test_confirm_before_read_back_does_not_submit(scripted):
    queue, posts, _ = scripted
    say("m5", "book a demo")
    queue.append(Understanding("confirm"))
    r = say("m5", "yes")
    assert "full name" in r.answer and posts == []


def test_model_down_falls_back_to_rules(scripted, monkeypatch):
    monkeypatch.setattr(demo_understanding, "understand", lambda *a, **kw: None)
    say("m6", "book a demo")
    assert "phone number" in say("m6", "Priya Sharma").answer


# ------------------------------------------------------------------ code-side guards

def test_invented_values_are_rejected():
    u = validate({"intent": "answer", "full_name": "Rahul Verma", "email": "rahul@x.com",
                  "contact": "9999999999"}, "my name is Priya")
    assert u.fields == {} and set(u.rejected) == {"full_name", "email", "contact"}


def test_questions_never_carry_fields():
    u = validate({"intent": "check", "full_name": "Are you getting my name"}, "Are you getting my name?")
    assert u.intent == "check" and u.fields == {}


def test_spoken_values_are_normalised_and_accepted():
    u = validate({"intent": "answer", "full_name": "Priya Sharma", "email": "priya dot sharma at gmail dot com",
                  "contact": "nine eight seven six five four three two one zero"},
                 "Priya Sharma, priya dot sharma at gmail dot com, nine eight seven six five four three two one zero")
    assert u.fields == {"full_name": "Priya Sharma", "email": "priya.sharma@gmail.com", "contact": "9876543210"}


def test_unknown_intent_is_unusable():
    assert validate({"intent": "dance"}, "hello") is None


def test_clean_values_and_open_questions_skip_the_model(scripted):
    queue, _, seen_asks = scripted
    say("m7", "book a demo")
    queue.append(Understanding("answer", {"full_name": "Priya Sharma"}))
    say("m7", "Priya Sharma")                                          # names always use the model
    assert "email" in say("m7", "nine eight seven six five four three two one zero").answer
    assert "Which product" in say("m7", "priya dot sharma at gmail dot com").answer
    r = say("m7", "What is Live Cast AI?")
    assert r.defer_to_rag
    assert "anything you'd like" in say("m7", "the second one").answer
    assert len(seen_asks) == 1                                         # model called for the name only


def test_interest_matching_handles_negation_and_ordinals():
    m = demo_booking._v_match_interest
    assert m("not live cast") is None
    assert m("the second one") == "Live Cast AI"
    assert m("two") == "Live Cast AI"
    assert m("I don't know") is None


def test_bot_question_always_gets_the_honest_disclosure():
    u = validate({"intent": "check", "reply": "Yes, I am a real Stupa representative."},
                 "am I talking to a real person or a bot?")
    assert u.reply == demo_understanding.AI_DISCLOSURE


def test_model_replies_claiming_to_be_human_or_booking_are_dropped():
    assert validate({"intent": "check", "reply": "I'm a real person from Stupa."}, "hello there").reply is None
    assert validate({"intent": "check", "reply": "Your demo is booked."}, "hello there").reply is None
    assert validate({"intent": "check", "reply": "Yes, I can hear you clearly."}, "can you hear me").reply         == "Yes, I can hear you clearly."


def test_check_uses_the_models_reply(scripted):
    queue, _, _ = scripted
    say("m8", "book a demo")
    queue.append(Understanding("check", reply="Yes, I can hear you clearly."))
    assert say("m8", "can you hear me").answer.startswith("Yes, I can hear you clearly. What's your full name?")


def _to_notes_step(queue, sid):
    say(sid, "book a demo")
    queue.append(Understanding("answer", {"full_name": "Rohan Mehta", "contact": "9811223344",
                                          "email": "rohan@gmail.com", "interest": "Live Cast AI"}))
    return say(sid, "Rohan Mehta, 9811223344, rohan at gmail dot com, live cast")


def test_email_is_spelled_back_and_no_reopens_it(scripted):
    queue, _, _ = scripted
    r = _to_notes_step(queue, "m9")
    assert "I have your email as r o h a n, at gmail dot com" in r.answer
    assert "I have your number as 9 8 1 1 2 2 3 3 4 4" in r.answer
    queue.append(Understanding("deny"))
    r = say("m9", "no that's wrong")
    assert r.answer.startswith("Sorry about that.") and "email" in r.answer
    assert demo_booking.current_state("m9") == ("collecting", "email")


def test_submit_request_before_optional_notes_goes_to_read_back_not_submit(scripted):
    queue, posts, _ = scripted
    _to_notes_step(queue, "m10")
    queue.append(Understanding("confirm"))
    r = say("m10", "yes that's correct, please submit it")
    assert "Let me read that back" in r.answer and posts == []
    assert demo_booking.current_state("m10") == ("confirming", "confirm")


def test_statement_at_notes_step_is_the_note_even_if_model_says_question(scripted):
    queue, _, _ = scripted
    _to_notes_step(queue, "m11")
    queue.append(Understanding("question"))
    r = say("m11", "and we want live scoring")
    assert not r.defer_to_rag and "Let me read that back" in r.answer
    assert r.flow.slots["description"] == "and we want live scoring"


def test_goodbye_at_read_back_asks_instead_of_cancelling(scripted):
    queue, posts, _ = scripted
    _to_notes_step(queue, "m12")
    queue.append(Understanding("skip"))
    say("m12", "nothing else")
    assert demo_booking.current_state("m12") == ("confirming", "confirm")
    queue.append(Understanding("cancel"))
    r = say("m12", "Thanks, that's all. Bye.")
    assert r.answer.startswith("Before you go, shall I submit") and posts == []
    assert demo_booking.current_state("m12") == ("confirming", "confirm")
    queue.append(Understanding("cancel"))
    assert "cancelled" in say("m12", "no, cancel it").answer


def _replay_rohan(queue, sid):
    """Rohan's call: details given, correction pending, then 'yes, please submit'."""
    _to_notes_step(queue, sid)
    queue.append(Understanding("answer", {"description": "We run 40 tournaments a year"}))
    say(sid, "We run 40 tournaments a year")
    queue.append(Understanding("change", change_field="email"))
    say(sid, "actually my email is wrong")                       # asks for the new email
    queue.append(Understanding("confirm"))
    return say(sid, "Yes, that's correct. Please submit it.")


def test_goodbye_after_asking_to_submit_submits(scripted):
    queue, posts, _ = scripted
    r = _replay_rohan(queue, "m13")
    assert "Let me read that back" in r.answer
    assert r.answer.endswith("I'll submit it now, unless you'd like to change something or cancel.")
    assert posts == []                                           # not before the read-back
    queue.append(Understanding("cancel"))                         # model reads "bye" as cancel
    r = say("m13", "Thanks, that's all. Bye.")
    assert "has been submitted" in r.answer and len(posts) == 1


def test_explicit_cancel_still_cancels_after_asking_to_submit(scripted):
    queue, posts, _ = scripted
    _replay_rohan(queue, "m14")
    queue.append(Understanding("cancel"))
    assert "cancelled" in say("m14", "no wait, cancel it, I don't want a demo").answer
    assert posts == []


def test_change_after_asking_to_submit_still_changes(scripted):
    queue, posts, _ = scripted
    _replay_rohan(queue, "m15")
    queue.append(Understanding("deny", change_field="email"))
    r = say("m15", "the email is still wrong")
    assert "email address" in r.answer and posts == []


def test_refusing_a_required_field_explains_why_then_offers_cancel(scripted):
    queue, _, _ = scripted
    say("m16", "book a demo")
    queue.append(Understanding("deny"))                 # how the model read it in the real call
    r = say("m16", "I don't want to tell my name.")
    assert "your name is required for a demo request, so our team knows who they're meeting" in r.answer
    assert "you can say cancel" in r.answer
    queue.append(Understanding("skip"))
    r = say("m16", "I said I don't want to tell my full name.")
    assert r.answer.startswith("No problem. I can't set up the demo without your name.")
    assert demo_booking.current_state("m16") == ("collecting", "full_name")
    queue.append(Understanding("cancel"))
    assert "cancelled" in say("m16", "then cancel it").answer


def test_refusal_is_never_stored_as_the_name_when_the_model_is_down(scripted, monkeypatch):
    monkeypatch.setattr(demo_understanding, "understand", lambda *a, **kw: None)
    say("m17", "book a demo")
    r = say("m17", "I don't want to tell my name")
    assert "required" in r.answer and r.flow.slots["full_name"] == ""


def test_why_do_you_need_my_name_is_answered_without_the_model(scripted):
    queue, _, seen = scripted
    say("m18", "book a demo")
    r = say("m18", "Why do you need my name?")
    assert r.answer.startswith("We ask for your name so our team knows who they're meeting.")
    assert r.answer.endswith("What's your full name?") and seen == [] and not r.defer_to_rag


def test_statement_at_read_back_is_added_to_notes_not_submitted(scripted):
    queue, posts, _ = scripted
    _to_notes_step(queue, "m19")
    queue.append(Understanding("confirm"))
    say("m19", "yes please submit")                      # read-back, submit requested
    queue.append(Understanding("check"))
    r = say("m19", "We are running one academy in Delhi, around two hundred students.")
    assert posts == [] and "notes" in r.answer
    assert "two hundred students" in r.flow.slots["description"]
    queue.append(Understanding("confirm"))
    assert "has been submitted" in say("m19", "yes").answer and len(posts) == 1


def test_cut_off_turn_changes_nothing(scripted):
    queue, _, _ = scripted
    say("m20", "book a demo")
    queue.append(Understanding("answer", {"full_name": "Ravi"}))
    r = demo_booking.try_process("m20", "My name is Ravi", channel="voice", cancelled=lambda: True)
    assert r is None and demo_booking.current_state("m20") == ("collecting", "full_name")
