"""Understand one caller utterance during a voice demo request (local LLM, JSON out).

The model decides what the caller meant: an answer (and which details it contains, in
any order), a question about Stupa, a check like "are you getting my name?", a
correction, a confirmation, a refusal or a cancel. Code stays in charge of what
matters: every extracted value must be traceable to the words the caller actually said
(so the model cannot invent a name or an email), formats are validated, and the
request is submitted only after an explicit confirmation of the read-back.

``understand`` returns None when the model is unavailable or answers garbage; the
demo wizard then falls back to its rule-based flow.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from threading import Lock

from app.services.voice.spoken_input import extract_digits, normalize_email, normalize_phone
from app.utils.logger import get_logger

logger = get_logger(__name__)

INTENTS = frozenset({"answer", "skip", "question", "check", "confirm", "deny", "change", "cancel"})
FIELDS = ("full_name", "contact", "email", "interest", "description")
INTEREST_OPTIONS = ("Stupa Events AI", "Live Cast AI", "Value Added Services")

_EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_PROMPT = """You help fill a demo-request form during a VOICE call for Stupa (sports technology company).
Decide what the caller meant in their LAST utterance and extract only details they actually said.

Form fields:
- full_name: the caller's own name
- contact: phone number
- email: email address (spoken forms like "john dot smith at gmail dot com" are fine, copy as spoken)
- interest: exactly one of "Stupa Events AI", "Live Cast AI" (also called Stupa Cast), "Value Added Services"
- description: notes for the demo team

intent (choose one):
- "answer": the caller gives one or more form details
- "skip": the caller declines or refuses to give the detail that was asked, for ANY field
  ("skip", "I'd rather not", "I don't want to tell my name", "I won't share my email")
- "question": the caller asks about Stupa, its products, pricing, company or team
- "check": the caller asks if you heard/understood them, asks you to repeat, says hello, or anything else that is not a form detail
- "confirm": the caller agrees the details are correct / wants to submit
- "deny": the caller says the details are not correct or says no
- "change": the caller wants to change a detail already given (put the field in change_field)
- "cancel": the caller clearly wants to stop the demo request ("cancel it", "I don't want a demo anymore").
  "That's all", "nothing else", "no thanks" or "bye" after being asked for notes or phone is "skip", NOT "cancel".

Rules:
- A question is NEVER a name or any other field. "Are you getting my name?" is intent "check" with no fields.
- Only fill a field when the caller said its value in this utterance. Otherwise null. Never guess.
- Copy names exactly as spoken. Do not invent emails or numbers.
- Details about the caller's organisation or needs ("we run an academy in Delhi with 200 students",
  "we want live scoring") go in description, even when the assistant just read the details back.
- reply: ONLY for intent "check", one short friendly spoken sentence (max 20 words) that answers what the
  caller asked, e.g. "Yes, I can hear you clearly." or "I'm Stupa's AI voice assistant, here to help you
  book a demo." Never ask for details in reply and never claim a demo is booked. Otherwise null.

The assistant just asked: "{ask}"
Already collected: {collected}
Caller's last utterance: "{utterance}"

Reply with JSON only:
{{"intent": "...", "full_name": null, "contact": null, "email": null, "interest": null, "description": null, "change_field": null, "reply": null}}"""


@dataclass
class Understanding:
    intent: str
    fields: dict[str, str] = field(default_factory=dict)   # validated values only
    rejected: list[str] = field(default_factory=list)       # fields the model gave but code refused
    change_field: str | None = None
    reply: str | None = None   # model's short answer to a "check" (validated)


_REPLY_BLOCKED = re.compile(
    r"(@|https?://|www\.|\d{3,}|booked|scheduled|confirmed|submitted"
    r"|real|human|person|representative|employee|staff|not an? (ai|bot|robot|machine))",
    re.IGNORECASE,
)
# The caller asks whether they are talking to a machine: always the honest, fixed answer.
_ASKS_IF_BOT = re.compile(
    r"\b(bot|robot|ai|a\.i|machine|automated|computer|real person|human|recording|recorded)\b",
    re.IGNORECASE,
)
AI_DISCLOSURE = "I'm Stupa's AI voice assistant, here to help you with Stupa and demo requests."


def _safe_reply(text: object) -> str | None:
    """A short spoken sentence with no contact data, links, booking claims or human claims."""
    if not isinstance(text, str):
        return None
    t = " ".join(text.split())
    if not (3 <= len(t) <= 160) or len(t.split()) > 25 or _REPLY_BLOCKED.search(t) or "?" in t:
        return None
    return t if t[-1] in ".!" else t + "."


_llm = None
_llm_lock = Lock()


def _get_llm():
    global _llm
    with _llm_lock:
        if _llm is None:
            from langchain_ollama import ChatOllama

            from app.config.settings import get_settings

            s = get_settings()
            _llm = ChatOllama(
                base_url=s.llm.local_base_url,
                model=s.llm.local_model_name,
                temperature=0,
                keep_alive=s.llm.local_keep_alive,
                reasoning=False,
                format="json",
                num_predict=160,
                num_thread=s.llm.local_num_thread,
            )
        return _llm


def _compact(text: str) -> str:
    """Letters and digits only (any script, so a non-Latin name never compacts to "")."""
    return re.sub(r"[\W_]", "", (text or "").lower())


def _is_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def _said_name(value: str, utterance: str) -> bool:
    v = " ".join(value.split())
    if not (2 <= len(v) <= 80) or "?" in v or any(ch.isdigit() for ch in v) or not _compact(v):
        return False
    return _compact(v) in _compact(utterance)


def _said_email(email: str, utterance: str) -> bool:
    # Every letter/digit of the address must occur, in order, in what was said
    # ("priya dot sharma at gmail dot com" contains p-r-i-y-a-s-h-a-r-m-a-g-m-a-i-l-c-o-m).
    return _is_subsequence(_compact(email.replace("@", "").replace(".", "")), _compact(utterance))


def _said_phone(phone: str, utterance: str) -> bool:
    digits = phone.lstrip("+")
    spoken = extract_digits(utterance).lstrip("+")
    return 6 <= len(digits) <= 15 and digits in spoken


def _match_interest(value: str) -> str | None:
    v = _compact(value)
    for opt in INTEREST_OPTIONS:
        if _compact(opt) == v or _compact(opt) in v:
            return opt
    aliases = {"events": 0, "eventsai": 0, "livecast": 1, "stupacast": 1, "castai": 1, "broadcast": 1,
               "streaming": 1, "valueadded": 2, "vas": 2}
    for key, idx in aliases.items():
        if key in v:
            return INTEREST_OPTIONS[idx]
    return None


def validate(raw: dict, utterance: str) -> Understanding | None:
    """Turn the model's JSON into a checked ``Understanding`` (None = unusable)."""
    intent = str(raw.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        return None
    u = Understanding(intent=intent)
    cf = raw.get("change_field")
    if isinstance(cf, str):
        cf = {"phone": "contact", "name": "full_name", "notes": "description"}.get(cf, cf)
        u.change_field = cf if cf in FIELDS else None
    if intent == "check":
        # Never let the model answer "are you a bot?" itself: it may claim to be human.
        u.reply = AI_DISCLOSURE if _ASKS_IF_BOT.search(utterance) else _safe_reply(raw.get("reply"))
    # Questions and checks never carry form data, whatever the model put in the fields.
    if intent in ("question", "check", "cancel", "confirm", "deny", "skip"):
        return u

    def text(key: str) -> str:
        v = raw.get(key)
        return v.strip() if isinstance(v, str) else ""

    name = text("full_name")
    if name:
        clean = re.sub(r"^(my name is|this is|i am|i'm|it's)\s+", "", name, flags=re.I).strip(" .,!")
        if _said_name(clean, utterance):
            u.fields["full_name"] = clean
        else:
            u.rejected.append("full_name")

    email = text("email")
    if email:
        e = normalize_email(email)
        if not _EMAIL_OK.match(e):
            e = normalize_email(utterance)
        if _EMAIL_OK.match(e) and _said_email(e, utterance):
            u.fields["email"] = e
        else:
            u.rejected.append("email")

    phone = text("contact")
    if phone:
        p = normalize_phone(phone)
        if p.lstrip("+").isdigit() and _said_phone(p, utterance):
            u.fields["contact"] = p
        else:
            u.rejected.append("contact")

    interest = text("interest")
    if interest:
        opt = _match_interest(interest)
        if opt and (_match_interest(utterance) == opt or _compact(opt) in _compact(utterance)
                    or any(w in utterance.lower() for w in ("first", "second", "third", "one", "two", "three"))):
            u.fields["interest"] = opt
        elif opt:
            u.rejected.append("interest")

    desc = text("description")
    if desc and len(desc) >= 3:
        u.fields["description"] = desc[:500]
    return u


def understand(utterance: str, *, ask: str, collected: dict[str, str]) -> Understanding | None:
    """Ask the local model what the caller meant; None on any failure."""
    shown = {k: v for k, v in collected.items() if v} or "nothing yet"
    prompt = _PROMPT.format(
        ask=ask.replace('"', "'"),
        collected=json.dumps(shown, ensure_ascii=False) if isinstance(shown, dict) else shown,
        utterance=utterance.replace('"', "'"),
    )
    try:
        reply = _get_llm().invoke(prompt)
        raw = json.loads(getattr(reply, "content", "") or "")
    except Exception as e:  # noqa: BLE001 - fall back to the rule-based flow
        logger.warning("demo_understanding_failed | %s", type(e).__name__)
        return None
    if not isinstance(raw, dict):
        return None
    result = validate(raw, utterance)
    if result is None:
        logger.warning("demo_understanding_unusable | intent=%r", raw.get("intent"))
    else:
        logger.info(
            "demo_understanding | intent=%s fields=%s rejected=%s change=%s",
            result.intent, sorted(result.fields), result.rejected, result.change_field,
        )
    return result
