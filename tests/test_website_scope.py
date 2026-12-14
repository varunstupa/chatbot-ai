"""Website chat: search anchored to Stupa, and demo submit errors stay generic."""

import pytest

from app.services import demo_booking
from app.services.other_org_question import asks_about_other_org
from app.services.rag_pipeline import _website_search_query


def test_search_query_adds_stupa_when_missing():
    assert _website_search_query("iska ceo kon h") == "iska ceo kon h Stupa Sports Analytics"
    assert _website_search_query("Who is the CEO?") == "Who is the CEO? Stupa Sports Analytics"


def test_search_query_unchanged_when_stupa_named():
    assert _website_search_query("Who is the CEO of Stupa?") == "Who is the CEO of Stupa?"
    assert _website_search_query("STUPA ka ceo") == "STUPA ka ceo"


def test_submit_failed_reply_hides_server_error():
    text = demo_booking._SUBMIT_FAILED_REPLY
    assert "HTTP" not in text and "```" not in text and "error" not in text.lower()
    assert "yes" in text and "no" in text



@pytest.mark.parametrize(
    "q",
    [
        "Who is the CEO of SEE LiveSports?",
        "who is the ceo of MLTT",
        "founder of WTT?",
        "who is the president of ITTF",
        "MLTT ka ceo kon hai",
        "SEE LiveSports ke owner kaun hai",
    ],
)
def test_other_org_role_questions_blocked(q):
    assert asks_about_other_org(q)


@pytest.mark.parametrize(
    "q",
    [
        "iska ceo kon h",
        "who is the ceo",
        "Who is the CEO of Stupa?",
        "who is the CEO of Stupa Sports Analytics",
        "ceo of the company",
        "who is the founder of this company",
        "stupa ka ceo kaun hai",
        "aapka ceo kaun hai",
        "uska ceo kon h",
        "unka founder kaun hai",
        "us company ka ceo kaun hai",
        "who is the ceo of that company",
        "who is their ceo",
        "who is the tech director",
        "what products do you offer",
        "who is the head of marketing",
        "who is the director of Stupa",
        "who is the director of sales",
    ],
)
def test_stupa_questions_pass(q):
    assert not asks_about_other_org(q)
