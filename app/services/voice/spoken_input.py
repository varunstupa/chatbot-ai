"""Normalise spoken answers for one demo-request field at a time.

Speech-to-text writes "john dot smith at gmail dot com" or "nine eight double seven";
the demo wizard needs ``john.smith@gmail.com`` and ``9877``. Each function handles
only its own field, so names and descriptions are never rewritten.
"""

from __future__ import annotations

import re

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "to": "2", "too": "2",
    "three": "3", "four": "4", "for": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9",
}
# In emails only unambiguous number words become digits ("to", "for", "oh" stay words).
_EMAIL_DIGIT_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
_REPEAT_WORDS = {"double": 2, "triple": 3}

_EMAIL_WORDS = [
    (r"\s*\bat the rate( of)?\b\s*", "@"),
    (r"\s*\bat\b\s*", "@"),
    (r"\s*\b(dot|period|point)\b\s*", "."),
    (r"\s*\bunderscore\b\s*", "_"),
    (r"\s*\b(dash|hyphen|minus)\b\s*", "-"),
    (r"\s*\bplus\b\s*", "+"),
]
_EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(text: str) -> str:
    """Best-effort email from speech; returns the input stripped when nothing fits."""
    raw = (text or "").strip()
    t = raw.lower().strip(" .,!?")
    t = re.sub(r"^(my )?(e-?mail|email address)( address)?( is)?\s*", "", t)
    t = re.sub(r"^it'?s\s+", "", t)
    if _EMAIL_OK.match(t.replace(" ", "")) and " at " not in f" {t} " and " dot " not in f" {t} ":
        return _tidy_email(t.replace(" ", ""))
    t = " ".join(_EMAIL_DIGIT_WORDS.get(w, w) for w in t.split())
    for pattern, repl in _EMAIL_WORDS:
        t = re.sub(pattern, repl, t)
    t = _tidy_email(t.replace(" ", ""))
    return t if _EMAIL_OK.match(t) else raw


def _tidy_email(t: str) -> str:
    t = t.strip(".")
    t = re.sub(r"\.+@", "@", t)        # "rohan.mata.@gmail.com" (a misheard trailing dot)
    t = re.sub(r"@\.+", "@", t)
    t = re.sub(r"\.{2,}", ".", t)
    return _fix_domain_dot(t)


_TLDS = ("com", "org", "net", "edu", "gov", "co", "in", "ai", "io", "uk", "us")


def _fix_domain_dot(email: str) -> str:
    """Speech-to-text sometimes drops the last dot: "rohan@outlookcom" -> "rohan@outlook.com"."""
    if email.count("@") != 1:
        return email
    local, domain = email.split("@")
    if "." in domain or not domain:
        return email
    for tld in sorted(_TLDS, key=len, reverse=True):
        if domain.endswith(tld) and len(domain) > len(tld) + 1:
            return f"{local}@{domain[: -len(tld)]}.{tld}"
    return email


def normalize_phone(text: str) -> str:
    """Digits (and a leading +) from speech; returns the input stripped when no digits."""
    raw = (text or "").strip()
    joined = extract_digits(raw)
    digits = joined.lstrip("+")
    return joined if 6 <= len(digits) <= 15 else raw


def extract_digits(text: str) -> str:
    """All spoken or written digits in ``text`` ("plus nine one double seven" -> "+9177")."""
    t = (text or "").strip().lower()
    t = re.sub(r"^(my )?(phone|mobile|contact)( number)?( is)?\s*", "", t)
    tokens = re.findall(r"\+|\d+|[a-z]+", t)
    out: list[str] = []
    repeat = 1
    for tok in tokens:
        if tok == "+" or tok == "plus":
            if not out:
                out.append("+")
            continue
        if tok in _REPEAT_WORDS:
            repeat = _REPEAT_WORDS[tok]
            continue
        digit = tok if tok.isdigit() else _DIGIT_WORDS.get(tok)
        if digit is None:
            repeat = 1
            continue
        out.append(digit * repeat if len(digit) == 1 else digit)
        repeat = 1
    return "".join(out)


def spell_email(email: str) -> str:
    """How to read an email back: local part letter by letter, domain as words."""
    if "@" not in email:
        return email
    local, domain = email.split("@", 1)
    sym = {".": "dot", "_": "underscore", "-": "dash", "+": "plus"}
    spelled = " ".join(sym.get(c, c) for c in local)
    domain_spoken = " dot ".join(domain.split("."))
    return f"{spelled}, at {domain_spoken}"


def spell_digits(number: str) -> str:
    """Read a phone number digit by digit."""
    return " ".join("plus" if c == "+" else c for c in number if c.isdigit() or c == "+")
