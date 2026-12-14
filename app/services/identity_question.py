"""'Who are you?' in the website chat: answered with a fixed line, without the model.

Only when the whole message is the question (so "who are you working with at Stupa"
still goes to the model). English plus common Hindi/Hinglish forms in Latin script.
"""

from __future__ import annotations

import re

_FORMS = (
    r"who (are|r) (you|u)",
    r"what (are|r) (you|u)",
    r"who is this",
    r"(what is|what's|whats) (your|ur) name",
    r"(your|ur) name",
    r"tell me about (yourself|you)",
    r"introduce (yourself|urself)",
    r"are (you|u) (a |an )?(bot|robot|chatbot|human|ai|person|real person|real)",
    r"(tum|aap|ap) (kaun|kon|koun) (ho|hai|hain)",
    r"(kaun|kon) (ho|hai) (tum|aap)",
    r"(tumhara|aapka|apka|tera) (naam|name) (kya|kia) (hai|h)",
)
_IDENTITY = re.compile(
    r"^(?:(?:hi|hello|hey|hii|ok|okay)\s+)?(?:" + "|".join(_FORMS) + r")(?:\s+(?:please|pls|bro|yaar))?$",
    re.IGNORECASE,
)


def is_identity_question(text: str) -> bool:
    """True when the message only asks who or what the assistant is."""
    t = re.sub(r"[^\w\s']", " ", (text or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    return bool(_IDENTITY.match(t))
