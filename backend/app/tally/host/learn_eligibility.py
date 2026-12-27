"""Review is a projection of one study revision. Trials and observations cannot decide policy."""
from __future__ import annotations

from contextlib import nullcontext

from sqlalchemy import select

from app.cluster.mutex import lock
from app.db.models_tally import TallyLearningAction

from ..contracts import digest
from .learn_knowledge import decision_gaps, live
from .learn_protocol import applicable


def reservation(uid):
    # Serialise only reservation and the short review transactions. A running
    # model call never holds a cluster connection or blocks the UI waiting.
    return lock("tally-learning:" + uid) if uid else nullcontext()


async def in_flight(session, uid):
    action = TallyLearningAction
    return await session.scalar(select(action.id).where(
        action.study_id == uid, action.status.in_(("active", "unknown"))).limit(1)) is not None


def settled(state):
    """A question may be displayed in several places. Closing one display closes no issue."""
    ledger = state.get("knowledge") or {}
    proposal = state.get("proposal") or {}
    progress = state.get("progress") or {}
    return bool(proposal and applicable(state) and not (
        state.get("question") or proposal.get("question") or proposal.get("unresolved")
        or ledger.get("gaps") or ledger.get("pending_membership") or any(live(item) for item in ledger.get("issues", ()))
        or progress.get("conflicts") or progress.get("open") or decision_gaps(state)
    ))


def consistent(state, result, period):
    """The same executable roles and scope must still support a later manual trial."""
    from . import learn_evidence, learn_verification
    if learn_evidence.source_revocations(state):
        return False
    if not learn_verification.supports(state, result.get("proof", {}), period):
        return False
    knowledge = state.get("knowledge") or {}
    relation = knowledge.get("relation") or {}
    if relation:
        pair = learn_evidence.identity(state["proposal"])
        if relation.get("pair") != pair or relation.get("pending"):
            return False
        tables = state.get("tables", {})
        sources = {link["table"] for link in pair.values() if link}
        if not sources <= tables.keys() or relation.get("sources") != {k: digest(tables[k]) for k in sources}:
            return False
        required = (relation.get("supplement") or {}).get("period")
        if required and required != period:
            return False
    # A scoped re-run can recompute eligibility, never discharge a duty
    # that the snapshot-specific verification did not address.
    for adjustment in knowledge.get("adjustments", []):
        if adjustment.get("kind") != "membership" or adjustment.get("revision") != knowledge.get("revision"):
            continue
        window = adjustment.get("window")
        if window and not (window.get("verified") and window.get("period") == period):
            return False
    external = result.get("proof", {}).get("external")
    basis = learn_evidence.coverage_basis(state)
    if not basis:
        return external is None
    return bool(external and external.get("complete") is True and external.get("period") == period
                and external.get("basis") == digest(basis) and not external.get("errors"))


def verified(state, *, complete=True):
    """One successful choice only. A pending comparison can still be tried."""
    trial = state.get("trial") or {}
    feedback = trial.get("feedback") or {}
    results, vector = feedback.get("results") or [], trial.get("vector") or {}
    choices = state.get("proposal", {}).get("variants")
    return bool(settled(state) and (choices is None or len(choices) == 1) and len(results) == 1
                and "issue" not in results[0] and results[0].get("value") is not None
                and results[0].get("proof", {}).get("complete") is True
                and vector and all(v.get("snapshot") and (not complete or v.get("sha")) for v in vector.values())
                # The provisional signal is not an eligibility grant. Binding,
                # external proof and current-window checks precede every save.
                and (not complete or (feedback.get("period") and consistent(state, results[0], feedback["period"]))))


def material_basis(state):
    # Includes source versions, performed checks, positions, superseded decisions and exact trial receipts.
    # Excludes the derivative presentation flag and action cost (neither is business evidence).
    return digest({k: state.get(k) for k in (
        "object", "base", "previous", "zone", "tables", "materials", "source_log", "knowledge", "proposal",
        "locations", "factored_day", "trial", "feedback", "question", "probes")} |
                  {"dispatch": {k: state.get("resources", {}).get(k) for k in ("action", "scope", "method")}})


def receipts_match(trial):
    """A missing or truncated read is not an empty result."""
    vector = trial.get("vector") or {}
    receipts = trial.get("receipts") or []
    if not vector or {r.get("source_id") for r in receipts} != set(vector):
        return False
    return all(
        receipt.get("truncated") is False and type(receipt.get("row_count")) is int
        and receipt["row_count"] >= 0 and receipt.get("content")
        and receipt.get("snapshot") == vector[receipt["source_id"]].get("snapshot")
        and receipt.get("domain") == vector[receipt["source_id"]].get("domain")
        for receipt in receipts)


def blocked(state, *, task=None):
    """Return one stable reason in a deterministic order, shared by preview, submission and approval."""
    from . import trials
    trial = state.get("trial") or {}
    if not state.get("proposal") or trial.get("rule") != digest(state["proposal"]):
        return "trial_missing"
    if trial.get("method") != trials.active("observation", True)["fingerprint"]:
        return "trial_method"
    progress = state.get("progress") or {}
    if progress.get("status") != "review" or not settled(state):
        return "pending_knowledge"
    if not verified(state) or not receipts_match(trial):
        return "trial_failed"
    if task is not None:
        try:
            if trial.get("binding") != trials._binding(task, trial):
                return "trial_changed"
        except (KeyError, TypeError, IndexError):
            return "trial_changed"
    return ""


def grounded(state):
    log = state.get("source_log") or []
    if not log:
        return False
    if state.get("knowledge"):
        return True
    # A new batch of an immutable, previously approved definition has no
    # model transcript. It must match the original proposal in every slot.
    basis = log[0]
    base = state.get("base") or {}
    return (basis.get("kind") == "release" and basis.get("release") == state.get("previous")
            and basis.get("digest") == digest(state["materials"]) and basis.get("base") == digest(base)
            and "rule" in base and state.get("proposal") == {
                **{k: v for k, v in base.items() if k != "rule"},
                "variants": [base["rule"]], "unresolved": [], "question": ""})


def trial_permission(state):
    """Selecting a window may not repair a semantic failure or promote a pre-R4 study."""
    from . import learn_evidence
    if not grounded(state) or not settled(state) or learn_evidence.source_revocations(state):
        return False
    progress = state.get("progress") or {}
    if not state.get("trial") and not state.get("knowledge"):
        return bool(progress.get("needs_window"))  # immutable release, fresh batch
    from .learning_turn import implementation
    return bool(state.get("resources", {}).get("method") == implementation()
                and (progress.get("status") == "review" or progress.get("needs_window")
                 or progress.get("retry_verified_basis"))
                and state.get("review_basis") == material_basis(state))


def certify(state, task):
    """Seal only a checked basis, after source events are recorded, before the CAS save."""
    progress = state.get("progress")
    state.pop("review_basis", None)
    if progress:
        reason = blocked(state, task=task)
        window = progress.get("needs_window") or progress.get("retry_verified_basis")
        if grounded(state) and (not reason or window and settled(state)):
            state["review_basis"] = material_basis(state)
        progress["can_submit"] = not reason and "review_basis" in state
        if not progress["can_submit"] and progress.get("status") == "review":
            progress.update(status="data", reason="候选、待决事项与试算尚未形成完整的同版依据。",
                            resume="核对未决事项和证据来源后重新学习。")


def current(task):
    from .learning_turn import implementation
    state = task.state
    if getattr(task, "in_flight", False) or state.get("resources", {}).get("method") != implementation():
        return False
    return (not blocked(state, task=task) and grounded(state)
            and state.get("review_basis") == material_basis(state))
