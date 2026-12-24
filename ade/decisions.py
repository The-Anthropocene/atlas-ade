# id: ade.decisions
# what: decision-state helpers: a decision's state and line, the queue, unsettled and waiting rulings, park, who
# reads: .ade/records.jsonl
# writes: .ade/records.jsonl (a park question)
# cmd: none (imported by verbs, stages and the provider layer; the verb is ade.verbs.decide)
import getpass
import re
from datetime import date, timedelta

from ade import records
from ade.refuse import refuse


# the answers each machine-read question (keyed by rec) accepts; any other rec is free text
FORMS = {"land": ["land", "rework: TEXT", "drop"], "retry": ["retry", "retry: NOTE", "drop"], "accept": ["accept", "retry", "retry: NOTE", "drop"],
         "hooks": ["show", "once", "always"]}


def release(q):
    """The command that releases question q: its first valid form, or TEXT for a free-text question."""
    f = FORMS.get(q.get("rec"))
    return f"ade decide --answer {q['id']} " + (f[0] if f else '"any text"')


def choice(q):
    """How to answer question q, built from FORMS: a choice line with the safe --show beside it, or for free text one runnable command."""
    f = FORMS.get(q.get("rec"))
    return f"answer {q['id']} with one of: {' | '.join(f)}; safe first: ade decide --show {q['id']}" if f else release(q)


def form(d):
    """An answer's first-word form, lowercased without . , : ; (land for 'Land: now', rework for 'rework: TEXT'); "" for none."""
    return ((d.get("answer") or "").lower().split() or [""])[0].strip(".,:;").split(":")[0]


def who():
    """The user acting; "unknown" when getpass cannot read one (a container with no USER and no passwd entry)."""
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def agent_answers(ctx):
    """True when [conduct] answerer is "agent" (unset reads as person)."""
    return ctx.cfg.get("conduct", {}).get("answerer") == "agent"


def park(ctx, text, fields):
    """Record a park question whose text names its own id and who answers ([conduct] answerer; unset reads as person)."""
    i, agent = records.append(ctx, "decision", {**fields, "text": text}, prefix="d")["id"], agent_answers(ctx)
    how = (f'the agent watching this project answers it with ade decide --answer {i} "retry: NOTE" when the stop is clear, or asks its person'
           if agent else f'a person answers: ade decide --answer {i} retry (or "retry: NOTE")')
    return records.append(ctx, "decision", {"id": i, "card": fields.get("card"), "text": f"{text}; {how}. A NOTE reaches the card's next model.", **({"answerer": "agent"} if agent else {})})


def first_sentence(text, limit=120):
    """First sentence of a ruling (ends at . ! or ? before whitespace or the end), cut at limit with an ellipsis."""
    first = re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]
    return first if len(first) <= limit else first[:limit - 1] + "…"


def by(d):
    """The stamp a ruling row carries: (by person), (by agent) or (by unknown); a row written before stamps reads unknown."""
    stood = f", stood by {d['stood_by']}" if d.get("stood_by") else ""
    came = f", imported from {d['source']}" if d.get("source") else f", from {d['_from']}" if d.get("_from") else ""  # not written in this clone: warn only
    return f"(by {d.get('by') or 'unknown'}{stood}{came})"


REVIEW_DAYS, WARN_DAYS = 90, 7  # constants on purpose: a ruling is reviewed every 90 days, and waits on the person from 7 days before


def review_date(d):
    """The date a ruling is due for review: the stored one, or for a ruling written before dates 90 days after it was written."""
    return d.get("review") or (date.fromisoformat(d["at"][:10]) + timedelta(days=REVIEW_DAYS)).isoformat()


def waiting(ctx, today=None):
    """Live rulings that wait on a person: from 7 days before the review date on. They still govern; nothing stops."""
    cut = ((today or records.today()) + timedelta(days=WARN_DAYS)).isoformat()
    return sorted((d for d in book(ctx) if review_date(d) <= cut), key=lambda d: int(d["id"][1:]))


def waiting_line(ctx):
    """One line naming the waiting rulings, never their text; empty when none wait."""
    ws = waiting(ctx)
    if not ws:
        return ""
    ids = ", ".join(d["id"] for d in ws[:5]) + (f" and {len(ws) - 5} more" if len(ws) > 5 else "")
    return f"rulings waiting on a person: {len(ws)} ({ids}): ade decide --desk"


def when(s, flag="--by"):
    try:
        return (records.today() + timedelta(days=int(s[:-1]))) if s.endswith("d") else date.fromisoformat(s)
    except (ValueError, OverflowError):
        refuse("decide.incomplete", f"cannot read deadline {s!r}", f"use {flag} 2026-11-02 or {flag} 7d")


def state(d, today=None):
    """ruling, retired, open, answered, or defaulted: a question nobody answered by its deadline takes its default."""
    if d.get("kind", "ruling") == "ruling":
        return "retired" if d.get("retired") else "proposal" if d.get("proposed") else "ruling"
    if "answer" in d:
        return "answered"
    if not d.get("default") or not d.get("deadline"):
        return "open"  # no default or no deadline: silence never answers it
    return "defaulted" if (today or records.today()) > date.fromisoformat(d["deadline"]) else "open"


def line(d, today=None):
    s, where = state(d, today), f" [{', '.join(d['paths'])}]" if d["paths"] else ""
    if s == "ruling":
        kept = f", kept by {d['kept_by']} {d['kept']}" if d.get("kept") else ""
        return (f"{d['id']}{where}{' (standing)' if d.get('standing') else ''} {d['text']} {by(d)} "
                f"written {d['at'][:10]}{kept}, review {review_date(d)}")
    if s == "proposal":
        return f"{d['id']} (standing, PROPOSAL: governs nothing until the person answers stand or drop: WHY) {d['text']} {by(d)} proposed {d['at'][:10]}"
    if s == "retired":
        sup = f", superseded by {d['superseded_by']}" if d.get("superseded_by") else ""
        return f"{d['id']}{where} {d['text']} {by(d)} (retired {d['retired']} by {d['retired_by']}{sup}: {d['why']})"
    if s == "open":
        rec = f"{d['id']}{where} open question: {d['text']} (rec: {d.get('rec')}; " + (f"parked {d['parked_days']} days; " if d.get("parked_days") else "")
        if d.get("default") and d.get("deadline"):
            return rec + f"default {d['default']} after {d['deadline']})"
        return rec + f"default: {d.get('default') or 'none'}; no deadline; silence never answers)"
    held = d["answer"] if s == "answered" else f"{d['default']} (default, no answer by {d['deadline']})"
    return f"{d['id']}{where} {d['text']} -> {held}"


def unsettled(ctx):
    """Decisions minus park questions of a landed or closed card, or answered or defaulted (a park is not a ruling); a ruling naming such a card still governs."""
    done = {c for c, r in records.merged(ctx, "card").items() if r.get("status") in ("landed", "closed")}
    return [d for d in records.merged(ctx, "decision").values()
            if not (d.get("kind") == "question" and d.get("card")
                    and (d["card"] in done or state(d) in ("answered", "defaulted")))]


def undelivered(ctx, card):
    """The card's answered or defaulted questions whose answer no model has been given yet (providers.call marks 'reworked')."""
    return [d for d in records.merged(ctx, "decision").values()
            if d.get("card") == card and state(d) in ("answered", "defaulted") and not d.get("reworked")]


def parked_days(ctx, card, today=None):
    """How many days running, ending today, the card has stopped parked or needing judgement."""
    days = {r["at"][:10] for r in records.read(ctx, "journal") if r["card"] == card and r.get("outcome") in ("parked", "needs-judgement")}
    n, day = 0, today or records.today()
    while day.isoformat() in days:
        n, day = n + 1, day - timedelta(days=1)
    return n


def queue(ctx, today=None):
    qs = [{**d, "parked_days": n} if d.get("card") and (n := parked_days(ctx, d["card"], today)) >= 3 else d
          for d in unsettled(ctx) if state(d, today) == "open"]
    # A question with a deadline first, nearest first; then those without, oldest first (the sort is stable).
    return sorted(qs, key=lambda d: (not d.get("deadline"), d.get("deadline", "")))


def live(ctx):
    """The live rulings: the ones that govern (a proposal or a retired one does not)."""
    return [d for d in records.merged(ctx, "decision").values() if state(d) == "ruling"]


def book(ctx):
    """The rule book: live rulings and proposals; both count toward the limits and wait on the person."""
    return [d for d in records.merged(ctx, "decision").values() if state(d) in ("ruling", "proposal")]
