"""Review is a projection of one study revision. Trials and observations cannot decide policy."""
from __future__ import annotations

from contextlib import nullcontext

from sqlalchemy import select

from app.cluster.mutex import lock
from app.db.models_tally import TallyLearningAction

from ..contracts import Refusal, digest
from . import learn_registration as registry, learn_signing


def reservation(uid):
    # Serialise only reservation and the short review transactions. A running
    # model call never holds a cluster connection or blocks the UI waiting.
    return lock("tally-learning:" + uid) if uid else nullcontext()


async def _outstanding(session, uid):
    a = TallyLearningAction
    return (await session.execute(select(a.id, a.actor_id, a.revision, a.slot).where(
        a.study_id == uid, a.status.in_(("active", "unknown"))).limit(2))).all()


async def in_flight(session, uid):
    return bool(await _outstanding(session, uid))


async def load_activity(session, task):
    """Bind the view to the operation occupying this revision. Never release its slot here."""
    from .learning_turn import revision_slot
    operations = await _outstanding(session, task.id)
    task.in_flight = bool(operations)
    task.waiting_for = None
    if len(operations) == 1:
        op = operations[0]
        if (op.actor_id == task.actor_id and op.revision == task.revision + 1
                and op.slot == revision_slot(op.actor_id, task.id, op.revision)):
            task.waiting_for = op.id


def receipts_match(trial):
    """A missing or truncated read is not an empty result."""
    vector = trial.get("vector") or {}
    receipts = trial.get("receipts") or []
    observed = {r.get("source_id") for r in receipts}
    if not vector or not observed or not observed <= set(vector):
        return False
    if observed != set(vector):
        # Child-only role lookups can be pinned without being read at the common
        # trial grain. verify_trial_graph replays the full DAG and all statements.
        entries = trial.get("feedback", {}).get("results", [])
        if not entries or any(not entry.get("composite") for entry in entries):
            return False
        if observed != {q["source_id"] for entry in entries for q in
                        entry["composite"]["parent_result"]["replay_material"]["dependency_queries"]}:
            return False
    return all(
        receipt.get("truncated") is False and type(receipt.get("row_count")) is int
        and receipt["row_count"] >= 0 and receipt.get("content")
        and receipt.get("snapshot") == vector[receipt["source_id"]].get("snapshot")
        and receipt.get("domain") == vector[receipt["source_id"]].get("domain")
        for receipt in receipts)


def _failure(reason):
    return dict(ready=False, gaps=[dict(reason=reason)])


def assess(task):
    """Consume an authenticated current projection. Ignore every cached display flag."""
    from . import trials
    from .learning_turn import implementation
    if getattr(task, "in_flight", False):
        return _failure("busy_study")
    if not getattr(task, "learning_head", None) or not getattr(task, "live_signature", None):
        return _failure(getattr(task, "learning_gap", None) or "registration_missing")
    try:
        last = learn_signing.projection(task)
        state = last["current"]
        if (last["head"] != task.learning_head or last["head"] != task.state.get("review_basis")
                or last["kind"] != "trial" or state["resources"]["method"] != implementation()):
            return _failure("invalid_history")
        signed = registry.confirmed(state)
        if (not signed or signed["authority"] != task.registration_grant
                or signed["registration_id"] != task.live_signature):
            return _failure("registration_missing")
        trial = state["trial"]
        if trial.get("method") != trials.active("observation", True)["fingerprint"]:
            return _failure("trial_method")
        if (trial.get("rule") != digest(state["proposal"]) or not receipts_match(trial)
                or trial.get("binding") != trials._binding(task, trial)):
            return _failure("trial_changed")
        from .learn_inventory import audit
        try:
            registry.check_trial_exceptions(state, signed)
            coverage = audit(task.id, state, signed)
        except Refusal as exc:
            return _failure(exc.code)
        if (coverage["rejected"] or coverage["unproved_columns"] != 0
                or coverage["disposed"] != coverage["paragraphs"]):
            return dict(_failure("unbound_evidence"), inventory=coverage)
        return dict(registry.prove(state, signed), inventory=coverage)
    except (KeyError, TypeError, IndexError, ValueError, AttributeError, Refusal):
        return _failure("invalid_history")


def current(task):
    return assess(task)["ready"]


def projection(task):
    state = task.state
    report = assess(task)
    proposal = state.get("proposal") or {}
    resources = state.get("resources", {})
    remaining = resources.get("remaining", {})
    ready = not getattr(task, "in_flight", False)
    has_basis = bool((state.get("control") or proposal.get("roster")) and getattr(task, "learning_head", None))
    if has_basis and not ready and getattr(task, "waiting_for", None):
        report["trial_after"] = task.waiting_for
    report.update(
        study_revision=task.revision, method=resources.get("method"),
        period=(state.get("trial") or {}).get("feedback", {}).get("period"),
        trial_basis=ready and has_basis,
        share_values=bool(resources.get("share_values")), share_trial=bool(resources.get("share_trial")),
        probe_basis=bool(ready and getattr(task, "learning_head", None)
                         and resources.get("share_values") and remaining.get("reads")
                         and remaining.get("steps") and remaining.get("turns") and remaining.get("seconds")),
        submit=report["ready"],
    )
    from .learn_completeness import levels
    if getattr(task, "learning_head", None) and "inventory" not in report:
        from .learn_inventory import audit
        try:
            report["inventory"] = audit(task.id, state)
        except (KeyError, TypeError, IndexError, ValueError, Refusal):
            report["inventory"] = dict(semantic_coverage="unknown", error="inventory_unavailable")
    report["levels"] = levels(task, report)
    return report["ready"], report
