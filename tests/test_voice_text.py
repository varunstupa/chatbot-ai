"""Pure voice helpers: speech chunking/cleanup, utterance assembly, spoken input, tokens."""

from __future__ import annotations

import pytest

from app.services.voice import session_tokens
from app.services.voice.spoken_input import normalize_email, normalize_phone, spell_digits, spell_email
from app.services.voice.text_for_speech import SpeechChunker, clean_for_speech
from app.services.voice.utterance import UtteranceAssembler


# ------------------------------------------------------------------ speech output

def _chunks(tokens: list[str], **kw) -> list[str]:
    c = SpeechChunker(**kw)
    out: list[str] = []
    for t in tokens:
        out += c.feed(t)
    return out + c.flush()


def test_markdown_urls_and_citations_are_not_spoken():
    text = "## Stupa\n\n**Stupa** builds [tournament software](https://stupasports.ai/x) [1]. See www.stupasports.ai."
    assert clean_for_speech(text) == "Stupa Stupa builds tournament software. See the Stupa website."


def test_markup_split_across_tokens_is_cleaned():
    tokens = ["**Stu", "pa** is", " great. ", "[Vis", "it](https://", "x.y/z) us."]
    assert _chunks(tokens) == ["Stupa is great.", "Visit us."]


def test_abbreviations_and_decimals_do_not_end_a_sentence():
    out = _chunks(["It supports e.g. table tennis and v2.5 scoring. Next sentence."])
    assert out == ["It supports e.g. table tennis and v2.5 scoring.", "Next sentence."]


def test_first_chunk_breaks_early_at_a_comma():
    out = _chunks(["Stupa helps federations run tournaments, schedule matches and stream them live"],
                  first_chunk_min_chars=30)
    assert out[0] == "Stupa helps federations run tournaments,"


def test_long_text_without_punctuation_is_bounded():
    out = _chunks(["word " * 100], max_chars=60)
    assert all(len(c) <= 60 for c in out)
    assert " ".join(out).split() == ["word"] * 100


def test_list_items_become_separate_chunks():
    assert _chunks(["- Events AI\n- Live Cast AI\n"]) == ["Events AI", "Live Cast AI"]


def test_reasoning_tags_are_dropped():
    assert clean_for_speech("<think>internal</think>Hello.") == "Hello."


def test_trailing_buffer_is_flushed():
    c = SpeechChunker()
    assert c.feed("No full stop") == []
    assert c.flush() == ["No full stop"]


# ------------------------------------------------------------------ utterance assembly

def test_several_final_segments_form_one_turn():
    a = UtteranceAssembler()
    assert a.on_transcript("What is", is_final=False, speech_final=False).caption == "What is"
    assert a.on_transcript("What is Stupa", is_final=True, speech_final=False).utterance is None
    out = a.on_transcript("and who uses it?", is_final=True, speech_final=True)
    assert out.utterance == "What is Stupa and who uses it?"


def test_duplicate_endpoint_does_not_commit_twice():
    a = UtteranceAssembler()
    assert a.on_transcript("Hello", is_final=True, speech_final=True).utterance == "Hello"
    assert a.on_utterance_end() is None


def test_utterance_end_is_the_fallback_endpoint():
    a = UtteranceAssembler()
    a.on_transcript("book a demo", is_final=True, speech_final=False)
    assert a.on_utterance_end() == "book a demo"


def test_utterance_end_waits_for_pending_interim_words():
    a = UtteranceAssembler()
    a.on_transcript("book a", is_final=True, speech_final=False)
    a.on_transcript("demo please", is_final=False, speech_final=False)
    assert a.on_utterance_end() is None
    assert a.on_transcript("demo please", is_final=True, speech_final=True).utterance == "book a demo please"


def test_empty_and_over_long_utterances():
    a = UtteranceAssembler(max_chars=50)
    assert a.on_transcript("", is_final=True, speech_final=True).utterance is None
    out = a.on_transcript("x" * 80, is_final=True, speech_final=False)
    assert out.utterance is not None and len(out.utterance) == 50


# ------------------------------------------------------------------ spoken input

@pytest.mark.parametrize("spoken,expected", [
    ("john dot smith at gmail dot com", "john.smith@gmail.com"),
    ("John.Smith@Gmail.com.", "john.smith@gmail.com"),
    ("my email is priya underscore k at stupa sports dot ai", "priya_k@stupasports.ai"),
    ("j o h n at yahoo dot co dot in", "john@yahoo.co.in"),
    ("info at the rate stupa dot com", "info@stupa.com"),
    ("sam one two three at outlook dot com", "sam123@outlook.com"),
    ("not an email", "not an email"),
])
def test_normalize_email(spoken, expected):
    assert normalize_email(spoken) == expected


@pytest.mark.parametrize("spoken,expected", [
    ("nine eight seven six five four three two one zero", "9876543210"),
    ("plus nine one nine eight double seven six five four three two", "+91987765432"),
    ("98765 43210", "9876543210"),
    ("oh two two triple four five six", "0224445 6".replace(" ", "")),
    ("I don't know", "I don't know"),
])
def test_normalize_phone(spoken, expected):
    assert normalize_phone(spoken) == expected


def test_read_back_helpers():
    assert spell_email("jo.k@gmail.com") == "j o dot k, at gmail dot com"
    assert spell_digits("+9198") == "plus 9 1 9 8"


# ------------------------------------------------------------------ call tokens

KEY = "k" * 32


@pytest.fixture(autouse=True)
def _fresh_tokens():
    session_tokens.reset_for_tests()
    yield
    session_tokens.reset_for_tests()


def test_token_round_trip_and_single_use():
    tok = session_tokens.issue("voice-abc", KEY, 60)
    assert session_tokens.redeem(tok, KEY) == "voice-abc"
    with pytest.raises(session_tokens.TokenError, match="already used"):
        session_tokens.redeem(tok, KEY)


def test_forged_and_expired_tokens_are_rejected():
    tok = session_tokens.issue("voice-abc", KEY, 60)
    with pytest.raises(session_tokens.TokenError):
        session_tokens.redeem(tok, "x" * 32)
    body, sig = tok.split(".")
    with pytest.raises(session_tokens.TokenError):
        session_tokens.redeem(body + "A." + sig, KEY)
    old = session_tokens.issue("voice-abc", KEY, 10, now=1000.0)
    with pytest.raises(session_tokens.TokenError, match="expired"):
        session_tokens.redeem(old, KEY, now=2000.0)
    with pytest.raises(session_tokens.TokenError):
        session_tokens.redeem("garbage", KEY)


@pytest.mark.parametrize("spoken,expected", [
    ("rohan.m@outlookcom", "rohan.m@outlook.com"),
    ("priya at gmailcom", "priya@gmail.com"),
    ("a at b dot co dot in", "a@b.co.in"),
])
def test_dropped_domain_dot_is_restored(spoken, expected):
    assert normalize_email(spoken) == expected
