"""Book-a-demo wizard for `/stupa-chat` (persisted per session_id).

Flow: intent "book a demo" → collect full name, contact, email, interest,
optional description → confirmation table → user replies **yes**.

On **yes**, POSTs to Stupa send-email (`demo_booking.send_email_url` in
`config.yaml`) with: fullName, contact, email, interests (array), description.
The API response body is shown in the chat on success.

Env: `DEMO_BOOKING_SEND_EMAIL_URL`, `DEMO_BOOKING_SEND_EMAIL_ENABLED` (0/false
to skip HTTP). Stdout: lines prefixed `[demo-booking]` on trigger and status.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from app.config.settings import get_settings
from app.utils.debug_console import debug_log

logger = logging.getLogger(__name__)

INTEREST_OPTIONS: tuple[str, ...] = (
    "Stupa Events AI",
    "Live Cast AI",
    "Value Added Services",
)

_INTENT = re.compile(
    r"\b(book|schedule|request)\b.*\bdemo\b|\bdemo\b.*\b(book|schedule)\b",
    re.IGNORECASE,
)
_EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CANCEL = re.compile(r"^\s*(cancel|stop|quit|exit)\s*$", re.IGNORECASE)
_YES = re.compile(r"^\s*(yes|y|confirm|ok|submit|sure)\s*\.?\s*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|n|abort)\s*\.?\s*$", re.IGNORECASE)
_SKIP = re.compile(r"^\s*(skip|none|n/?a|-)\s*\.?\s*$", re.IGNORECASE)
# At the confirm step, a reply that starts like an answer to "yes or no?" stays in the flow.
_CONFIRM_WORD = re.compile(r"^\s*(yes|yeah|yep|y|no|nope|n|ok|okay|sure|confirm|submit|cancel|abort)\b", re.IGNORECASE)
_NAME_LIKE = re.compile(r"^[A-Za-z][A-Za-z\s'.-]{1,120}$")


@dataclass
class DemoFlowPayload:
    """Serializable state for the frontend (buttons, progress)."""

    active: bool
    phase: str
    step: str | None
    interest_options: list[str] | None
    slots: dict[str, str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "phase": self.phase,
            "step": self.step,
            "interest_options": self.interest_options,
            "slots": dict(self.slots),
        }


@dataclass
class DemoTurnResult:
    answer: str
    flow: DemoFlowPayload
    # Voice only: the caller asked about Stupa mid-flow; answer from the website first,
    # then speak ``answer`` (the re-ask). The flow state is unchanged.
    defer_to_rag: bool = False


class _Session:
    __slots__ = ("phase", "step", "slots", "return_to_confirm", "skipped", "last_field", "submit_requested", "refused")

    def __init__(self) -> None:
        self.phase: str = "collecting"
        self.step: str = "full_name"
        # Voice only: after "change email" etc., go straight back to the read-back.
        self.return_to_confirm: bool = False
        # Voice only: optional fields the caller declined (not asked again).
        self.skipped: list[str] = []
        # Voice only: the field captured on the previous turn ("no, that's wrong" reopens it).
        self.last_field: str = ""
        # Voice only: the caller already asked to submit; after the read-back only a change
        # or an explicit cancel stops it ("thanks, that's all, bye" then submits).
        self.submit_requested: bool = False
        # Voice only: required fields the caller refused to give (one entry per refusal).
        self.refused: list[str] = []
        self.slots: dict[str, str] = {
            "full_name": "",
            "contact": "",
            "email": "",
            "interest": "",
            "description": "",
        }


_store: dict[str, _Session] = {}
_lock = Lock()


def _sessions_dir() -> Path:
    base = Path(get_settings().paths.upload_dir).resolve().parent
    root = base / "demo_sessions"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _session_file(sid: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9-]", "", sid)
    return _sessions_dir() / f"{safe}.json"


def _session_to_dict(s: _Session) -> dict[str, Any]:
    return {
        "phase": s.phase,
        "step": s.step,
        "slots": dict(s.slots),
        "return_to_confirm": s.return_to_confirm,
        "skipped": list(s.skipped),
        "last_field": s.last_field,
        "submit_requested": s.submit_requested,
        "refused": list(s.refused),
    }


def _session_from_dict(data: dict[str, Any]) -> _Session:
    s = _Session()
    s.phase = str(data.get("phase") or "collecting")
    s.step = str(data.get("step") or "full_name")
    s.return_to_confirm = bool(data.get("return_to_confirm"))
    skipped = data.get("skipped")
    s.skipped = [str(x) for x in skipped] if isinstance(skipped, list) else []
    s.last_field = str(data.get("last_field") or "")
    s.submit_requested = bool(data.get("submit_requested"))
    refused = data.get("refused")
    s.refused = [str(x) for x in refused] if isinstance(refused, list) else []
    slots = data.get("slots")
    if isinstance(slots, dict):
        for key in s.slots:
            s.slots[key] = str(slots.get(key) or "")
    return s


def _load_session(sid: str) -> _Session | None:
    with _lock:
        cached = _store.get(sid)
    if cached is not None:
        return cached
    path = _session_file(sid)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        sess = _session_from_dict(raw)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        logger.warning("demo_session_load_failed | sid=%s", sid[:12])
        return None
    with _lock:
        _store[sid] = sess
    logger.info("demo_session_restored | sid=%s step=%s", sid[:12], sess.step)
    return sess


def _save_session(sid: str, s: _Session) -> None:
    with _lock:
        _store[sid] = s
    path = _session_file(sid)
    path.write_text(
        json.dumps(_session_to_dict(s), ensure_ascii=False),
        encoding="utf-8",
    )


def _delete_session(sid: str) -> None:
    with _lock:
        _store.pop(sid, None)
    path = _session_file(sid)
    if path.is_file():
        path.unlink(missing_ok=True)


def _send_email_enabled() -> bool:
    v = (os.environ.get("DEMO_BOOKING_SEND_EMAIL_ENABLED") or "").strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    return get_settings().demo_booking.enabled


def _send_email_api_url() -> str:
    env_u = (os.environ.get("DEMO_BOOKING_SEND_EMAIL_URL") or "").strip()
    if env_u:
        return env_u
    return (get_settings().demo_booking.send_email_url or "").strip()


# Shown when the demo request could not be sent; the cause is logged, not shown.
_SUBMIT_FAILED_REPLY = (
    "Sorry, we couldn't submit your demo request right now. "
    "Reply **yes** to try again or **no** to cancel."
)


def _format_response_snippet(text: str, limit: int = 900) -> str:
    t = (text or "").strip()
    if not t:
        return "_(empty body)_"
    try:
        obj = json.loads(t)
        t = json.dumps(obj, ensure_ascii=False, indent=2)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    if len(t) > limit:
        return t[: limit - 3] + "..."
    return t


def _user_facing_booking_success(response_text: str) -> str:
    """Single friendly line for chat — no raw JSON."""
    fallback = (
        "Your demo request was submitted successfully. "
        "Our team will reach out soon."
    )
    t = (response_text or "").strip()
    if not t:
        return fallback
    try:
        obj = json.loads(t)
    except (json.JSONDecodeError, TypeError, ValueError):
        debug_log("demo booking success body (non-JSON)", t[:300])
        return fallback
    if not isinstance(obj, dict):
        return fallback
    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    if obj.get("success") is True:
        return fallback
    return fallback


def _post_stupa_send_email(api_url: str, body: dict[str, Any]) -> tuple[int, str]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Origin": "https://stupasports.ai",
            "Referer": "https://stupasports.ai/demo",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.getcode(), raw
    except urllib.error.HTTPError as e:
        err_body = ""
        if e.fp is not None:
            err_body = e.read().decode("utf-8", errors="replace")
        return e.code, err_body or (e.reason or str(e))


def _match_interest(text: str) -> str | None:
    t = text.strip().lower()
    if not t:
        return None
    if t == "1":
        return INTEREST_OPTIONS[0]
    if t == "2":
        return INTEREST_OPTIONS[1]
    if t == "3":
        return INTEREST_OPTIONS[2]
    for opt in INTEREST_OPTIONS:
        ol = opt.lower()
        if ol in t or t in ol:
            return opt
    return None


def _payload(session_id: str, s: _Session) -> DemoFlowPayload:
    _save_session(session_id, s)
    opts = list(INTEREST_OPTIONS) if s.step == "interest" else None
    return DemoFlowPayload(
        active=True,
        phase=s.phase,
        step=s.step if s.phase == "collecting" else None,
        interest_options=opts,
        slots=dict(s.slots),
    )


def _idle_payload() -> DemoFlowPayload:
    return DemoFlowPayload(
        active=False,
        phase="idle",
        step=None,
        interest_options=None,
        slots={},
    )


def _preview_markdown(s: _Session) -> str:
    d = s.slots
    desc = d.get("description") or "—"
    contact = d.get("contact") or "—"
    lines = [
        "## Demo booking — please confirm",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Full name | {d.get('full_name', '')} |",
        f"| Contact | {contact} |",
        f"| E-mail | {d.get('email', '')} |",
        f"| Interest | {d.get('interest', '')} |",
        f"| Description | {desc} |",
        "",
        "Reply **yes** to submit or **no** to cancel.",
    ]
    return "\n".join(lines)


def current_state(session_id: str) -> tuple[str, str] | None:
    """(phase, step) of an active demo flow for ``session_id``, or None."""
    sid = (session_id or "").strip()
    if not sid:
        return None
    s = _load_session(sid)
    return (s.phase, s.step) if s is not None else None


def try_process(
    session_id: str,
    message: str,
    *,
    channel: str = "text",
    cancelled: Callable[[], bool] | None = None,
) -> DemoTurnResult | None:
    """
    If this turn belongs to the demo flow, return the assistant reply + payload.
    Return None to let normal RAG handle the message.

    ``channel="voice"`` (browser voice assistant) uses spoken prompts, normalises spoken
    phone numbers and emails, supports corrections, and submits through
    ``voice.demo_submission`` (deduplicated). The text flow is unchanged.
    """
    sid = (session_id or "").strip()
    raw = (message or "").strip()
    if not sid or not raw:
        return None

    if channel == "voice":
        return _try_process_voice(sid, raw, cancelled)

    existing = _load_session(sid)

    debug_log(
        "demo try_process",
        f"sid={sid[:10]}…",
        f"msg={raw[:72]!r}",
        f"had_session={existing is not None}",
    )

    if _CANCEL.match(raw):
        if existing is None:
            return None
        _delete_session(sid)
        debug_log("demo cancel")
        return DemoTurnResult(
            "Demo booking cancelled. You can ask me anything else anytime.",
            _idle_payload(),
        )

    if existing is None:
        if not _INTENT.search(raw):
            wizard_reply = _YES.match(raw) or _NO.match(raw) or _SKIP.match(raw)
            if (
                _NAME_LIKE.match(raw)
                and not _EMAIL_OK.match(raw)
                and not wizard_reply
            ):
                logger.warning(
                    "demo_booking | no session for this message; "
                    "echo session_id from the 'book a demo' reply (JSON "
                    "session_id, header X-Session-Id, SSE session event, or "
                    "cookie). msg=%r",
                    raw[:80],
                )
            return None
        sess = _Session()
        debug_log("demo started", "step=full_name")
        return DemoTurnResult(
            "## Book a demo\n\nWhat is your **full name**?",
            _payload(sid, sess),
        )

    s = existing

    if s.phase == "confirming":
        if _YES.match(raw):
            fields_only = {
                "full_name": s.slots["full_name"],
                "contact": s.slots["contact"],
                "email": s.slots["email"],
                "interest": s.slots["interest"],
                "description": s.slots["description"],
            }
            api_url = _send_email_api_url()
            enabled = _send_email_enabled()

            if not enabled or not api_url:
                logger.info(
                    "demo_booking_send_email_skipped",
                    extra={"enabled": enabled, "has_url": bool(api_url)},
                )
                print(
                    "[demo-booking] send-email SKIPPED "
                    "(disabled or empty DEMO_BOOKING_SEND_EMAIL_URL)",
                    flush=True,
                )
                _delete_session(sid)
                done = DemoFlowPayload(
                    active=False,
                    phase="submitted",
                    step=None,
                    interest_options=None,
                    slots=fields_only,
                )
                return DemoTurnResult(
                    "## Thank you\n\n"
                    "Your demo details were saved in chat only: the send-email "
                    "integration is turned off or has no URL.",
                    done,
                )

            stupa_body: dict[str, Any] = {
                "fullName": s.slots["full_name"].strip(),
                "contact": (s.slots["contact"] or "").strip(),
                "email": s.slots["email"].strip(),
                "interests": [s.slots["interest"]] if s.slots.get("interest") else [],
                "description": (s.slots.get("description") or "").strip(),
            }

            print(f"[demo-booking] TRIGGER send-email → {api_url}", flush=True)
            logger.info("demo_booking_send_email_trigger", extra={"url": api_url})
            debug_log("demo send-email payload keys", list(stupa_body.keys()))

            try:
                status, response_text = _post_stupa_send_email(api_url, stupa_body)
            except (urllib.error.URLError, OSError) as e:
                logger.exception("demo_booking_send_email_network_failed")
                print(f"[demo-booking] send-email ERROR: {e!s}", flush=True)
                return DemoTurnResult(_SUBMIT_FAILED_REPLY, _payload(sid, s))

            print(f"[demo-booking] send-email response status={status}", flush=True)
            logger.info(
                "demo_booking_send_email_done",
                extra={"status": status, "body_len": len(response_text or "")},
            )

            if status >= 400:
                # Details go to the server log only, never to the visitor.
                logger.error(
                    "demo_booking_send_email_rejected | status=%s body=%s",
                    status,
                    _format_response_snippet(response_text, 400),
                )
                return DemoTurnResult(
                    _SUBMIT_FAILED_REPLY,
                    _payload(sid, s),
                )

            _delete_session(sid)
            debug_log("demo submitted ok", (response_text or "")[:400])
            user_line = _user_facing_booking_success(response_text)
            done = DemoFlowPayload(
                active=False,
                phase="submitted",
                step=None,
                interest_options=None,
                slots=fields_only,
            )
            return DemoTurnResult(
                f"## Thank you\n\n{user_line}",
                done,
            )
        if _NO.match(raw):
            _delete_session(sid)
            return DemoTurnResult(
                "Booking cancelled. Let me know if you need anything else.",
                _idle_payload(),
            )
        if len(raw.split()) >= 3 and not _CONFIRM_WORD.match(raw):
            # A new question ("describe stupa broadcast") instead of yes/no: leave the
            # demo request and answer it, so the visitor is not stuck in the confirm step.
            _delete_session(sid)
            debug_log("demo confirm → left for a new question")
            return None
        return DemoTurnResult(
            _preview_markdown(s)
            + "\n\nPlease reply **yes** to confirm or **no** to cancel.",
            _payload(sid, s),
        )

    # collecting
    step = s.step
    if step == "full_name":
        if len(raw) < 2:
            return DemoTurnResult(
                "Please enter your **full name**.",
                _payload(sid, s),
            )
        s.slots["full_name"] = raw
        s.step = "contact"
        return DemoTurnResult(
            "Thanks. What is your **contact** number? "
            "(Say **skip** if you prefer not to share.)",
            _payload(sid, s),
        )

    if step == "contact":
        if _SKIP.match(raw):
            s.slots["contact"] = ""
        else:
            s.slots["contact"] = raw
        s.step = "email"
        return DemoTurnResult(
            "Got it. What is your **e-mail** address?",
            _payload(sid, s),
        )

    if step == "email":
        if not _EMAIL_OK.match(raw):
            return DemoTurnResult(
                "That does not look like a valid e-mail. Please try again.",
                _payload(sid, s),
            )
        s.slots["email"] = raw
        s.step = "interest"
        opts = "\n".join(f"{i}. **{o}**" for i, o in enumerate(INTEREST_OPTIONS, 1))
        return DemoTurnResult(
            "## What are you interested in?\n\n"
            f"{opts}\n\nReply with the **name** or **number** (1–3).",
            _payload(sid, s),
        )

    if step == "interest":
        choice = _match_interest(raw)
        if not choice:
            return DemoTurnResult(
                "Please pick one: **Stupa Events AI**, "
                "**Live Cast AI**, or **Value Added Services** (or 1 / 2 / 3).",
                _payload(sid, s),
            )
        s.slots["interest"] = choice
        s.step = "description"
        return DemoTurnResult(
            "Almost done. Any **description** or notes? "
            "(Optional — say **skip** to leave blank.)",
            _payload(sid, s),
        )

    if step == "description":
        if _SKIP.match(raw):
            s.slots["description"] = ""
        else:
            s.slots["description"] = raw
        s.phase = "confirming"
        s.step = "confirm"
        debug_log("demo → preview confirm")
        return DemoTurnResult(
            _preview_markdown(s),
            _payload(sid, s),
        )

    debug_log("demo → RAG (not handled)")
    return None


# ---------------------------------------------------------------------------
# Voice channel (browser voice assistant). Separate from the text flow above so the
# text replies stay byte-for-byte unchanged; shares session storage and helpers.
# ---------------------------------------------------------------------------

_V_PUNCT = re.compile(r"[.,!?;:\"]+")
_V_INTENT = re.compile(
    r"\b(want|like|get|need|see|arrange|book|schedule|request|set up)\b.{0,25}\bdemo\b",
)
_V_YES = re.compile(
    r"^(yes|yeah|yep|yup|sure|correct|confirm|confirmed|ok|okay|go ahead|submit|"
    r"that's right|that is right|right|absolutely|please do)"
    r"( (please|it is|go ahead|submit( it)?|that's (right|correct)|do it|thanks|thank you))*$",
)
_V_NO = re.compile(r"^(no|nope|nah|don't|do not|not yet|wait|abort)( (thanks|thank you|please|wait))*$")
_V_CANCEL = re.compile(
    r"^(cancel|stop|quit|exit|never mind|nevermind|forget it)( (it|that|this|the demo|the request|please))*$",
)
_V_SKIP = re.compile(
    r"^(skip|none|nothing|no thanks|pass|rather not|i'd rather not|skip it|skip that|"
    r"no notes|nothing else|no thank you|not really)$",
)
_V_RESTART = re.compile(r"^(start (again|over)|restart)\b")
_V_REPEAT = re.compile(
    r"^(repeat|repeat that|say that again|can you repeat( that)?|pardon|come again|what was that)$",
)
_V_CHANGE = re.compile(
    r"\b(change|correct|fix|update|edit)\b.{0,20}?\b(name|phone|number|contact|e-?mail|mail|interest|"
    r"product|description|notes?)\b",
)
_V_CHANGE_FIELD = {
    "name": "full_name", "phone": "contact", "number": "contact", "contact": "contact",
    "email": "email", "e-mail": "email", "mail": "email", "interest": "interest",
    "product": "interest", "description": "description", "note": "description",
    "notes": "description",
}
# Open questions ("what is Live Cast AI?") asked mid-flow; rule-based fallback only.
_V_QUESTION = re.compile(r"^\s*(what|what's|how|why|which|who|where|when|tell me)\b", re.IGNORECASE)
_V_NAME_PREFIX = re.compile(r"^(my name is|my name's|this is|i am|i'm|it's|it is|name is)\s+", re.IGNORECASE)

_V_ASK = {
    "full_name": "What's your full name?",
    "contact": "What's the best phone number to reach you? You can also say skip.",
    "email": "What's your email address? You can spell it out.",
    "interest": "Which product are you interested in: Stupa Events AI, Live Cast AI, or Value Added Services?",
    "description": "Is there anything you'd like the team to know before the demo? Or say skip.",
}
_V_INTEREST_ALIASES: tuple[tuple[tuple[str, ...], int], ...] = (
    # Ordinals only: "one/two/three" are ambiguous ("the second one").
    (("first", "events", "event ai", "stupa events"), 0),
    (("second", "livecast", "live cast", "stupa cast", "cast ai", "broadcast", "streaming"), 1),
    (("third", "value added", "value-added", "services", "vas"), 2),
)
_V_NUMBER_ONLY = {"one": 0, "two": 1, "three": 2, "number one": 0, "number two": 1, "number three": 2,
                  "option one": 0, "option two": 1, "option three": 2}
_V_NEGATION = re.compile(r"\b(not|no|don't|dont|never|neither|nor)\b")


def _v_ctrl(raw: str) -> str:
    """Lower-case control text without punctuation ("Yes, please." -> "yes please")."""
    return " ".join(_V_PUNCT.sub(" ", raw).lower().split())


def _v_match_interest(raw: str) -> str | None:
    if _V_NEGATION.search(_v_ctrl(raw)):
        return None  # "not live cast": let the model / a re-ask handle it
    if _v_ctrl(raw) in _V_NUMBER_ONLY:
        return INTEREST_OPTIONS[_V_NUMBER_ONLY[_v_ctrl(raw)]]
    hit = _match_interest(_v_ctrl(raw))
    if hit:
        return hit
    c = f" {_v_ctrl(raw)} "
    for words, idx in _V_INTEREST_ALIASES:
        if any(f" {w} " in c or (" " in w and w in c) for w in words):
            return INTEREST_OPTIONS[idx]
    return None


def _v_preview(s: _Session) -> str:
    from app.services.voice.spoken_input import spell_digits, spell_email

    d = s.slots
    phone = spell_digits(d["contact"]) if d.get("contact") else "not given"
    notes = (d.get("description") or "none")[:200].rstrip(" .!")
    return (
        "Let me read that back. "
        f"Name: {d['full_name']}. "
        f"Phone: {phone}. "
        f"Email: {spell_email(d['email'])}. "
        f"Interest: {d['interest']}. "
        f"Notes: {notes}. "
        + (
            "I'll submit it now, unless you'd like to change something or cancel."
            if s.submit_requested
            else "Shall I submit this demo request? Say yes, or say change email, change phone, or cancel."
        )
    )


def _v_short_confirm(s: _Session, changed: list[str]) -> str:
    """After a correction: read back only what changed, not the whole request again."""
    from app.services.voice.spoken_input import spell_digits, spell_email

    parts = []
    for f in changed:
        v = s.slots.get(f, "")
        if f == "email":
            v = spell_email(v)
        elif f == "contact":
            v = spell_digits(v) if v else "not given"
        parts.append(f"your {_V_LABEL.get(f, f)} to {v.rstrip(' .!')}")
    if not parts:
        return _v_preview(s)
    return f"I've updated {' and '.join(parts)}. Shall I submit the demo request now?"


def _v_required_done(s: _Session) -> bool:
    return bool(s.slots["full_name"] and s.slots["email"] and s.slots["interest"])


def _v_reply(sid: str, s: _Session, text: str) -> DemoTurnResult:
    return DemoTurnResult(text, _payload(sid, s))


def _v_advance(sid: str, s: _Session, next_step: str, prefix: str) -> DemoTurnResult:
    if s.return_to_confirm and _v_required_done(s):
        s.return_to_confirm = False
        s.phase, s.step = "confirming", "confirm"
        return _v_reply(sid, s, f"{prefix} {_v_preview(s)}".strip())
    s.step = next_step
    return _v_reply(sid, s, f"{prefix} {_V_ASK[next_step]}".strip())


def _v_current_prompt(s: _Session) -> str:
    if s.phase == "confirming":
        return _v_preview(s)
    return _V_ASK.get(s.step, _V_ASK["full_name"])


def _v_submit(sid: str, s: _Session) -> DemoTurnResult:
    from app.services.voice import demo_submission
    from app.services.voice import store as voice_store

    body: dict[str, Any] = {
        "fullName": s.slots["full_name"].strip(),
        "contact": (s.slots["contact"] or "").strip(),
        "email": s.slots["email"].strip(),
        "interests": [s.slots["interest"]] if s.slots.get("interest") else [],
        "description": (s.slots.get("description") or "").strip(),
    }
    res = demo_submission.submit(
        sid,
        body,
        api_url=_send_email_api_url(),
        enabled=_send_email_enabled(),
        post=_post_stupa_send_email,
    )
    fields_only = dict(s.slots)
    done = DemoFlowPayload(active=False, phase="submitted", step=None, interest_options=None, slots=fields_only)

    if res.state == voice_store.SUCCEEDED:
        _delete_session(sid)
        return DemoTurnResult(
            "Your demo request has been submitted. The Stupa team will contact you by email. "
            "Is there anything else I can help with?",
            done,
        )
    if res.state == voice_store.SUBMITTING:
        return _v_reply(sid, s, "Your request is already being submitted. One moment, please.")
    if res.state == voice_store.UNKNOWN:
        _delete_session(sid)
        done.phase = "unknown"
        return DemoTurnResult(
            "I've recorded your request, but I couldn't confirm that it was delivered. "
            "The Stupa team will follow up, and you can also use the demo form on the Stupa website.",
            done,
        )
    if res.state == voice_store.SKIPPED:
        _delete_session(sid)
        done.phase = "skipped"
        return DemoTurnResult(
            "Thanks. I can't send demo requests from this call right now, "
            "so please use the demo form on the Stupa website.",
            done,
        )
    # FAILED (definite; nothing was delivered): keep the details so the caller can retry.
    return _v_reply(sid, s, "Sorry, I couldn't submit the request just now. Say yes to try again, or say cancel.")


def _try_process_voice(
    sid: str, raw: str, cancelled: Callable[[], bool] | None = None,
) -> DemoTurnResult | None:
    """``cancelled()`` turns True when the caller kept talking and this turn was cut off."""
    c = _v_ctrl(raw)
    existing = _load_session(sid)
    if existing is None:
        if not (_INTENT.search(raw) or _V_INTENT.search(c)):
            return None
        s = _Session()
        logger.info("demo_voice_started | sid=%s", sid[:12])
        return _v_reply(sid, s, f"Sure, let's set up a demo request. {_V_ASK['full_name']}")

    s = existing
    # Unambiguous control phrases need no model.
    if _V_CANCEL.match(c):
        return _v_cancel(sid)
    if _V_RESTART.match(c):
        s = _Session()
        return _v_reply(sid, s, f"Okay, let's start again. {_V_ASK['full_name']}")
    if _V_REPEAT.match(c):
        return _v_reply(sid, s, _v_current_prompt(s))
    if s.phase == "confirming" and _V_YES.match(c):
        return _v_submit(sid, s)

    from app.services.voice import demo_understanding

    # "Why do you need my name?" is about this form, not about Stupa: explain, then ask again.
    if s.phase == "collecting" and _V_WHY_NEED.search(raw):
        why = _V_WHY_REQUIRED.get(s.step, "so our team can follow up on your demo request")
        optional = " It's optional, so you can also say skip." if s.step in _V_OPTIONAL else ""
        return _v_reply(sid, s, f"We ask for your {_V_LABEL.get(s.step, 'details')} {why}.{optional} {_V_ASK[s.step]}")

    # Unambiguous replies skip the model (it costs seconds per turn on CPU): an open
    # "what/how/who..." question, or a reply that is nothing but the value asked for.
    if _V_QUESTION.match(raw) and not (s.phase == "collecting" and s.step in ("full_name", "description")):
        return DemoTurnResult(_v_current_prompt(s), _payload(sid, s), defer_to_rag=True)
    if s.phase == "collecting" and "?" not in raw:
        value = _v_fast_value(s.step, raw)
        if value:
            return _v_apply(sid, s, raw, demo_understanding.Understanding("answer", {s.step: value}))

    # Everything else: the model decides what the caller meant (answer / check / change ...).
    u = demo_understanding.understand(raw, ask=_v_current_prompt(s), collected=dict(s.slots))
    if cancelled is not None and cancelled():
        # The caller kept talking while the model was thinking: this was half a sentence.
        # Change nothing; the joined sentence comes as the next turn.
        logger.info("demo_voice_turn_discarded | sid=%s", sid[:12])
        return None
    if u is not None:
        return _v_apply(sid, s, raw, u)
    return _try_process_voice_rules(sid, s, raw, c)


# Words that make a "cancel" explicit (vs. a goodbye at the read-back).
_V_CANCEL_WORDS = re.compile(r"\b(cancel|stop|don't want|do not want|no longer|forget it|never mind)\b", re.IGNORECASE)

_V_LABEL = {
    "full_name": "name", "contact": "phone number", "email": "email address",
    "interest": "product interest", "description": "notes",
}
_V_ORDER = ("full_name", "contact", "email", "interest", "description")
_V_OPTIONAL = frozenset({"contact", "description"})
_V_PLAIN_NAME = re.compile(r"^[A-Za-z][A-Za-z'.-]*(\s+[A-Za-z][A-Za-z'.-]*){0,4}$")


_V_PHONE_FILLER = frozenset({
    "my", "phone", "mobile", "contact", "number", "is", "it's", "its", "it", "the", "plus",
    "double", "triple", "zero", "oh", "o", "one", "two", "three", "four", "five", "six",
    "seven", "eight", "nine",
})


def _v_fast_value(step: str, raw: str) -> str | None:
    """The value for ``step`` when the reply is nothing but that value (no model needed)."""
    from app.services.voice.spoken_input import normalize_email, normalize_phone

    if step == "email":
        e = normalize_email(raw)
        return e if _EMAIL_OK.match(e) else None
    if step == "contact":
        p = normalize_phone(raw)
        if not p.lstrip("+").isdigit():
            return None
        words = re.findall(r"[a-z']+", raw.lower())
        return p if all(w in _V_PHONE_FILLER for w in words) else None
    if step == "interest" and len(raw.split()) <= 6:
        return _v_match_interest(raw)
    return None


# The caller refuses to give a detail ("I don't want to tell my name").
_V_REFUSE = re.compile(
    r"\b(don't|dont|do not|won't|wont|will not|would rather not|rather not|prefer not|not comfortable|can't|cannot)\b"
    r".{0,25}\b(tell|share|give|say|provide|disclose)\b",
    re.IGNORECASE,
)
_V_WHY_REQUIRED = {
    "full_name": "so our team knows who they're meeting",
    "email": "so our team can send you the demo details",
    "interest": "so we can prepare the right demo for you",
    "contact": "so our team can call you if that's easier",
    "description": "so our team can tailor the demo to you",
}
_V_WHY_NEED = re.compile(
    r"\bwhy\b.{0,25}\b(need|want|ask|asking|require|collect)\b|\bwhat (do|will) you (need|do with)\b",
    re.IGNORECASE,
)


def _v_required_refusal(sid: str, s: _Session, field: str) -> DemoTurnResult:
    """A required detail was refused: explain why it is needed; the second time, offer to cancel."""
    label = _V_LABEL.get(field, field)
    s.refused.append(field)
    if s.refused.count(field) >= 2:
        return _v_reply(
            sid, s,
            f"No problem. I can't set up the demo without your {label}. "
            "You can share it, or I can cancel the demo request.",
        )
    why = _V_WHY_REQUIRED.get(field, "to set up the demo")
    return _v_reply(
        sid, s,
        f"I understand, but your {label} is required for a demo request, {why}. "
        f"{_V_ASK[field]} If you'd rather not share it, you can say cancel.",
    )


def _v_cancel(sid: str) -> DemoTurnResult:
    _delete_session(sid)
    return DemoTurnResult(
        "Okay, I've cancelled the demo request. What else can I help you with?",
        _idle_payload(),
    )


def _v_next(sid: str, s: _Session, prefix: str, changed: list[str] | None = None) -> DemoTurnResult:
    """Ask for whatever is still missing (any order); read back once everything is in."""
    if s.return_to_confirm and _v_required_done(s):
        # After a correction, confirm just the change (optional fields were offered already).
        s.return_to_confirm = False
        s.phase, s.step = "confirming", "confirm"
        text = _v_short_confirm(s, changed) if changed else _v_preview(s)
        return _v_reply(sid, s, f"{prefix} {text}".strip())
    for f in _V_ORDER:
        if s.slots[f]:
            continue
        if f in _V_OPTIONAL and f in s.skipped:
            continue
        s.phase, s.step = "collecting", f
        return _v_reply(sid, s, f"{prefix} {_V_ASK[f]}".strip())
    s.return_to_confirm = False
    s.phase, s.step = "confirming", "confirm"
    return _v_reply(sid, s, f"{prefix} {_v_preview(s)}".strip())


def _v_apply(sid: str, s: _Session, raw: str, u) -> DemoTurnResult:
    """Act on the model's reading of the utterance; code decides what to ask next."""
    ask = _v_current_prompt(s)
    step = s.step
    # "No, that's wrong" only refers to the value captured on the previous turn.
    just_captured, s.last_field = s.last_field, ""
    if u.intent == "cancel":
        explicit = _V_CANCEL_WORDS.search(raw)
        if s.phase == "confirming" and not explicit:
            # "Thanks, that's all, bye" at the read-back is a goodbye, not a cancel.
            if s.submit_requested:
                return _v_submit(sid, s)  # they asked to submit and heard the read-back
            return _v_reply(
                sid, s,
                "Before you go, shall I submit your demo request? Say yes to submit, or say cancel.",
            )
        if s.phase == "collecting" and not explicit:
            # "That's all" / "nothing else" at a question is not a cancel: skip an optional
            # question, re-ask a required one. Only explicit cancel words cancel.
            if step in _V_OPTIONAL:
                u = type(u)("skip")
            else:
                return _v_reply(sid, s, f"Okay. {ask}")
        else:
            return _v_cancel(sid)
    if u.intent == "question" and s.phase == "collecting" and step == "description" and "?" not in raw:
        # At the notes step a statement ("and we want live scoring") is the note itself.
        u = type(u)("answer", {"description": raw.strip()[:500]})
    if u.intent == "question":
        # voice_turn answers from the website, then speaks this re-ask.
        return DemoTurnResult(ask, _payload(sid, s), defer_to_rag=True)
    if (
        s.phase == "confirming"
        and u.intent in ("check", "answer")
        and not u.fields
        and len(raw.split()) >= 6
        and "?" not in raw
    ):
        # At the read-back, "We run an academy in Delhi with 200 students..." is more detail
        # for the team, not an OK to submit: add it to the notes and ask again.
        old = s.slots.get("description", "").strip()
        s.slots["description"] = f"{old} {raw.strip()}".strip()[:500]
        return _v_reply(sid, s, f"Got it. {_v_short_confirm(s, ['description'])}")
    if s.phase == "confirming" and s.submit_requested and u.intent in ("check", "skip"):
        # "Thanks" / "okay, that's it" after "I'll submit it now unless...": submit.
        return _v_submit(sid, s)
    if u.intent == "check":
        # The model's own short answer ("I'm Stupa's AI voice assistant..."), checked in
        # demo_understanding; the generic line is the fallback.
        return _v_reply(sid, s, f"{u.reply or 'Yes, I can hear you.'} {ask}")
    if u.intent == "confirm":
        if s.phase == "confirming":
            return _v_submit(sid, s)
        if _v_required_done(s):
            # "Yes, please submit" while only optional details are missing: skip them and read
            # back (never submit without the caller hearing the read-back first).
            s.submit_requested = True
            for f in _V_OPTIONAL:
                if not s.slots[f] and f not in s.skipped:
                    s.skipped.append(f)
            return _v_next(sid, s, "Sure.")
        return _v_reply(sid, s, f"Thanks. {ask}")
    if u.intent == "deny" and s.phase == "collecting" and just_captured and not u.change_field:
        # Right after "I have your email as ...": reopen that field.
        s.slots[just_captured] = ""
        s.phase, s.step = "collecting", just_captured
        return _v_reply(sid, s, f"Sorry about that. {_V_ASK[just_captured]}")
    if u.intent in ("deny", "change") and u.change_field and not u.fields:
        # "Actually my email is wrong": go straight to that field, then back to the read-back.
        s.return_to_confirm = True
        s.phase, s.step = "collecting", u.change_field
        return _v_reply(sid, s, f"Sure. {_V_ASK[u.change_field]}")
    if u.intent == "deny" and s.phase == "confirming":
        return _v_reply(
            sid, s,
            "No problem. What would you like to change: your name, phone, email, or interest? Or say cancel.",
        )
    if u.intent in ("skip", "deny") and s.phase == "collecting":
        if step in _V_OPTIONAL:
            s.slots[step] = ""
            if step not in s.skipped:
                s.skipped.append(step)
            return _v_next(sid, s, "No problem.")
        if u.intent == "skip" or _V_REFUSE.search(raw):
            return _v_required_refusal(sid, s, step)
        return _v_reply(sid, s, f"Okay. {ask}")
    if u.intent == "change" and not u.fields:
        if u.change_field:
            s.return_to_confirm = True
            s.phase, s.step = "collecting", u.change_field
            return _v_reply(sid, s, f"Sure. {_V_ASK[u.change_field]}")
        return _v_reply(sid, s, "Sure. What would you like to change: your name, phone, email, or interest?")

    fields = dict(u.fields)
    # A plain spoken name ("Priya Sharma") the model did not label: accept it for the name step only.
    if not fields and u.intent == "answer" and s.phase == "collecting":
        plain = _V_NAME_PREFIX.sub("", raw).strip(" .,!")
        if step == "full_name" and _V_PLAIN_NAME.match(plain) and "?" not in raw:
            fields["full_name"] = plain
        elif step == "description" and "?" not in raw:
            fields["description"] = raw.strip()[:500]
    if not fields:
        missing = u.rejected[0] if u.rejected else step
        label = _V_LABEL.get(missing, "answer")
        again = _V_ASK.get(missing, ask)
        return _v_reply(sid, s, f"Sorry, I didn't catch your {label} clearly. {again}")

    new_name = "full_name" in fields and fields["full_name"] != s.slots["full_name"]
    for k, v in fields.items():
        s.slots[k] = v
        if k in s.skipped:
            s.skipped.remove(k)
    ack = f"Thanks, {fields['full_name'].split()[0]}." if new_name else "Got it."
    if s.phase == "confirming":
        return _v_reply(sid, s, f"{ack} {_v_short_confirm(s, list(fields))}")
    # Emails and numbers are easy to mishear: spell them back right away.
    from app.services.voice.spoken_input import spell_digits, spell_email

    heard = []
    if "email" in fields:
        heard.append(f"I have your email as {spell_email(fields['email'])}")
    if fields.get("contact"):
        heard.append(f"I have your number as {spell_digits(fields['contact'])}")
    if heard and not s.return_to_confirm:  # a correction is confirmed by _v_short_confirm instead
        ack = f"{ack} {' and '.join(heard)}. If that's not right, just say so."
        s.last_field = "email" if "email" in fields else "contact"
    return _v_next(sid, s, ack, changed=list(fields))


def _try_process_voice_rules(sid: str, s: _Session, raw: str, c: str) -> DemoTurnResult | None:
    """Rule-based voice flow: used only when the model is unavailable."""
    from app.services.voice.spoken_input import normalize_email, normalize_phone

    if _V_QUESTION.match(raw) and not (s.phase == "collecting" and s.step in ("full_name", "description")):
        return DemoTurnResult(_v_current_prompt(s), _payload(sid, s), defer_to_rag=True)
    if s.phase == "collecting" and s.step not in _V_OPTIONAL and _V_REFUSE.search(raw):
        # "I don't want to tell my name" is a refusal, never the name itself.
        return _v_required_refusal(sid, s, s.step)
    change = _V_CHANGE.search(c)
    if change:
        field = _V_CHANGE_FIELD.get(change.group(2), "email")
        s.return_to_confirm = _v_required_done(s) or s.phase == "confirming"
        s.phase, s.step = "collecting", field
        return _v_reply(sid, s, f"Sure. {_V_ASK[field]}")

    if s.phase == "confirming":
        if _V_YES.match(c):
            return _v_submit(sid, s)
        if _V_NO.match(c):
            return _v_reply(
                sid, s,
                "No problem. Would you like to change something, like your email or phone, "
                "or cancel the request?",
            )
        return _v_reply(sid, s, f"Sorry, I didn't catch that. {_v_preview(s)}")

    step = s.step
    if step == "full_name":
        name = _V_NAME_PREFIX.sub("", raw).strip(" .,!?")
        if len(name) < 2:
            return _v_reply(sid, s, f"Sorry, I didn't catch that. {_V_ASK['full_name']}")
        s.slots["full_name"] = name
        return _v_advance(sid, s, "contact", "Thanks.")

    if step == "contact":
        if _V_SKIP.match(c):
            s.slots["contact"] = ""
            if "contact" not in s.skipped:
                s.skipped.append("contact")
        else:
            phone = normalize_phone(raw)
            if not phone.lstrip("+").isdigit():  # normalize_phone returns the raw text when it finds no number
                return _v_reply(
                    sid, s, "Sorry, I didn't get a phone number. Please say the digits, or say skip.",
                )
            s.slots["contact"] = phone
        return _v_advance(sid, s, "email", "Got it.")

    if step == "email":
        email = normalize_email(raw)
        if not _EMAIL_OK.match(email):
            return _v_reply(
                sid, s,
                "Sorry, that doesn't sound like a complete email address. Please say it again, "
                "for example john dot smith at gmail dot com.",
            )
        s.slots["email"] = email
        return _v_advance(sid, s, "interest", "Thanks.")

    if step == "interest":
        choice = _v_match_interest(raw)
        if not choice:
            return _v_reply(sid, s, f"Sorry, I didn't catch that. {_V_ASK['interest']}")
        s.slots["interest"] = choice
        return _v_advance(sid, s, "description", "Great.")

    if step == "description":
        s.slots["description"] = "" if _V_SKIP.match(c) else raw
        if _V_SKIP.match(c) and "description" not in s.skipped:
            s.skipped.append("description")
        s.return_to_confirm = False
        s.phase, s.step = "confirming", "confirm"
        return _v_reply(sid, s, _v_preview(s))

    return None


def reset_demo_state_for_tests() -> None:
    with _lock:
        _store.clear()
    root = _sessions_dir()
    for path in root.glob("*.json"):
        path.unlink(missing_ok=True)
