"""Website chat: questions about a role at another organisation get "I don't know".

The website quotes customers and partners ("<name> - CEO, SEE LiveSports"), so the model
would answer "Who is the CEO of MLTT?" from that quote. The website chat answers only
about Stupa, so such questions are stopped before the model.

Matches "<role> of/at <name>" and Hinglish "<name> ka/ki/ke <role>", unless the name is
Stupa or a word that means Stupa here ("iska", "your company", ...).
"""

from __future__ import annotations

import re

# Company-level roles only: "head of marketing" or "director of sales" names a Stupa team.
_ROLE = (
    r"(?:ceo|coo|cto|cfo|cmo|md|founders?|co-?founders?|owners?|chairman|chairperson|"
    r"president|chief executive|managing director)"
)
# Words after "of"/"at" (or before "ka") that still mean Stupa.
_SELF = (
    r"(?:stupa\w*|the company|this company|that company|your company|ur company|"
    r"our company|the firm|your firm|this firm|you|u|it|its|this|that|they|them|their|"
    r"we|our|here|iska|iski|iske|uska|uski|uske|inka|inki|inke|unka|unki|unke|"
    r"aapka|aapki|aapke|apka|apki|apke|tumhara|tumhari|tumhare|yeh|ye|woh|vo|"
    r"is company|us company|company)"
)
_OF_ORG = re.compile(
    rf"\b{_ROLE}\s+(?:of|at|for)\s+(?!{_SELF}\b)(?:the\s+)?([a-z0-9][\w.&'-]*)",
    re.IGNORECASE,
)
_ORG_KA = re.compile(
    rf"\b([a-z0-9][\w.&'-]*)\s+(?:ka|ki|ke)\s+{_ROLE}\b",
    re.IGNORECASE,
)
_SELF_WORD = re.compile(rf"^{_SELF}$", re.IGNORECASE)


def asks_about_other_org(text: str) -> bool:
    """True when the message asks who holds a role at an organisation other than Stupa."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t:
        return False
    m = _OF_ORG.search(t)
    if m:
        return True
    m = _ORG_KA.search(t)
    return bool(m and not _SELF_WORD.match(m.group(1)))
