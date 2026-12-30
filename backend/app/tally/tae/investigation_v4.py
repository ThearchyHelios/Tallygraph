"""Deterministic Phase 4 investigation planning over sealed, caller-supplied evidence.

There is no connector, model or clock here. A caller executes one bounded action,
then supplies its receipt and actual resource deltas to create a new revision.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime
from fractions import Fraction
from itertools import combinations
from typing import NamedTuple

from ..contracts import Json, digest
from ..v2_contracts import (
    INVESTIGATION_EDITION_V4,
    BudgetConsumption,
    CausalClaimBoundary,
    ClaimPauseNotice,
    EvidencePrediction,
    EvidenceRef,
    HypothesisInstance,
    HypothesisStatus,
    InvestigationBudget,
    InvestigationPlanV4,
    InvestigationRedirect,
    InvestigationStep,
    LogProbeResult,
    MaterialUpdateRecord,
    ModelingAmendmentProposal,
    StoppingReason,
    compute_investigation_digest,
    seal_investigation_plan,
)


def _status(h: HypothesisInstance, predictions: list[EvidencePrediction]) -> HypothesisStatus:
    if h.status == "withdrawn":
        return "withdrawn"
    directions = {p.direction for p in predictions}
    required = [p for p in predictions if p.required_for_hypothesis]
    if "conflicted" in directions or {"supported", "refuted"} <= directions:
        return "conflicted"
    if any(p.direction == "refuted" for p in required):
        return "refuted"
    if not h.preconditions_met:
        return "deferred"
    if "supported" in directions and all(p.direction == "supported" for p in required):
        return "supported"
    return "active"


def _priority(h: HypothesisInstance) -> int:
    prerequisite = not h.preconditions_met or h.origin in ("definition_defect", "data_quality")
    return 0 if prerequisite or h.is_definition_defect else 1


def _action(h: HypothesisInstance, p: EvidencePrediction) -> str:
    if p.log_binding_id:
        return "log_probe"
    if h.is_definition_defect or h.origin == "definition_defect":
        return "definition_check"
    if h.origin == "data_quality" or not h.preconditions_met:
        return "assurance_check"
    if p.expected_outcome in ("nonzero_delta", "threshold_exceeded"):
        return "metric_observation"
    return "human_clarify"


def _question(p: EvidencePrediction) -> tuple:
    return p.log_binding_id, p.subject, p.target_role, p.window_start, p.window_end


def _decision(h: HypothesisInstance) -> tuple:
    # Neither new hypothesis IDs nor repeated rephrasings of a prediction buy extra votes.
    return h.is_definition_defect, frozenset(
        (_question(p), p.expected_outcome, p.required_for_hypothesis) for p in h.predictions
    )


def _pair_count(predictions: list[EvidencePrediction], hypotheses: list[HypothesisInstance]) -> int:
    active = {h.hypothesis_id: h for h in hypotheses if h.status == "active"}
    classes = {hid: _decision(h) for hid, h in active.items()}
    pairs = set()
    for p in predictions:
        if p.hypothesis_id not in active or p.direction != "unobserved":
            continue
        for other_id in p.discriminates_against:
            if other_id not in active or classes[other_id] == classes[p.hypothesis_id]:
                continue
            if any(_question(q) == _question(p) and q.expected_outcome == p.expected_outcome
                   for q in active[other_id].predictions):
                continue
            pairs.add(frozenset((classes[p.hypothesis_id], classes[other_id])))
    # Opposite predictions for the very same observation are inherently discriminating.
    for p, q in combinations(predictions, 2):
        if (p.hypothesis_id in active and q.hypothesis_id in active
                and p.direction == q.direction == "unobserved" and _question(p) == _question(q)
                and {p.expected_outcome, q.expected_outcome} == {"present", "absent"}
                and classes[p.hypothesis_id] != classes[q.hypothesis_id]):
            pairs.add(frozenset((classes[p.hypothesis_id], classes[q.hypothesis_id])))
    return len(pairs)


def _cost(action: str, predictions: list[EvidencePrediction], known_at: datetime) -> int:
    # Relative work units, independent of actual metering. An immature window needs
    # another read before absence can possibly settle the prediction.
    if action == "log_probe":
        return 2 if any(p.window_end > known_at for p in predictions) else 1
    return {"human_clarify": 4, "metric_observation": 2}.get(action, 1)


def _exhausted(plan: InvestigationPlanV4) -> bool:
    c, b = plan.consumed, plan.budget
    # A deterministic probe does not spend a model call.
    return (c.rounds_used >= b.max_rounds or c.queries_used >= b.max_queries
            or c.rows_read >= b.max_rows or c.wall_ms >= b.max_wall_ms)


def _covers(probe: LogProbeResult, p: EvidencePrediction) -> bool:
    cp = probe.coverage_proof
    return cp.window_start <= p.window_start and cp.window_end >= p.window_end


def _matches(probe: LogProbeResult, p: EvidencePrediction) -> bool:
    cp = probe.coverage_proof
    return (p.log_binding_id == probe.binding_id and p.subject == probe.subject
            and cp.window_start < p.window_end and cp.window_end > p.window_start)


def _ranked_actions(plan: InvestigationPlanV4) -> list[InvestigationStep]:
    owners = {h.hypothesis_id: h for h in plan.hypotheses}
    groups = defaultdict(list)
    for h in plan.hypotheses:
        if h.status != "active" and not (h.status == "deferred" and not h.preconditions_met):
            continue
        for p in h.predictions:
            if p.direction != "unobserved":
                continue
            if any(_matches(probe, p) and _covers(probe, p) and probe.coverage_proof.known_at == plan.known_at
                   for probe in plan.probes):
                continue  # No new information from repeating the same open read.
            action = _action(h, p)
            groups[(action, _question(p))].append(p)

    ranked = []
    for (action, _), predictions in groups.items():
        predictions.sort(key=lambda p: (_priority(owners[p.hypothesis_id]), p.hypothesis_id, p.prediction_id))
        priority = _priority(owners[predictions[0].hypothesis_id])
        pairs = _pair_count(predictions, plan.hypotheses)
        cost = _cost(action, predictions, plan.known_at)
        targets = list(dict.fromkeys(p.hypothesis_id for p in predictions))
        ids = [p.prediction_id for p in predictions[:16]]
        fields = dict(
            step_index=len(plan.steps), round_number=plan.consumed.rounds_used + 1,
            action_kind=action, target_hypothesis_ids=targets, discriminating_prediction_ids=ids,
            expected_discriminating_pairs=pairs, estimated_cost=cost,
        )
        key = (priority, -Fraction(pairs, cost), cost, targets, ids)
        ranked.append((key, InvestigationStep(**fields, step_digest=digest(fields))))
    return [step for _, step in sorted(ranked, key=lambda item: item[0])]


def _probe_directions(probe: LogProbeResult, p: EvidencePrediction) -> tuple[bool, bool]:
    cp = probe.coverage_proof
    roles = {event.role for event in probe.events
             if event.start_utc < p.window_end and event.end_utc > p.window_start}
    closed = _covers(probe, p) and cp.absent_refutation_allowed
    if p.expected_outcome == "absent":
        return closed and not roles, bool(roles & {"support", "refute"})
    positive = "support" in roles
    negative = "refute" in roles or (p.expected_outcome == "present" and closed and not positive)
    return positive, negative


def _log_ref(probe: LogProbeResult, p: EvidencePrediction, side: str) -> EvidenceRef:
    cp = probe.coverage_proof
    return EvidenceRef(
        ref_id=digest([probe.probe_id, p.prediction_id, side]),
        kind="log_probe", record_id=probe.probe_id, source_origin_id=cp.source_origin_id,
        independent_of_fact_sources=cp.independent_of_fact_sources,
        evidence_digest=probe.receipt_digest, captured_at=cp.known_at,
        summary=f"{p.prediction_id} · {side}",
    )


def _external_target(ref: EvidenceRef) -> tuple[str, str]:
    # EvidenceRef has no direction or prediction fields. Require explicit, structured
    # routing on non-log citations, never infer polarity from their summary or kind.
    side, _, suffix = ref.ref_id.partition(":")
    pid = suffix.partition(":")[0]
    if side not in ("support", "refute") or not pid:
        raise ValueError("Expected a citation ID of support:<prediction_id>:<id> or refute:<prediction_id>:<id>.")
    return pid, side


def _evaluate(
    p: EvidencePrediction, probe: LogProbeResult | None, citations: list[EvidenceRef],
    proof_sources: dict[str, LogProbeResult],
) -> EvidencePrediction:
    support, refute = list(p.support_refs), list(p.refute_refs)
    proof = p.coverage_proof
    # The contract also admits a closed, proof-only absence. If an independent
    # producer supplied that form, retain it as a citation when adding evidence.
    if proof and not (support or refute) and p.direction != "unobserved":
        previous = proof_sources[proof.proof_id]
        if p.direction == "supported":
            support.append(_log_ref(previous, p, "support"))
        else:
            refute.append(_log_ref(previous, p, "refute"))
    if probe is not None:
        positive, negative = _probe_directions(probe, p)
        if _covers(probe, p) and (proof is None or not proof.absent_refutation_allowed):
            proof = probe.coverage_proof
        supplied = [r for r in citations if r.kind == "log_probe"]
        if positive:
            support.extend(supplied or [_log_ref(probe, p, "support")])
        if negative:
            # Even a mixed receipt has two distinct directional citations.
            refute.extend(supplied if supplied and not positive else [_log_ref(probe, p, "refute")])
    for ref in citations:
        if ref.kind != "log_probe":
            _, side = _external_target(ref)
            if side == "support" and p.expected_outcome == "absent":
                raise ValueError("An absence requires a closed log coverage proof.")
            (support if side == "support" else refute).append(ref)
    return _with_refs(p.model_copy(update={"coverage_proof": proof}), support, refute)


def _with_refs(p: EvidencePrediction, support: list[EvidenceRef], refute: list[EvidenceRef]) -> EvidencePrediction:
    direction = {
        (False, False): "unobserved", (True, False): "supported",
        (False, True): "refuted", (True, True): "conflicted",
    }[bool(support), bool(refute)]
    return EvidencePrediction.model_validate({
        **p.model_dump(), "support_refs": support, "refute_refs": refute,
        "direction": direction,
        "distinct_independent_origins": len({
            ref.source_origin_id for ref in support + refute if ref.independent_of_fact_sources
        }),
    })


def _update_hypotheses(
    plan: InvestigationPlanV4, probe: LogProbeResult | None, refs: list[EvidenceRef],
) -> tuple[list[HypothesisInstance], list[EvidencePrediction]]:
    proof_sources = {pr.coverage_proof.proof_id: pr for pr in plan.probes}
    by_prediction = defaultdict(list)
    log_refs = []
    for ref in refs:
        if ref.valid_until is not None and ref.valid_until < plan.known_at:
            raise ValueError("An expired citation cannot update an investigation.")
        if ref.kind == "log_probe":
            if probe is None or ref.record_id != probe.probe_id:
                raise ValueError("Log citations must accompany their probe receipt.")
            log_refs.append(ref)
        else:
            pid, _ = _external_target(ref)
            by_prediction[pid].append(ref)

    hypotheses, targets = [], []
    matched = False
    for h in plan.hypotheses:
        predictions = []
        for p in h.predictions:
            linked = probe if probe and _matches(probe, p) else None
            direct = by_prediction.pop(p.prediction_id, [])
            if h.status == "withdrawn":
                if direct:
                    raise ValueError("Cannot target a withdrawn hypothesis.")
                linked = None
            if linked or direct:
                matched |= linked is not None
                targets.append(p)
                p = _evaluate(p, linked, direct + (log_refs if linked else []), proof_sources)
            predictions.append(p)
        hypotheses.append(h.model_copy(update={"predictions": predictions, "status": _status(h, predictions)}))
    if probe is not None and not matched:
        # Account for a read of the right source but the wrong interval. Its
        # receipt is not evidence about the prediction, even if an event spans
        # the boundary between those disjoint windows.
        attempted = [p for h in plan.hypotheses if h.status != "withdrawn" for p in h.predictions
                     if p.log_binding_id == probe.binding_id and p.subject == probe.subject]
        if not attempted:
            raise ValueError("Probe does not match the subject and binding of a prediction.")
        targets.extend(p for p in attempted if p not in targets)
    if by_prediction:
        raise ValueError("Evidence does not match a prediction in the investigation.")
    return hypotheses, targets


def _redirects(plan: InvestigationPlanV4, previous: InvestigationPlanV4) -> list[InvestigationRedirect]:
    current = {h.hypothesis_id: h for h in plan.hypotheses}
    predictions = {p.prediction_id: p for h in plan.hypotheses for p in h.predictions}
    # Late evidence can supersede a refutation with conflict. The original redirect
    # remains in its sealed parent, never presented as a conflict at an earlier round.
    redirects = [r for r in previous.redirects
                 if predictions[r.trigger_prediction_id].direction == r.trigger_evidence_direction]
    active = {h.hypothesis_id for h in plan.hypotheses if h.status == "active"}
    if not active:
        return redirects

    newly_blocked = [old for old in previous.hypotheses
                     if current[old.hypothesis_id].status in ("refuted", "conflicted")
                     and current[old.hypothesis_id].status != old.status]
    if not newly_blocked:
        return redirects
    ranking = _ranked_actions(plan)
    target = next((hid for step in ranking for hid in step.target_hypothesis_ids if hid in active),
                  min(active, key=lambda hid: (_priority(current[hid]), hid)))
    for old in newly_blocked:
        h = current[old.hypothesis_id]
        changed = [p for prior, p in zip(old.predictions, h.predictions)
                   if prior.direction != p.direction]
        # A hypothesis may also conflict across two predictions. Cite the new
        # assertion in its own direction, never attribute both sides to one.
        trigger = min(changed, key=lambda p: (
            p.direction != h.status, p.direction != "refuted", not p.required_for_hypothesis, p.prediction_id,
        ))
        proof = trigger.coverage_proof
        proof_id = None
        if (proof and proof.absent_refutation_allowed and
                any(p.coverage_proof.proof_id == proof.proof_id for p in plan.probes[len(previous.probes):])):
            proof_id = proof.proof_id
        citations = trigger.support_refs[-8:] + trigger.refute_refs[-8:]
        fields = dict(
            redirect_id=digest([plan.investigation_id, plan.consumed.rounds_used, h.hypothesis_id, target]),
            at_round=plan.consumed.rounds_used, from_hypothesis_id=h.hypothesis_id, to_hypothesis_id=target,
            trigger_prediction_id=trigger.prediction_id, trigger_evidence_direction=trigger.direction,
            trigger_evidence_refs=[r.wire() for r in citations], trigger_coverage_proof_id=proof_id,
            reason=f"新证据使 {h.hypothesis_id} {'产生冲突' if h.status == 'conflicted' else '被反驳'}，转向核验 {target}。",
        )
        redirects.append(InvestigationRedirect(**fields, redirect_digest=digest(fields)))
    return redirects


def _pause_defects(
    plan: InvestigationPlanV4, *, affected_records: list[str] | None, affected_claims: list[str] | None,
    preserved_records: list[str] | None, target_object_id: str | None, defect_kind: str | None,
    original_rule_ref: str | None, proposed_patch: Json | None,
) -> None:
    """Populate the new revision only. Without an explicit fix request review of the cited rule."""
    for h in plan.hypotheses:
        if not h.is_definition_defect or h.status != "supported":
            continue
        refs = {r.ref_id: r for p in h.predictions for r in p.support_refs}
        citations = list(refs.values())[:16]
        pause_id = digest(["pause", plan.investigation_id, h.hypothesis_id, plan.plan_revision])
        # Absent a dependency list, only the anchor (or the investigation's own
        # record) and the affected assertion are known to depend on the defect.
        paused = affected_records if affected_records is not None else [plan.anchor_record_id or plan.investigation_id]
        claims = affected_claims if affected_claims is not None else [h.hypothesis_id]
        notice = ClaimPauseNotice(
            pause_id=pause_id, investigation_id=plan.investigation_id, release_id=plan.release_id,
            defect_hypothesis_id=h.hypothesis_id, affected_record_ids=paused,
            affected_claim_ids=claims, preserved_record_ids=preserved_records or [],
            counterexample_refs=citations, reason="定义缺陷有证据支持，暂停依赖该定义的记录和声明，等待建模复核。",
        )
        rule = original_rule_ref if original_rule_ref is not None else h.predictions[0].target_role
        proposal = ModelingAmendmentProposal(
            proposal_id=digest(["amendment", pause_id]), investigation_id=plan.investigation_id,
            source_release_id=plan.release_id, target_object_id=target_object_id or h.metric_release_id,
            pause_id=pause_id, defect_kind=defect_kind or "qualification_rule", original_rule_ref=rule,
            proposed_patch=proposed_patch if proposed_patch is not None else {"review_required": rule},
            counterexample_refs=citations,
            estimated_impact_summary=f"暂停 {len(paused)} 条记录和 {len(claims)} 项声明，保留其他记录，待复核后重述。",
        )
        plan.claim_pauses.append(notice)
        plan.amendment_proposals.append(proposal)


def _stop(plan: InvestigationPlanV4) -> tuple[StoppingReason | None, str]:
    statuses = {h.status for h in plan.hypotheses if h.status != "withdrawn"}
    if plan.claim_pauses:
        return "definition_amendment_required", "已暂停受定义缺陷影响的声明，并提交修订草案供建模复核。"
    if statuses == {"refuted"}:
        return "refuted", "每个未撤回假设均有必要预测被反驳，仍保留未知替代机制。"
    if "supported" in statuses and statuses <= {"supported", "refuted"}:
        return "confirmed", "必要预测已获支持，检查范围内的候选均已核验，不能据此估计因果份额。"
    exhausted = _exhausted(plan)
    remaining = not exhausted and bool(_ranked_actions(plan))
    if "conflicted" in statuses and not remaining:
        return "conflict_requires_review", "支持与反驳证据并存，需人工复核，双方证据均已保留。"
    if exhausted:
        return "budget_exhausted", "已达到调查预算上限，尚未完成的核验保持未决。"
    if not remaining:
        return "evidence_unavailable", "暂无可用的新增证据或必要前提未满足，不能排除未决假设。"
    return None, ""


def _record_step(
    plan: InvestigationPlanV4, previous: InvestigationPlanV4, targets: list[EvidencePrediction],
    probe: LogProbeResult | None, refs: list[EvidenceRef], wall_ms: int, model_calls: int,
) -> None:
    owners = {h.hypothesis_id: h for h in previous.hypotheses}
    targets.sort(key=lambda p: (_priority(owners[p.hypothesis_id]), p.hypothesis_id, p.prediction_id))
    if probe:
        action = "log_probe"
    elif targets:
        # A direct citation may supplement a log prediction but cannot be a
        # producer step for a probe that never ran.
        action = _action(owners[targets[0].hypothesis_id], targets[0])
        if action == "log_probe":
            action = "human_clarify"
    else:
        action = "llm_propose" if model_calls else "human_clarify"

    old = previous.consumed
    plan.consumed = BudgetConsumption(
        rounds_used=old.rounds_used + 1, model_calls_used=old.model_calls_used + model_calls,
        queries_used=old.queries_used + int(action in ("log_probe", "assurance_check", "metric_observation")),
        rows_read=old.rows_read + (probe.coverage_proof.scanned_rows if probe else 0),
        wall_ms=old.wall_ms + wall_ms,
    )
    ids = list(dict.fromkeys(p.hypothesis_id for p in targets))
    summary = f"收到 {len(targets)} 条预测的核验结果。" if targets else "未收到可用于判断预测的新证据。"
    direct = [r for r in refs if r.kind != "log_probe"]
    prediction_ids = [p.prediction_id for p in targets]
    if direct:
        # A log probe has its own step pointer. External citations only have
        # ordered support/refute buckets, so record how many were appended.
        counts = Counter(_external_target(ref) for ref in direct)
        scoped = {pid for pid, _ in counts}
        if len(scoped) > 16:
            raise ValueError("A step can explicitly address at most 16 predictions.")
        prediction_ids.sort(key=lambda pid: pid not in scoped)
        additions = [f"{counts[pid, 'support']}/{counts[pid, 'refute']}" for pid in prediction_ids[:16]]
        summary += f"各预测新增外部引用（支持/反驳）{','.join(additions)}。"
    fields = dict(
        step_index=len(plan.steps), round_number=plan.consumed.rounds_used, action_kind=action,
        target_hypothesis_ids=ids or sorted(owners),
        discriminating_prediction_ids=prediction_ids[:16],
        expected_discriminating_pairs=_pair_count(targets, previous.hypotheses),
        estimated_cost=_cost(action, targets, plan.known_at), executed=True,
        probe_result_id=probe.probe_id if probe else None,
        outcome_summary=f"{summary}本轮模型调用 {model_calls} 次，耗时 {wall_ms} 毫秒。知识截止 {plan.known_at.isoformat()}。",
    )
    plan.steps.append(InvestigationStep(**fields, step_digest=_step_digest(fields, probe, direct)))


def _step_digest(fields: Json, probe: LogProbeResult | None, direct: list[EvidenceRef]) -> str:
    # Distinguish this planner's metered receipts from unmetered producers of
    # the frozen protocol, even if the outcome summary is subsequently removed.
    checksum = digest([fields, probe.receipt_digest if probe else None,
                       [r.wire() for r in sorted(direct, key=lambda ref: ref.ref_id)]])
    return f"{INVESTIGATION_EDITION_V4}:{checksum}"


class InvestigationPlannerV4:
    """Stateless implementation of the Phase 4 InvestigationPlanner protocol."""

    def initialize(
        self, *, investigation_id: str, release_id: str, subject: str, window_start: datetime,
        window_end: datetime, known_at: datetime, hypotheses: list[HypothesisInstance],
        budget: InvestigationBudget | None = None, anchor_record_id: str | None = None,
        causal_boundary: CausalClaimBoundary | None = None,
    ) -> InvestigationPlanV4:
        return seal_investigation_plan(dict(
            edition=INVESTIGATION_EDITION_V4, investigation_id=investigation_id,
            plan_revision=1, anchor_record_id=anchor_record_id, release_id=release_id,
            subject=subject, window_start=window_start, window_end=window_end, known_at=known_at,
            budget=budget or InvestigationBudget(), consumed=BudgetConsumption(),
            hypotheses=hypotheses, causal_boundary=causal_boundary or CausalClaimBoundary(),
        ))

    def select_next_action(self, plan: InvestigationPlanV4) -> InvestigationStep | None:
        if plan.stopping_reason or _exhausted(plan):
            return None
        return next(iter(_ranked_actions(plan)), None)

    def advance(
        self,
        plan: InvestigationPlanV4,
        *,
        probe_result: LogProbeResult | None = None,
        evidence_refs: list[EvidenceRef] | None = None,
        material_update: MaterialUpdateRecord | None = None,
        wall_ms_delta: int = 0,
        model_calls_delta: int = 0,
        pause_affected_records: list[str] | None = None,
        pause_affected_claims: list[str] | None = None,
        pause_preserved_records: list[str] | None = None,
        amendment_target_object_id: str | None = None,
        amendment_defect_kind: str | None = None,
        amendment_original_rule_ref: str | None = None,
        amendment_proposed_patch: Json | None = None,
    ) -> InvestigationPlanV4:
        """Append a metered receipt. Standalone material registration costs no probe round.

        Non-log citations carry explicit support:<prediction_id>:<id> or
        refute:<prediction_id>:<id> routing. Log polarity always comes from events.
        """
        if any(type(n) is not int or n < 0 for n in (wall_ms_delta, model_calls_delta)):
            raise ValueError("Resource deltas must be nonnegative integers.")
        # Contract instances are mutable. Validate the complete incoming wire before
        # doing any work, so a changed input can never acquire a fresh valid seal.
        updated = InvestigationPlanV4.model_validate(plan.wire())
        updated.parent_plan_revision = plan.plan_revision
        updated.plan_revision += 1
        if material_update is not None:
            update = MaterialUpdateRecord.model_validate(material_update.wire())
            if update.kind != "late_arriving_evidence" and (probe_result or evidence_refs):
                raise ValueError("Only late evidence may update hypotheses in a material registration.")
            if update.new_known_at and update.new_known_at > updated.known_at:
                updated.known_at = update.new_known_at
                if update.kind == "late_arriving_evidence" and updated.stopping_reason == "evidence_unavailable":
                    updated.stopping_reason, updated.stopping_explanation = _stop(updated)
            updated.material_updates.append(update)
            if not (probe_result or evidence_refs or wall_ms_delta or model_calls_delta):
                return seal_investigation_plan(updated.wire())
        if updated.claim_pauses:
            raise ValueError("Paused claims require modeling review before further investigation.")
        if _exhausted(updated):
            raise ValueError("Investigation budget exhausted.")
        probe = LogProbeResult.model_validate(probe_result.wire()) if probe_result else None
        refs = [EvidenceRef.model_validate(r.wire()) for r in evidence_refs or []]
        updated.hypotheses, targets = _update_hypotheses(updated, probe, refs)
        if probe:
            updated.probes.append(probe)
        _record_step(updated, plan, targets, probe, refs, wall_ms_delta, model_calls_delta)
        updated.redirects = _redirects(updated, plan)
        _pause_defects(
            updated, affected_records=pause_affected_records, affected_claims=pause_affected_claims,
            preserved_records=pause_preserved_records, target_object_id=amendment_target_object_id,
            defect_kind=amendment_defect_kind, original_rule_ref=amendment_original_rule_ref,
            proposed_patch=amendment_proposed_patch,
        )
        updated.stopping_reason, updated.stopping_explanation = _stop(updated)
        if not targets and not model_calls_delta and updated.stopping_reason is None:
            updated.stopping_reason = "evidence_unavailable"
            updated.stopping_explanation = "本轮没有可核验的新增证据，保留未决预测及未知替代机制。"
        return seal_investigation_plan(updated.wire())

    @staticmethod
    def verify_envelope_offline(payload: Json) -> InvestigationPlanV4:
        return verify_envelope_offline(payload)


# The frozen outcome is the step's only place for a per-round meter, knowledge
# cutoff and direct citation counts. The step digest binds it to the receipts.
_METER = re.compile(
    r"(?:各预测新增外部引用（支持/反驳）([0-9/,]+)。)?"
    r"本轮模型调用 (\d+) 次，耗时 (\d+) 毫秒。知识截止 ([^。]+)。$"
)


class _Round(NamedTuple):
    number: int
    cutoff: datetime
    probe: LogProbeResult | None
    direct: list[EvidenceRef]


def _verify_steps(plan: InvestigationPlanV4) -> tuple[list[_Round], list[HypothesisInstance]]:
    probes = {pr.probe_id: pr for pr in plan.probes}
    buckets = {
        p.prediction_id: ([r for r in p.support_refs if r.kind != "log_probe"],
                          [r for r in p.refute_refs if r.kind != "log_probe"])
        for h in plan.hypotheses for p in h.predictions
    }
    trace = []
    wall = calls = 0
    # Walk backwards so any pre-existing certified citations remain in the seed.
    for step in reversed(plan.steps):
        if not step.executed:
            continue
        probe = probes.get(step.probe_result_id)
        cutoff = plan.known_at
        direct = []
        meter = _METER.search(step.outcome_summary)
        if step.step_digest.startswith(INVESTIGATION_EDITION_V4 + ":") and not meter:
            raise ValueError("Missing execution meter on a planner step.")
        if meter:
            additions, count, elapsed, timestamp = meter.groups()
            cutoff = datetime.fromisoformat(timestamp)
            if cutoff.utcoffset() is None or cutoff > plan.known_at:
                raise ValueError("Invalid knowledge cutoff in investigation step.")
            if additions:
                for pid, counts in zip(step.discriminating_prediction_ids, additions.split(","), strict=True):
                    for bucket, n in zip(buckets[pid], counts.split("/"), strict=True):
                        amount = int(n)
                        if amount > len(bucket):
                            raise ValueError("Missing direct evidence for an investigation step.")
                        if amount:
                            direct.extend(bucket[-amount:])
                            del bucket[-amount:]
            fields = step.model_dump(mode="json", exclude={"step_digest"})
            if step.step_digest != _step_digest(fields, probe, direct):
                raise ValueError("Investigation step digest mismatch.")
            calls += int(count)
            wall += int(elapsed)
        elif step.action_kind == "llm_propose":
            calls += 1
        if probe or direct:
            if (probe and probe.coverage_proof.known_at > cutoff) or any(r.captured_at > cutoff for r in direct):
                raise ValueError("Step cited evidence later than its knowledge cutoff.")
            trace.append(_Round(step.round_number, cutoff, probe, direct))
        if probe:
            for h in plan.hypotheses:
                if h.status != "withdrawn" and any(_matches(probe, p) for p in h.predictions):
                    if h.hypothesis_id not in step.target_hypothesis_ids:
                        raise ValueError("A probe target is missing from its producer step.")
    if wall > plan.consumed.wall_ms or calls > plan.consumed.model_calls_used:
        raise ValueError("Under-reported investigation metering.")

    initial = []
    for h in plan.hypotheses:
        seed = [_with_refs(p.model_copy(update={"coverage_proof": None}), *buckets[p.prediction_id])
                for p in h.predictions]
        initial.append(h.model_copy(update={"predictions": seed, "status": _status(h, seed)}))
    return list(reversed(trace)), initial


def _verify_prediction(p: EvidencePrediction, probes: list[LogProbeResult]) -> None:
    # The frozen validators verify every linked receipt. Also check completeness:
    # removing both a citation and its link cannot make a matching result disappear.
    support = {r.record_id for r in p.support_refs if r.kind == "log_probe"}
    refute = {r.record_id for r in p.refute_refs if r.kind == "log_probe"}
    for probe in probes:
        if not _matches(probe, p):
            continue
        positive, negative = _probe_directions(probe, p)
        proof_only = (p.coverage_proof == probe.coverage_proof and not p.support_refs and not p.refute_refs
                      and probe.coverage_proof.absent_refutation_allowed)
        if positive and probe.probe_id not in support and not (proof_only and p.direction == "supported"):
            raise ValueError("Missing in-window supporting evidence.")
        if negative and probe.probe_id not in refute and not (proof_only and p.direction == "refuted"):
            raise ValueError("Missing in-window refuting evidence.")


def _verify_redirects(plan: InvestigationPlanV4, trace: list[_Round], initial: list[HypothesisInstance]) -> None:
    metered = {s.round_number for s in plan.steps if s.executed and _METER.search(s.outcome_summary)}
    for redirect in plan.redirects:
        if redirect.at_round in metered:
            body = redirect.model_dump(mode="json", exclude={"redirect_digest"})
            if redirect.redirect_digest != digest(body):
                raise ValueError("Investigation redirect digest mismatch.")

    state = plan.model_copy(update=dict(hypotheses=initial, probes=[], redirects=[], consumed=BudgetConsumption()))
    for action in trace:
        state.known_at = action.cutoff
        hypotheses, _ = _update_hypotheses(state, action.probe, action.direct)
        current = state.model_copy(update=dict(
            hypotheses=hypotheses, probes=state.probes + ([action.probe] if action.probe else []),
            consumed=BudgetConsumption(rounds_used=action.number),
        ))
        current.redirects = _redirects(current, state)
        state = current

    def pivots(redirects: list[InvestigationRedirect]) -> list[tuple]:
        return [(r.at_round, r.from_hypothesis_id, r.to_hypothesis_id, r.trigger_prediction_id,
                 r.trigger_evidence_direction) for r in redirects]

    if pivots(state.redirects) != pivots(plan.redirects):
        raise ValueError("Redirects disagree with the replayed hypothesis transitions.")


def verify_envelope_offline(payload: Json) -> InvestigationPlanV4:
    """Verify the original wire, replay all scoped evidence and audit the producer timeline."""
    if compute_investigation_digest(payload) != payload.get("envelope_digest"):
        raise ValueError("Invalid investigation envelope seal.")
    # This recursively checks receipt/proof digests, event roles, coverage and
    # scope, reference identity, budget floors, pause/proposal links and boundary.
    plan = InvestigationPlanV4.model_validate(payload)
    trace, initial = _verify_steps(plan)
    for h in plan.hypotheses:
        if h.status == "withdrawn":
            continue
        for p in h.predictions:
            _verify_prediction(p, plan.probes)
        if h.status != _status(h, h.predictions) and any(p.direction != "unobserved" for p in h.predictions):
            raise ValueError("Hypothesis status disagrees with its predictions.")
    _verify_redirects(plan, trace, initial)
    if plan.claim_pauses and plan.stopping_reason != "definition_amendment_required":
        raise ValueError("A supported defect must stop investigation for amendment.")
    return plan
