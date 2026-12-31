"""Read-only measurements of recorded work. Never a grant or a completeness proof."""
from __future__ import annotations

from collections import Counter

from sqlalchemy import select

from app.db.models_tally import TallyLearningAction as Action

from ..contracts import digest


def _current(decisions):
    # No contrast is not evidence that zero business decisions were necessary.
    counts = Counter()
    for decision in decisions:
        kind = decision["status"]
        if kind == "eliminated":
            kind = {"verified_registration": "confirmed", "tsm_permutation": "equivalent"}[decision["reason"]]
        elif kind not in ("necessary", "unknown", "deferrable"):
            return None
        counts[kind] += 1
    return dict(counts) or None


def impact(delta, period):
    # Each witness is keyed by day and object. Value-only changes also count
    # as changed rows. These sets can overlap and must never be added.
    changes = delta["changes"]
    return dict(period=period, a=delta["a"], b=delta["b"], changed_rows=changes["members"],
                eligibility=changes["eligibility"], values=changes["values"], value_changed=delta["value"])


def _project(events, saved):
    questions = []
    kinds = Counter()
    result = {}
    for event in events:
        rev, kind, state = event["revision"], event["kind"], event["payload"]
        if rev == 1 and state.get("origin") == "revision" and kind == "propose":
            continue  # An imported version is not a human intervention in this task.
        action = event["action_id"]
        usage = saved[rev, action]
        if (usage["action"] != action or state["resources"]["action"] != action
                or usage["method"] != state["resources"]["method"]):
            return None
        if kind in ("register", "restore", "withdraw", "defer"):
            command = state["command"]
            if usage.get("registration") != command or command["action"] != action or command["kind"] != kind:
                return None
            kinds[kind] += 1
        if kind == "trial" and state.get("observation"):
            if usage.get("observation") != state["observation"]:
                return None
            kinds["observation"] += 1
        if state["supplement"] != usage.get("supplement"):
            return None
        if state["supplement"]:
            kinds["supplement"] += 1
        if usage["interview"] is not state["interview"]:
            return None
        if not state["interview"]:
            continue
        key = usage["inquiry_question"]
        if not key:
            return None
        questions.append(key)
        if rev == events[-1]["revision"]:
            current = events.current["current"]
            report = current["inquiry"]
            if not report["ask"] or not current["question"] or report["question"] != current["question"]:
                return None
            decision, = (d for d in report["decisions"] if d.get("question_id") == key and d["status"] == "necessary")
            delta = next(r for r in decision["comparisons"] if r["status"] == "different" and r["complete"])
            result["impact"] = impact(delta, current["trial"]["feedback"]["period"])

    state = events.current["current"]
    report = state.get("inquiry") or {}
    retained = (state.get("observation") or {}).get("decision", {}).get("retained", [])
    return dict(result, asked=len(questions), distinct=len(set(questions)), supplements=kinds["supplement"],
                observations=kinds["observation"],
                registrations=kinds["register"], deferred=kinds["defer"], restored=kinds["restore"],
                withdrawn=kinds["withdraw"], retained=len(retained), current=_current(report.get("decisions", [])),
                review_items={k: kinds[k] for k in ("paragraphs", "differences", "domain_reviews")})


async def measure(session, task):
    """Count saved, authenticated events once. No reading-time or page-view inference."""
    if not task.learning_head or task.learning_head != task.state.get("review_basis"):
        return None
    rows = await session.execute(select(Action.revision, Action.id, Action.usage).where(
        Action.study_id == task.id, Action.actor_id == task.actor_id,
        Action.status == "saved", Action.revision <= task.revision))
    try:
        saved = {(rev, uid): usage for rev, uid, usage in rows}
        return _project(task.journal, saved)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, StopIteration):
        return None  # A gap is not a zero-cost intervention.
