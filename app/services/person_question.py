"""Website chat: questions about Stupa people answered from the team directory, without the model.

The 2b model mixes up names in people answers: it adds a manager it makes up ("Amit Kumar
works under Raunak Sen"), drops or adds team members and lists the wrong team (2026-12-14
test, one session: 55/78 reporting-line answers right). For these questions the directory
(docs/website/stupa-team.md) gives the answer:

- who is X / X kaun hai / X's designation
- who works under X / X ke under kaun hai
- whom does X work under / X kiske under hai / X ka manager kaun hai
- who is in the T team / T team mein kaun hai
- who leads T / T ka lead kaun hai

Only whole messages of these forms match; anything else ("uske under kaun hai", "how big
is the QA team") still goes to the model.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from app.services.website_docs import DOCS_DIR

TEAM_FILE = "stupa-team.md"
STUPA = "Stupa Sports Analytics"


@dataclass
class Person:
    name: str
    designation: str  # "QA Intern", "Team Lead (BE)", "CEO (Chief Executive Officer)"
    manager: str | None = None
    team: str | None = None
    advisor_note: str | None = None  # external advisors only


@dataclass
class Directory:
    people: dict[str, Person] = field(default_factory=dict)  # lower-case name -> Person
    # Lower-case first name -> full key, only when one person has that first name
    # ("ayush" -> "ayush dangwal"; no "mohit", three people are called Mohit).
    first_names: dict[str, str] = field(default_factory=dict)
    # First names several people share ("mohit" -> three keys): the answer lists them.
    shared_first_names: dict[str, list[str]] = field(default_factory=dict)
    teams: dict[str, list[str]] = field(default_factory=dict)  # team -> names, lead first
    leads: dict[str, str] = field(default_factory=dict)  # team -> lead name

    def reports(self, name: str) -> list[Person]:
        return [p for p in self.people.values() if p.manager == name]


# Other words people use for a team (lower case).
_TEAM_ALIASES = {
    "Backend": ("backend", "back end", "be"),
    "Frontend": ("frontend", "front end", "fe"),
    "QA": ("qa", "quality assurance", "testing", "qa and testing"),
    "Growth & Partnerships": ("growth & partnerships", "growth and partnerships", "growth", "partnerships"),
    "AI ML": ("ai ml", "ai/ml", "ai-ml", "ml", "machine learning", "ai & ml", "ai and ml"),
    "AI Product": ("ai product",),
    "Delivery & Customer Support": (
        "delivery & customer support", "delivery and customer support", "delivery",
        "customer support", "support",
    ),
    "Product & Design": ("product & design", "product and design", "design", "ui/ux", "ui ux"),
    "Media": ("media", "creative media"),
    "Streaming": ("streaming", "streaming ops"),
}

_lock = threading.Lock()
_cache: Directory | None = None


def _load(path: Path) -> Directory:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return Directory()
    d = Directory()
    for m in re.finditer(r"^- What is (.+?)'s? designation\? (.+)$", text, re.M):
        name, rest = m.group(1).strip(), m.group(2).strip()
        rest = re.sub(rf"^{re.escape(name)} is ", "", rest).rstrip(".")
        manager = None
        mm = re.match(r"(.+), working under (.+)$", rest)
        if mm:
            rest, manager = mm.group(1), mm.group(2).strip()
        team = None
        tm = re.match(r"(.+) in the (.+) team$", rest)
        if tm:
            rest, team = tm.group(1), tm.group(2)
        d.people[name.lower()] = Person(name, rest.strip(), manager, team)
    for m in re.finditer(r"^- (.+?) – Designation: (.+?) of Stupa", text, re.M):  # leadership
        name = m.group(1).strip()
        d.people.setdefault(name.lower(), Person(name, m.group(2).strip()))
    for m in re.finditer(r"^## (.+?) team \(lead: (.+?)\)$", text, re.M):
        team, lead = m.group(1).strip(), m.group(2).strip()
        d.leads[team] = lead
        p = d.people.get(lead.lower())
        if p and not p.team:
            p.team = team
    firsts: dict[str, list[str]] = {}
    for key in d.people:
        firsts.setdefault(key.split()[0], []).append(key)
    d.first_names = {f: keys[0] for f, keys in firsts.items() if len(keys) == 1 and f not in d.people}
    d.shared_first_names = {f: keys for f, keys in firsts.items() if len(keys) > 1}
    for team, lead in d.leads.items():
        members = [p.name for p in d.people.values() if p.team == team and p.name != lead]
        d.teams[team] = [lead, *members]
    advisors = re.search(r"^## Key Sports & Tech Advisors.*?(?=^## )", text, re.M | re.S)
    if advisors:
        for m in re.finditer(r"^- (.+?) – (.+)$", advisors.group(0), re.M):
            name = m.group(1).strip()
            note = re.sub(r"^Advisor\.\s*", "", m.group(2).strip())
            d.people.setdefault(name.lower(), Person(name, "Advisor", advisor_note=note))
    return d


def _directory() -> Directory:
    global _cache
    with _lock:
        if _cache is None:
            _cache = _load(DOCS_DIR / TEAM_FILE)
        return _cache


def reset_for_tests(path: Path | None = None) -> None:
    global _cache
    with _lock:
        _cache = _load(path) if path else None


# ---------------------------------------------------------------- answers


def _role(p: Person) -> str:
    if p.designation == "Founder's Office":
        return "works in the Founder's Office"
    if p.designation.startswith(("CEO", "COO", "Tech Director")):
        return f"is the {p.designation}"
    return f"is {p.designation}"


def _who_is(d: Directory, p: Person) -> str:
    if p.advisor_note:
        return f"{p.name} is an external advisor to {STUPA}, not an employee. {p.advisor_note}"
    if p.designation.startswith(("CEO", "COO", "Tech Director")):
        return f"{p.name} {_role(p)} of {STUPA}."
    team = f" in the {p.team} team" if p.team and p.manager else ""
    under = f", working under {p.manager}" if p.manager else ""
    return f"{p.name} {_role(p)}{team} at {STUPA}{under}."


def _with_role(p: Person) -> str:
    return f"{p.name} ({p.designation})"


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


_COUNT = {1: "One person", 2: "Two people", 3: "Three people", 4: "Four people", 5: "Five people",
          6: "Six people", 7: "Seven people", 8: "Eight people"}


def _works_under(d: Directory, p: Person) -> str:
    if p.advisor_note:
        return f"{p.name} is an external advisor, not an employee; no one works under {p.name}."
    reps = d.reports(p.name)
    if not reps:
        return f"The website does not list anyone working under {p.name}."
    n = _COUNT.get(len(reps), f"{len(reps)} people")
    verb = "works" if len(reps) == 1 else "work"
    return f"{n} {verb} under {p.name}: {_join([_with_role(r) for r in reps])}."


def _manager(d: Directory, p: Person) -> str:
    if p.advisor_note:
        return f"{p.name} is an external advisor to {STUPA}, not an employee, and does not work under anyone there."
    if not p.manager:
        return f"{_who_is(d, p)} The website does not say whom {p.name} reports to."
    m = d.people.get(p.manager.lower())
    boss = _with_role(m) if m else p.manager
    return f"{p.name} works under {boss}."


def _team_members(d: Directory, team: str) -> str:
    names = d.teams.get(team) or []
    if not names:
        return None  # type: ignore[return-value]
    lead = d.people.get(names[0].lower())
    others = [d.people[n.lower()] for n in names[1:] if n.lower() in d.people]
    head = f"The {team} team is led by {_with_role(lead) if lead else names[0]}"
    if not others:
        return head + "."
    return f"{head}. Members: {_join([_with_role(o) for o in others])}."


def _team_lead(d: Directory, team: str) -> str | None:
    lead = d.leads.get(team)
    if not lead:
        return None
    p = d.people.get(lead.lower())
    return f"The {team} team is led by {_with_role(p) if p else lead}."


# ---------------------------------------------------------------- matching

_IS = r"(?:hai|he|h|hain|ho)"
_WHO = r"(?:kaun|kon|koun)"
_KAAM = r"(?:kaam|kam|work) (?:karta|karti|karte|krta|krti|krte) " + _IS

_PERSON_FORMS: dict[str, tuple[str, ...]] = {
    "who": (
        r"(?:who|who's|whos) (?:is|was) {p}",
        r"who {p}",
        r"(?:tell me|tell) (?:about|abt) {p}",
        r"(?:what is|what's|whats) {p}(?:'s|s)? (?:designation|role|position|title|job)",
        r"(?:what does|what do) {p} do",
        r"{p}(?:'s|s)? (?:designation|role|position|title)",
        rf"{{p}} {_WHO} {_IS}",
        rf"{_WHO} {_IS} {{p}}",
        rf"{{p}} (?:ki|ka) (?:designation|role|post|position) (?:kya|kia) {_IS}",
        rf"{{p}} (?:kya|kia) (?:karta|karti|krta|krti|karte|krte) {_IS}",
        r"{p} (?:ke|ki) (?:bare|baare) (?:me|mein|mai|main) (?:batao|bataiye|btao|bta|bata do)",
    ),
    "under": (
        r"who (?:all )?(?:works|work|is working|are working) (?:under|for|with) {p}",
        r"who (?:all )?(?:reports|report|is reporting|are reporting) to {p}",
        r"who (?:all )?(?:is|are) under {p}",
        r"whom does {p} (?:manage|lead)",
        r"who does {p} (?:manage|lead)",
        r"(?:who is|who are|who's) (?:in|on) {p}(?:'s|s) team",
        r"{p}(?:'s|s) (?:team|reports|direct reports|team members)",
        r"(?:list|name) (?:the )?(?:people|members|employees) (?:under|reporting to|working under) {p}",
        rf"{{p}} (?:ke|ki) (?:under|neeche|niche|team) (?:me |mein |mai |main )?{_WHO} (?:{_WHO} )?(?:{_KAAM}|{_IS})",
        rf"{{p}} (?:ke|ki) (?:under|neeche|niche) (?:me |mein |mai |main )?(?:kitne log|kaun log|kon log) {_IS}",
    ),
    "manager": (
        r"(?:who|whom) does {p} (?:work under|work for|report to|reports to)",
        r"(?:who|whom) {p} (?:works under|reports to)",
        r"{p} (?:works|work|reports|report) (?:under|to) (?:whom|who)",
        r"(?:who is|who's|whos) {p}(?:'s|s) (?:manager|boss|lead|team lead|reporting manager|senior|head)",
        r"(?:who is|who's|whos) (?:the )?(?:manager|boss|lead|team lead|reporting manager|head) of {p}",
        r"{p} (?:is under|works under|reports to) (?:whom|who)",
        rf"{{p}} (?:kiske|kis ke|kiske) (?:under|neeche|niche) (?:{_KAAM}|{_IS})",
        rf"{{p}} (?:ka|ki|ke) (?:manager|boss|lead|team lead|senior|head) {_WHO} {_IS}",
        rf"{{p}} (?:kisko|kis ko) (?:report|reports) (?:karta|karti|karte|krta|krti|krte) {_IS}",
    ),
}

_TEAM_FORMS: dict[str, tuple[str, ...]] = {
    "members": (
        r"(?:who|who all) (?:is|are) (?:in|on|part of) (?:the )?{t}(?: team)?",
        r"(?:who|who all) (?:works|work) (?:in|on) (?:the )?{t}(?: team)?",
        r"(?:members|people|employees) (?:of|in) (?:the )?{t}(?: team)?",
        r"(?:list|name|show) (?:the )?(?:members of |people in )?(?:the )?{t} team(?: members)?",
        r"(?:the )?{t} team members",
        r"(?:the )?{t} team",
        rf"{{t}}(?: team)? (?:me|mein|mai|main) {_WHO} (?:{_WHO} )?{_IS}",
        rf"{{t}}(?: team)? (?:me|mein|mai|main) (?:kaun log|kon log|kitne log) {_IS}",
    ),
    "lead": (
        r"(?:who|who is|who's) (?:leads|heads|manages|runs|the head of|the lead of|the lead for|leading|heading) (?:the )?{t}(?: team)?",
        r"(?:who is|who's|whos) (?:the )?{t}(?: team)? (?:lead|head|manager|team lead)",
        r"(?:who is|who's|whos) (?:the )?(?:lead|head|manager|team lead) (?:of|for) (?:the )?{t}(?: team)?",
        rf"{{t}}(?: team)? (?:ka|ki|ke) (?:lead|head|manager|team lead) {_WHO} {_IS}",
        rf"{{t}}(?: team)? (?:ko )?{_WHO} (?:lead|head|manage) (?:karta|karti|krta|krti) {_IS}",
    ),
}

_LEAD_IN = r"(?:(?:hi|hello|hey|ok|okay|and|aur|acha|accha|achha|so|tell me|please)\s+)?"
_TAIL = r"(?:\s+(?:please|pls|plz|at stupa|in stupa|stupa me|stupa mein|stupa main))?"


def _normalise(text: str) -> str:
    t = (text or "").lower().replace("’", "'")
    t = re.sub(r"[^\w\s'&./-]", " ", t)
    t = re.sub(r"(?<!\w)\.|\.(?!\w)", " ", t)  # sentence dots, not "sr." inside names
    return re.sub(r"\s+", " ", t).strip()


def _full(form: str, **kw: str) -> re.Pattern[str]:
    return re.compile(_LEAD_IN + form.format(**kw) + _TAIL)


def _person_reply(d: Directory, t: str) -> str | None:
    # Full names (longest first, so "Mohit Gulia" before a shorter name inside it), then
    # first names that belong to one person only.
    keys = [(k, k) for k in sorted(d.people, key=len, reverse=True)]
    keys += [(f, k) for f, k in d.first_names.items()]
    for said, key in keys:
        if not re.search(rf"(?<!\w){re.escape(said)}(?!\w)", t):
            continue
        p = d.people[key]
        name = re.escape(said)
        for kind, forms in _PERSON_FORMS.items():
            if any(_full(f, p=name).fullmatch(t) for f in forms):
                if kind == "who":
                    return _who_is(d, p)
                if kind == "under":
                    return _works_under(d, p)
                return _manager(d, p)
    for said, many in d.shared_first_names.items():
        if not re.search(rf"(?<!\w){re.escape(said)}(?!\w)", t):
            continue
        name = re.escape(said)
        for kind, forms in _PERSON_FORMS.items():
            if any(_full(f, p=name).fullmatch(t) for f in forms):
                return _shared_name(d, said, many, kind)
    return None


def _shared_name(d: Directory, said: str, keys: list[str], kind: str) -> str:
    people = [d.people[k] for k in keys]
    first = said.capitalize()
    if kind == "who":
        n = _COUNT.get(len(people), f"{len(people)} people").replace("people", "people named")
        return f"{n} {first} work at {STUPA}: {_join([_with_role(p) for p in people])}."
    names = [p.name for p in people]
    return f"Which {first} do you mean: {', '.join(names[:-1])} or {names[-1]}?"


def _team_reply(d: Directory, t: str) -> str | None:
    for team, aliases in _TEAM_ALIASES.items():
        for alias in sorted(aliases, key=len, reverse=True):
            if alias not in t:
                continue
            a = re.escape(alias)
            for kind, forms in _TEAM_FORMS.items():
                if any(_full(f, t=a).fullmatch(t) for f in forms):
                    return _team_members(d, team) if kind == "members" else _team_lead(d, team)
    return None


def person_answer(question: str) -> str | None:
    """The directory answer when the message is a plain question about Stupa people."""
    t = _normalise(question)
    if not t:
        return None
    d = _directory()
    if not d.people:
        return None
    return _person_reply(d, t) or _team_reply(d, t)
