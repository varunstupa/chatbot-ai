"""Abusive messages in the website chat: answered with a fixed line, without the model.

A small model does not reliably follow a "do not answer abuse" prompt rule, and answering
costs seconds of CPU. Whole words only (case-insensitive), so "Scunthorpe" or "class"
never match. English plus common Hindi/Hinglish words in Latin script.
"""

from __future__ import annotations

import re

_WORDS = (
    # English
    "fuck", "fucking", "fucker", "fucked", "motherfucker", "shit", "bullshit", "bitch",
    "bastard", "asshole", "dick", "cunt", "slut", "whore", "wanker", "retard",
    # Hindi / Hinglish (Latin script)
    "chutiya", "chutiye", "chutia", "madarchod", "maderchod", "behenchod", "bhenchod",
    "benchod", "bhosdike", "bhosdi", "bhosda", "gaand", "gandu", "randi", "harami",
    "haramkhor", "kamina", "kamine", "lavde", "lawde", "lauda", "lodu", "jhaatu",
    "mkc", "bkl",
    # Not "mc" / "bc": also ordinary abbreviations ("BC", "MC").
)
_ABUSE = re.compile(r"\b(?:" + "|".join(map(re.escape, _WORDS)) + r")\b", re.IGNORECASE)


def is_abusive(text: str) -> bool:
    """True when the message contains an abusive word."""
    return bool(_ABUSE.search(text or ""))
