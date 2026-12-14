"""Text demo flow: a new question at the confirm step leaves the flow instead of looping."""

from __future__ import annotations

import pytest

from app.services import demo_booking as db


@pytest.fixture
def confirming(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "_session_file", lambda sid: tmp_path / f"{sid}.json")
    s = db._Session()
    s.phase, s.step = "confirming", "confirm"
    s.slots.update(full_name="Ritesh", contact="9800000000", email="r@example.com", interest="Live Cast AI")
    db._save_session("s1", s)
    yield "s1"
    db._delete_session("s1")


def test_new_question_leaves_the_confirm_step(confirming):
    assert db.try_process(confirming, "describe stupa broadcast products") is None
    assert db._load_session(confirming) is None


@pytest.mark.parametrize("msg", ["yess", "hmm ok", "yes please submit it", "no thanks i changed"])
def test_short_or_yes_no_replies_stay_in_the_flow(confirming, msg):
    # Short, or starts like a yes/no answer: the summary is shown again (only an exact
    # "yes" submits).
    r = db.try_process(confirming, msg)
    assert r is not None
    assert "confirm" in r.answer.lower()
    assert db._load_session(confirming) is not None
