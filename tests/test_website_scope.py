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


def test_history_questions_only_sends_last_question():
    from langchain_core.messages import AIMessage, HumanMessage

    from app.config.settings import get_settings
    from app.services.rag_pipeline import _visible_history

    cfg = get_settings().stupa_chat
    old = (cfg.history_messages, cfg.history_questions_only)
    hist = [
        HumanMessage(content="Who is Mihir?"),
        AIMessage(content="Mihir works under Saurav Basotia."),
        HumanMessage(content="Who is Raunak Sen?"),
        AIMessage(content="Raunak Sen works under Saurav Basotia."),
    ]
    try:
        cfg.history_messages, cfg.history_questions_only = 1, True
        assert [m.content for m in _visible_history({"history": hist})] == ["Who is Raunak Sen?"]
        cfg.history_questions_only = False
        assert [m.content for m in _visible_history({"history": hist})] == [
            "Raunak Sen works under Saurav Basotia."
        ]
    finally:
        cfg.history_messages, cfg.history_questions_only = old


from app.services import person_question


@pytest.mark.parametrize(
    "q, expected",
    [
        ("Who is Riti Gulati?",
         "Riti Gulati is AVP Growth & Partnerships (Associate Vice President) at Stupa Sports Analytics."),
        ("Amit Kumar kaun hai",
         "Amit Kumar is Sr. Manager of Delivery & Customer Support at Stupa Sports Analytics."),
        ("who is parneet singh",
         "Parneet Singh is Backend Developer in the Backend team at Stupa Sports Analytics, "
         "working under Ayush Dangwal."),
        ("What is Mohit Anand's designation?",
         "Mohit Anand is Associate Software Engineer in the Backend team at Stupa Sports Analytics, "
         "working under Ayush Dangwal."),
        ("who is megha gambhir",
         "Megha Gambhir is the CEO (Chief Executive Officer) of Stupa Sports Analytics."),
        ("Snehil kon h",
         "Snehil is Software Engineer in the Backend team at Stupa Sports Analytics, "
         "working under Ayush Dangwal."),
    ],
)
def test_person_answer_from_directory(q, expected):
    person_question.reset_for_tests()
    assert person_question.person_answer(q) == expected


def test_every_directory_person_has_an_answer():
    person_question.reset_for_tests()
    people = person_question._directory().people
    assert len(people) >= 50
    for p in people.values():
        assert person_question.person_answer(f"Who is {p.name}?")


@pytest.mark.parametrize(
    "q",
    [
        "who is the ceo",
        "is Ayush Dangwal the tech director",
        "uske under kaun hai",
        "how big is the QA team",
    ],
)
def test_other_people_questions_go_to_model(q):
    person_question.reset_for_tests()
    assert person_question.person_answer(q) is None


@pytest.mark.parametrize(
    "q, expected",
    [
        ("Who works under Ayush?",
         "Five people work under Ayush Dangwal: Shaziya Akhtar (Backend Developer), Snehil "
         "(Software Engineer), Parneet Singh (Backend Developer), Aditya Verma (Sr. Software "
         "Engineer) and Mohit Anand (Associate Software Engineer)."),
        ("Riti Gulati kiske under hai",
         "Riti Gulati is AVP Growth & Partnerships (Associate Vice President) at Stupa Sports "
         "Analytics. The website does not say whom Riti Gulati reports to."),
        ("who is the manager of Parneet Singh",
         "Parneet Singh works under Ayush Dangwal (Team Lead (BE))."),
        ("Who works under Parneet Singh?",
         "The website does not list anyone working under Parneet Singh."),
        ("Who is in the Streaming team?",
         "The Streaming team is led by Mohit Gulia (Streaming Ops Lead). Members: Naushad Ali (Analyst)."),
        ("Delivery team ka lead kaun hai",
         "The Delivery & Customer Support team is led by Amit Kumar "
         "(Sr. Manager of Delivery & Customer Support)."),
    ],
)
def test_reporting_lines_from_directory(q, expected):
    person_question.reset_for_tests()
    assert person_question.person_answer(q) == expected


def test_shared_first_name_lists_everyone():
    person_question.reset_for_tests()
    who = person_question.person_answer("who is mohit")
    assert who.startswith("Three people named Mohit work at Stupa Sports Analytics:")
    for name in ("Mohit Anand", "Mohit Panchal", "Mohit Gulia"):
        assert name in who
    assert person_question.person_answer("who works under Mohit") == (
        "Which Mohit do you mean: Mohit Anand, Mohit Panchal or Mohit Gulia?"
    )
