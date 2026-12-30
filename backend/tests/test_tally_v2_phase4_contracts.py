"""Frozen contract tests for Phase 4 (`phase4_investigation.py`) — R-P4-1 through R-P4-6 invariants."""
from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError
import pytest

from app.tally.contracts import digest
from app.tally.v2_contracts import (
    INVESTIGATION_EDITION_V4,
    BudgetConsumption,
    CausalClaimBoundary,
    ClaimPauseNotice,
    EvidencePrediction,
    EvidenceRef,
    HypothesisInstance,
    InvestigationBudget,
    InvestigationPlanV4,
    InvestigationRedirect,
    InvestigationStep,
    KnowledgeDiffChange,
    KnowledgeDiffPreview,
    LogCoverageProof,
    LogEventMatch,
    LogProbeResult,
    LogSourceBinding,
    MaterialUpdateRecord,
    MechanismTemplate,
    ModelingAmendmentProposal,
    compute_investigation_digest,
    compute_knowledge_diff_digest,
    compute_log_coverage_digest,
    compute_log_probe_digest,
    seal_investigation_plan,
)

T0 = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 1, 11, 0, 0, tzinfo=UTC)
KNOWN = datetime(2026, 1, 11, 2, 0, tzinfo=UTC)


def _coverage_proof(
    *,
    proof_id: str = "cov_a",
    binding_id: str = "log_a",
    source_id: str = "src_log_a",
    source_origin_id: str = "orig_log_a",
    independent: bool = True,
    obligation: bool = True,
    visibility: bool = True,
    closed_wm: bool = True,
    detection: bool = True,
    watermark: datetime | None = KNOWN,
    late_minutes: int = 60,
    scanned_rows: int = 10,
    matched_events: int = 0,
    support_events: int = 0,
    refute_events: int = 0,
    truncated: bool = False,
    gaps: list[str] | None = None,
    allowed_override: bool | None = None,
) -> LogCoverageProof:
    allowed = (
        allowed_override
        if allowed_override is not None
        else (obligation and visibility and closed_wm and detection and not truncated)
    )
    stmt_digest = digest(["SELECT", binding_id, source_id])
    proof_digest = compute_log_coverage_digest(
        proof_id=proof_id,
        binding_id=binding_id,
        source_id=source_id,
        source_origin_id=source_origin_id,
        independent_of_fact_sources=independent,
        window_start=T0,
        window_end=T1,
        known_at=KNOWN,
        late_minutes=late_minutes,
        watermark_utc=watermark,
        obligation_proven=obligation,
        visibility_proven=visibility,
        closed_watermark_proven=closed_wm,
        detection_capability_proven=detection,
        absent_refutation_allowed=allowed,
        scanned_rows=scanned_rows,
        matched_events=matched_events,
        support_events=support_events,
        refute_events=refute_events,
        truncated=truncated,
        statement_digest=stmt_digest,
    )
    return LogCoverageProof(
        proof_id=proof_id,
        binding_id=binding_id,
        source_id=source_id,
        source_origin_id=source_origin_id,
        independent_of_fact_sources=independent,
        window_start=T0,
        window_end=T1,
        known_at=KNOWN,
        late_minutes=late_minutes,
        watermark_utc=watermark,
        obligation_proven=obligation,
        visibility_proven=visibility,
        closed_watermark_proven=closed_wm,
        detection_capability_proven=detection,
        absent_refutation_allowed=allowed,
        scanned_rows=scanned_rows,
        matched_events=matched_events,
        support_events=support_events,
        refute_events=refute_events,
        truncated=truncated,
        statement_digest=stmt_digest,
        proof_digest=proof_digest,
        gaps=gaps if gaps is not None else ([] if allowed else ["覆盖前提不足"]),
    )


def _probe_result(
    *,
    probe_id: str = "probe_a",
    binding_id: str = "log_a",
    subject: str = "unit_01",
    events: list[LogEventMatch] | None = None,
    coverage_proof: LogCoverageProof | None = None,
    overlap_minutes: str | None = None,
) -> LogProbeResult:
    evs = events or []
    sup = sum(1 for e in evs if e.role == "support")
    ref = sum(1 for e in evs if e.role == "refute")
    cp = coverage_proof or _coverage_proof(
        proof_id=f"cov_{probe_id}",
        binding_id=binding_id,
        scanned_rows=max(10, len(evs)),
        matched_events=len(evs),
        support_events=sup,
        refute_events=ref,
    )
    rec = compute_log_probe_digest(
        probe_id=probe_id,
        binding_id=binding_id,
        subject=subject,
        coverage_proof=cp,
        events=evs,
        support_count=sup,
        refute_count=ref,
        overlap_minutes=overlap_minutes,
    )
    return LogProbeResult(
        probe_id=probe_id,
        binding_id=binding_id,
        subject=subject,
        coverage_proof=cp,
        events=evs,
        support_count=sup,
        refute_count=ref,
        overlap_minutes=overlap_minutes,
        receipt_digest=rec,
    )


def test_phase4_contract_layering_is_strictly_acyclic():
    path = Path(__file__).resolve().parents[1] / "app" / "tally" / "v2_contracts" / "phase4_investigation.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("app.tally.tae", "app.tally.tse", "app.tally.host")), (
                f"Forbidden runtime import in frozen contract: {mod}"
            )
            assert node.level <= 2


def test_four_condition_closed_coverage_refutation_gate():
    # All 4 conditions met + zero support events -> absent refutation allowed
    closed_cp = _coverage_proof()
    assert closed_cp.absent_refutation_allowed is True

    pred_refuted = EvidencePrediction(
        prediction_id="pred_a",
        hypothesis_id="h_a",
        subject="unit_01",
        target_role="site",
        window_start=T0,
        window_end=T1,
        expected_outcome="present",
        log_binding_id="log_a",
        direction="refuted",
        coverage_proof=closed_cp,
    )
    assert pred_refuted.direction == "refuted"

    # Drop ANY ONE of the 4 conditions -> absent_refutation_allowed MUST be False, and direction MUST stay unobserved
    for kwargs in (
        {"obligation": False},
        {"visibility": False},
        {"closed_wm": False, "watermark": T1},
        {"detection": False},
        {"truncated": True, "closed_wm": False},
    ):
        with pytest.raises(ValidationError):
            _coverage_proof(**kwargs, allowed_override=True)
        incomplete_cp = _coverage_proof(**kwargs)
        assert incomplete_cp.absent_refutation_allowed is False
        with pytest.raises(ValidationError):
            EvidencePrediction(
                prediction_id="pred_fail",
                hypothesis_id="h_a",
                subject="unit_01",
                target_role="site",
                window_start=T0,
                window_end=T1,
                expected_outcome="present",
                log_binding_id="log_a",
                direction="refuted",
                coverage_proof=incomplete_cp,
            )
        unobs = EvidencePrediction(
            prediction_id="pred_ok",
            hypothesis_id="h_a",
            subject="unit_01",
            target_role="site",
            window_start=T0,
            window_end=T1,
            expected_outcome="present",
            log_binding_id="log_a",
            direction="unobserved",
            coverage_proof=incomplete_cp,
        )
        assert unobs.direction == "unobserved"


def test_support_and_refutation_never_cancel_and_same_origin_never_inflates():
    ref1 = EvidenceRef(
        ref_id="r1",
        kind="log_probe",
        record_id="probe_1",
        source_origin_id="origin_x",
        independent_of_fact_sources=True,
        evidence_digest=digest("e1"),
        captured_at=KNOWN,
    )
    ref2 = EvidenceRef(
        ref_id="r2",
        kind="log_probe",
        record_id="probe_2",
        source_origin_id="origin_x",  # Same upstream origin!
        independent_of_fact_sources=True,
        evidence_digest=digest("e2"),
        captured_at=KNOWN,
    )
    # Same-origin copy must count as 1, never 2
    with pytest.raises(ValidationError):
        EvidencePrediction(
            prediction_id="p_dup",
            hypothesis_id="h1",
            subject="unit_01",
            target_role="site",
            window_start=T0,
            window_end=T1,
            expected_outcome="present",
            direction="supported",
            support_refs=[ref1, ref2],
            distinct_independent_origins=2,
        )
    ok_same = EvidencePrediction(
        prediction_id="p_dup",
        hypothesis_id="h1",
        subject="unit_01",
        target_role="site",
        window_start=T0,
        window_end=T1,
        expected_outcome="present",
        direction="supported",
        support_refs=[ref1, ref2],
        distinct_independent_origins=1,
    )
    assert ok_same.distinct_independent_origins == 1

    # Simultaneous support + refutation MUST be conflicted
    with pytest.raises(ValidationError):
        EvidencePrediction(
            prediction_id="p_conf",
            hypothesis_id="h1",
            subject="unit_01",
            target_role="site",
            window_start=T0,
            window_end=T1,
            expected_outcome="present",
            direction="supported",
            support_refs=[ref1],
            refute_refs=[ref2],
            distinct_independent_origins=1,
        )
    conflicted = EvidencePrediction(
        prediction_id="p_conf",
        hypothesis_id="h1",
        subject="unit_01",
        target_role="site",
        window_start=T0,
        window_end=T1,
        expected_outcome="present",
        direction="conflicted",
        support_refs=[ref1],
        refute_refs=[ref2],
        distinct_independent_origins=1,
    )
    assert conflicted.direction == "conflicted"


def test_full_investigation_envelope_redirect_and_tamper_refusal():
    # Probe A: closed-coverage zero events -> falsifies Hypothesis A
    probe_a = _probe_result(probe_id="probe_a", binding_id="log_a", subject="unit_01", events=[])
    # Probe B: verified support event -> confirms Hypothesis B
    ev_b = LogEventMatch(
        event_id="ev_b1",
        stream_digest=digest(["src_log_b", "events_b", "ev_b1"]),
        binding_id="log_b",
        source_id="src_log_b",
        source_origin_id="orig_log_b",
        subject="unit_01",
        status="confirmed_fault",
        role="support",
        start_utc=T0 + timedelta(hours=2),
        end_utc=T0 + timedelta(hours=5),
        known_at_utc=T0 + timedelta(hours=6),
        coordinate=("q_b", 0),
    )
    cp_b = _coverage_proof(
        proof_id="cov_probe_b",
        binding_id="log_b",
        source_id="src_log_b",
        source_origin_id="orig_log_b",
        scanned_rows=5,
        matched_events=1,
        support_events=1,
        refute_events=0,
    )
    probe_b = _probe_result(
        probe_id="probe_b",
        binding_id="log_b",
        subject="unit_01",
        events=[ev_b],
        coverage_proof=cp_b,
        overlap_minutes="180",
    )
    ref_b = EvidenceRef(
        ref_id="ref_b1",
        kind="log_probe",
        record_id="probe_b",
        source_origin_id="orig_log_b",
        independent_of_fact_sources=True,
        evidence_digest=probe_b.receipt_digest,
        captured_at=KNOWN,
    )
    pred_a = EvidencePrediction(
        prediction_id="pred_a",
        hypothesis_id="h_a",
        subject="unit_01",
        target_role="site",
        window_start=T0,
        window_end=T1,
        expected_outcome="present",
        discriminates_against=["h_b"],
        log_binding_id="log_a",
        direction="refuted",
        coverage_proof=probe_a.coverage_proof,
        distinct_independent_origins=0,
    )
    pred_b = EvidencePrediction(
        prediction_id="pred_b",
        hypothesis_id="h_b",
        subject="unit_01",
        target_role="site",
        window_start=T0,
        window_end=T1,
        expected_outcome="present",
        discriminates_against=["h_a"],
        log_binding_id="log_b",
        direction="supported",
        support_refs=[ref_b],
        coverage_proof=probe_b.coverage_proof,
        distinct_independent_origins=1,
    )
    h_a = HypothesisInstance(
        hypothesis_id="h_a",
        label="机制甲",
        proposition="对象在窗口内存在机制甲事件。",
        origin="driver_edge",
        status="refuted",
        subject="unit_01",
        metric_release_id="rel_1",
        predictions=[pred_a],
        alternative_hypothesis_ids=["h_b"],
    )
    h_b = HypothesisInstance(
        hypothesis_id="h_b",
        label="机制乙",
        proposition="对象在窗口内存在机制乙事件。",
        origin="llm_proposed",
        status="supported",
        subject="unit_01",
        metric_release_id="rel_1",
        predictions=[pred_b],
        alternative_hypothesis_ids=["h_a"],
    )
    steps = [
        InvestigationStep(
            step_index=0,
            round_number=1,
            action_kind="log_probe",
            target_hypothesis_ids=["h_a"],
            discriminating_prediction_ids=["pred_a"],
            expected_discriminating_pairs=1,
            estimated_cost=1,
            executed=True,
            probe_result_id="probe_a",
            outcome_summary="闭环覆盖下未见机制甲记录，排除机制甲。",
            step_digest=digest(["step", 0, "probe_a"]),
        ),
        InvestigationStep(
            step_index=1,
            round_number=2,
            action_kind="log_probe",
            target_hypothesis_ids=["h_b"],
            discriminating_prediction_ids=["pred_b"],
            expected_discriminating_pairs=1,
            estimated_cost=1,
            executed=True,
            probe_result_id="probe_b",
            outcome_summary="独立日志检出机制乙事件并验证覆盖。",
            step_digest=digest(["step", 1, "probe_b"]),
        ),
    ]
    redirect = InvestigationRedirect(
        redirect_id="redir_1",
        at_round=1,
        from_hypothesis_id="h_a",
        to_hypothesis_id="h_b",
        trigger_prediction_id="pred_a",
        trigger_evidence_direction="refuted",
        trigger_coverage_proof_id=probe_a.coverage_proof.proof_id,
        reason="机制甲在四条件闭环覆盖下无记录，自主转向核验机制乙。",
        redirect_digest=digest(["redir_1", "h_a", "h_b", probe_a.coverage_proof.proof_id]),
    )
    raw = {
        "edition": INVESTIGATION_EDITION_V4,
        "investigation_id": "inv_001",
        "plan_revision": 2,
        "parent_plan_revision": 1,
        "anchor_record_id": "rec_obs_1",
        "release_id": "rel_1",
        "subject": "unit_01",
        "window_start": T0.isoformat(),
        "window_end": T1.isoformat(),
        "known_at": KNOWN.isoformat(),
        "budget": InvestigationBudget().wire(),
        "consumed": BudgetConsumption(rounds_used=2, model_calls_used=2, queries_used=2, rows_read=15).wire(),
        "hypotheses": [h_a.wire(), h_b.wire()],
        "steps": [s.wire() for s in steps],
        "redirects": [redirect.wire()],
        "probes": [probe_a.wire(), probe_b.wire()],
        "material_updates": [],
        "claim_pauses": [],
        "amendment_proposals": [],
        "causal_boundary": CausalClaimBoundary().wire(),
        "stopping_reason": "confirmed",
        "stopping_explanation": "机制甲在闭环覆盖下被证伪，自主转向机制乙并获独立日志支持。",
        "unknown_alternatives_notice": "除已检查机制外，仍保留未知替代机制可能。",
    }
    plan = seal_investigation_plan(raw)
    assert plan.edition == INVESTIGATION_EDITION_V4
    assert len(plan.redirects) == 1
    assert InvestigationPlanV4.model_validate(plan.wire()).envelope_digest == plan.envelope_digest

    # Altered envelope without recomputing seal must fail closed
    tampered = dict(plan.wire())
    tampered["stopping_explanation"] = "修改后的说明"
    with pytest.raises(ValidationError):
        InvestigationPlanV4.model_validate(tampered)

    # Under-reported budget consumption (queries_used < len(probes)) must fail closed
    under_reported = dict(raw)
    under_reported["consumed"] = BudgetConsumption(rounds_used=2, model_calls_used=2, queries_used=1, rows_read=15).wire()
    with pytest.raises(ValidationError):
        seal_investigation_plan(under_reported)


def test_causal_boundary_three_materials_diff_and_templates():
    # Causal boundary forbids converting overlap duration to causal share or auto causal estimation
    with pytest.raises(ValidationError):
        CausalClaimBoundary(overlap_minutes_converted_to_share=True)
    with pytest.raises(ValidationError):
        CausalClaimBoundary(auto_causal_estimation_blocked=False)
    with pytest.raises(ValidationError):
        CausalClaimBoundary(unknown_mechanisms_retained=False)
    with pytest.raises(ValidationError):
        CausalClaimBoundary(claim_tier="causal_intervention", causal_intervention_allowed=True)

    # Three-material separation
    m1 = MaterialUpdateRecord(
        update_id="u1",
        kind="same_version_partition_completion",
        base_release_id="rel_1",
        target_release_id="rel_1",
        preserves_prior_comparison=True,
        triggers_recomputation="partition_only",
        summary="补充同版分区状态。",
    )
    m2 = MaterialUpdateRecord(
        update_id="u2",
        kind="late_arriving_evidence",
        base_release_id="rel_1",
        target_release_id="rel_1",
        prior_known_at=T1,
        new_known_at=KNOWN,
        preserves_prior_comparison=True,
        triggers_recomputation="hypothesis_update_only",
        summary="迟到机制日志更新假设判断，保留原数学贡献。",
    )
    m3 = MaterialUpdateRecord(
        update_id="u3",
        kind="cross_version_restatement",
        base_release_id="rel_1",
        target_release_id="rel_2",
        preserves_prior_comparison=False,
        triggers_recomputation="full_restatement",
        summary="按新发布版本重新核算并重述。",
    )
    assert (m1.kind, m2.kind, m3.kind) == (
        "same_version_partition_completion",
        "late_arriving_evidence",
        "cross_version_restatement",
    )
    with pytest.raises(ValidationError):
        MaterialUpdateRecord(
            update_id="u_bad",
            kind="late_arriving_evidence",
            base_release_id="rel_1",
            target_release_id="rel_2",
            prior_known_at=T1,
            new_known_at=KNOWN,
            preserves_prior_comparison=True,
            triggers_recomputation="hypothesis_update_only",
            summary="错误混合版本变更。",
        )

    # Three-way diff & selective invalidation
    ch = KnowledgeDiffChange(
        path="rule_layers.r1.predicate",
        change_kind="modified",
        base_value={"op": "eq", "value": "A"},
        local_value={"op": "eq", "value": "A"},
        proposed_value={"op": "in", "values": ["A", "B"]},
    )
    dd = compute_knowledge_diff_digest(
        preview_id="diff_1",
        base_release_id="rel_1",
        local_release_id="rel_1",
        proposal_id="prop_1",
        changes=[ch],
        invalidated_release_ids=["rel_1"],
        invalidated_record_ids=["rec_1"],
        preserved_record_ids=["rec_2"],
        local_exceptions_preserved=["ex_local_1"],
    )
    preview = KnowledgeDiffPreview(
        preview_id="diff_1",
        base_release_id="rel_1",
        local_release_id="rel_1",
        proposal_id="prop_1",
        changes=[ch],
        has_conflicts=False,
        invalidated_release_ids=["rel_1"],
        invalidated_record_ids=["rec_1"],
        preserved_record_ids=["rec_2"],
        local_exceptions_preserved=["ex_local_1"],
        diff_digest=dd,
    )
    assert preview.preserved_record_ids == ["rec_2"]
    with pytest.raises(ValidationError):
        KnowledgeDiffPreview(
            preview_id="diff_overlap",
            base_release_id="rel_1",
            local_release_id="rel_1",
            proposal_id="prop_1",
            changes=[ch],
            has_conflicts=False,
            invalidated_release_ids=["rel_1"],
            invalidated_record_ids=["rec_1"],
            preserved_record_ids=["rec_1"],
            local_exceptions_preserved=[],
            diff_digest=dd,
        )

    # Conditional mechanism template enforces never_default_conclusion & sanitized_no_client_facts
    tmpl = MechanismTemplate(
        template_id="tmpl_1",
        name="角色口径缺口核查模板",
        applicable_metric_kinds=["ratio", "sum"],
        preconditions=["存在未匹配角色记录"],
        discriminating_predictions=["检查有效区间边界日志"],
        evidence_acquisition_spec={"connector": "log_probe"},
        failure_conditions=["闭环覆盖下无映射变更记录"],
        approved_by="owner_1",
        approved_at=KNOWN,
    )
    assert tmpl.never_default_conclusion is True
    with pytest.raises(ValidationError):
        MechanismTemplate(
            template_id="tmpl_bad",
            name="错误模板",
            applicable_metric_kinds=["sum"],
            preconditions=["条件"],
            discriminating_predictions=["预测"],
            failure_conditions=["反例"],
            approved_by="owner_1",
            approved_at=KNOWN,
            never_default_conclusion=False,
        )

    # LogSourceBinding rejects overlapping support/refute statuses
    with pytest.raises(ValidationError):
        LogSourceBinding(
            binding_id="b1",
            source_id="s1",
            source_origin_id="o1",
            table="events",
            event_id_column="id",
            subject_column="subj",
            status_column="status",
            event_start_column="st",
            event_end_column="en",
            known_at_column="ka",
            support_statuses=["FAULT"],
            refute_statuses=["FAULT"],
        )

    # ClaimPauseNotice & ModelingAmendmentProposal
    ev_ref = EvidenceRef(
        ref_id="r_def",
        kind="control_check",
        record_id="ctrl_1",
        source_origin_id="orig_ctrl",
        independent_of_fact_sources=True,
        evidence_digest=digest("ctrl_1"),
        captured_at=KNOWN,
    )
    pause = ClaimPauseNotice(
        pause_id="pause_1",
        investigation_id="inv_1",
        release_id="rel_1",
        defect_hypothesis_id="h_def",
        affected_record_ids=["rec_1"],
        affected_claim_ids=["clm_1"],
        preserved_record_ids=["rec_2"],
        counterexample_refs=[ev_ref],
        reason="角色有效期口径存在边界缺失，暂停依赖声明。",
    )
    prop = ModelingAmendmentProposal(
        proposal_id="prop_1",
        investigation_id="inv_1",
        source_release_id="rel_1",
        target_object_id="obj_1",
        pause_id=pause.pause_id,
        defect_kind="role_mapping",
        original_rule_ref="relations.rel_role.validity",
        proposed_patch={"end_inclusive": False},
        counterexample_refs=[ev_ref],
        estimated_impact_summary="仅影响 1 条历史分析，其余 1 条保持不变。",
    )
    assert prop.status == "draft_proposal"
