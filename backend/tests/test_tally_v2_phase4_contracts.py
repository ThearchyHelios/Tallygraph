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
    window_start: datetime = T0,
    window_end: datetime = T1,
    known_at: datetime = KNOWN,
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
        window_start=window_start,
        window_end=window_end,
        known_at=known_at,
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
        window_start=window_start,
        window_end=window_end,
        known_at=known_at,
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


def _baseline_plan_raw() -> dict:
    probe_a = _probe_result(probe_id="probe_a", binding_id="log_a", subject="unit_01", events=[])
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
    return {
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


def test_four_condition_closed_coverage_refutation_gate_and_overlap_bounds():
    closed_cp = _coverage_proof()
    assert closed_cp.absent_refutation_allowed is True

    # Impossible overlap_minutes=1441 on an empty one-day probe must be refused
    with pytest.raises(ValidationError):
        _probe_result(probe_id="probe_bad_ov", binding_id="log_a", events=[], overlap_minutes="1441")
    with pytest.raises(ValidationError):
        _probe_result(probe_id="probe_bad_ov2", binding_id="log_a", events=[], overlap_minutes="1")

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
        source_origin_id="origin_x",
        independent_of_fact_sources=True,
        evidence_digest=digest("e2"),
        captured_at=KNOWN,
    )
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

    # Simultaneous support + refutation MUST be conflicted (also when coverage_proof shows both in same window)
    mixed_cp = _coverage_proof(
        proof_id="cov_mix",
        binding_id="log_b",
        scanned_rows=2,
        matched_events=2,
        support_events=1,
        refute_events=1,
    )
    with pytest.raises(ValidationError):
        EvidencePrediction(
            prediction_id="p_mix_bad",
            hypothesis_id="h1",
            subject="unit_01",
            target_role="site",
            window_start=T0,
            window_end=T1,
            expected_outcome="present",
            log_binding_id="log_b",
            direction="supported",
            support_refs=[ref1],
            coverage_proof=mixed_cp,
            distinct_independent_origins=1,
        )


def test_full_investigation_envelope_redirect_and_r1_hardening_invariants():
    raw = _baseline_plan_raw()
    plan = seal_investigation_plan(raw)
    assert plan.edition == INVESTIGATION_EDITION_V4
    assert len(plan.redirects) == 1
    assert InvestigationPlanV4.model_validate(plan.wire()).envelope_digest == plan.envelope_digest

    # 1) Altered envelope without recomputing seal must fail closed
    tampered = dict(plan.wire())
    tampered["stopping_explanation"] = "修改后的说明"
    with pytest.raises(ValidationError):
        InvestigationPlanV4.model_validate(tampered)

    # 2) Subject / release mismatch on hypothesis must be rejected
    bad_subj = _baseline_plan_raw()
    bad_subj["hypotheses"][1]["subject"] = "unit_02"
    bad_subj["hypotheses"][1]["predictions"][0]["subject"] = "unit_02"
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_subj)

    bad_rel = _baseline_plan_raw()
    bad_rel["hypotheses"][1]["metric_release_id"] = "rel_2"
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_rel)

    # 3) Jan 10 empty probe alone cannot refute a Jan 9 prediction; 02-05 event cannot support 10-24
    bad_win_abs = _baseline_plan_raw()
    bad_win_abs["window_start"] = (T0 - timedelta(days=1)).isoformat()
    bad_win_abs["hypotheses"][0]["predictions"][0]["window_start"] = (T0 - timedelta(days=1)).isoformat()
    bad_win_abs["hypotheses"][0]["predictions"][0]["window_end"] = T0.isoformat()
    bad_win_abs["hypotheses"][0]["predictions"][0]["coverage_proof"] = None
    bad_win_abs["hypotheses"][0]["predictions"][0]["refute_refs"] = [
        EvidenceRef(
            ref_id="ref_wrong_day",
            kind="log_probe",
            record_id="probe_a",
            source_origin_id="orig_log_a",
            independent_of_fact_sources=True,
            evidence_digest=bad_win_abs["probes"][0]["receipt_digest"],
            captured_at=KNOWN,
        ).wire()
    ]
    bad_win_abs["hypotheses"][0]["predictions"][0]["distinct_independent_origins"] = 1
    bad_win_abs["redirects"] = []
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_win_abs)

    bad_win_sup = _baseline_plan_raw()
    bad_win_sup["hypotheses"][1]["predictions"][0]["window_start"] = (T0 + timedelta(hours=10)).isoformat()
    bad_win_sup["hypotheses"][1]["predictions"][0]["window_end"] = T1.isoformat()
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_win_sup)

    # 4) Probe with support_count=1 & refute_count=1 cannot confirm via support_refs alone
    bad_mixed = _baseline_plan_raw()
    ev_sup = LogEventMatch.model_validate(bad_mixed["probes"][1]["events"][0])
    ev_ref = LogEventMatch(
        event_id="ev_b2",
        stream_digest=digest(["src_log_b", "events_b", "ev_b2"]),
        binding_id="log_b",
        source_id="src_log_b",
        source_origin_id="orig_log_b",
        subject="unit_01",
        status="cleared",
        role="refute",
        start_utc=T0 + timedelta(hours=3),
        end_utc=T0 + timedelta(hours=4),
        known_at_utc=T0 + timedelta(hours=6),
        coordinate=("q_b", 1),
    )
    cp_mix = _coverage_proof(
        proof_id="cov_probe_b",
        binding_id="log_b",
        source_id="src_log_b",
        source_origin_id="orig_log_b",
        scanned_rows=5,
        matched_events=2,
        support_events=1,
        refute_events=1,
    )
    probe_mix = _probe_result(
        probe_id="probe_b",
        binding_id="log_b",
        subject="unit_01",
        events=[ev_sup, ev_ref],
        coverage_proof=cp_mix,
        overlap_minutes="180",
    )
    bad_mixed["probes"][1] = probe_mix.wire()
    bad_mixed["hypotheses"][1]["predictions"][0]["coverage_proof"] = None
    bad_mixed["hypotheses"][1]["predictions"][0]["support_refs"][0]["evidence_digest"] = probe_mix.receipt_digest
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_mixed)

    # 5) Supported definition defect cannot close 'confirmed' without pause & amendment, nor cite bogus refs
    bad_def = _baseline_plan_raw()
    bad_def["hypotheses"][1]["is_definition_defect"] = True
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_def)

    # Valid supported defect with cited pause + linked amendment + definition_amendment_required succeeds
    good_def = _baseline_plan_raw()
    good_def["hypotheses"][1]["is_definition_defect"] = True
    good_ref = good_def["hypotheses"][1]["predictions"][0]["support_refs"][0]
    pause = ClaimPauseNotice(
        pause_id="pause_def_1",
        investigation_id="inv_001",
        release_id="rel_1",
        defect_hypothesis_id="h_b",
        affected_record_ids=["rec_obs_1"],
        affected_claim_ids=["clm_1"],
        preserved_record_ids=["rec_obs_2"],
        counterexample_refs=[EvidenceRef.model_validate(good_ref)],
        reason="定义口径缺陷导致统计偏差，暂停受影响声明。",
    )
    prop = ModelingAmendmentProposal(
        proposal_id="prop_def_1",
        investigation_id="inv_001",
        source_release_id="rel_1",
        target_object_id="obj_1",
        pause_id=pause.pause_id,
        defect_kind="qualification_rule",
        original_rule_ref="rules.r1",
        proposed_patch={"op": "in", "values": ["A", "B"]},
        counterexample_refs=[EvidenceRef.model_validate(good_ref)],
        estimated_impact_summary="仅影响 rec_obs_1，保留 rec_obs_2。",
    )
    good_def["claim_pauses"] = [pause.wire()]
    good_def["amendment_proposals"] = [prop.wire()]
    good_def["stopping_reason"] = "definition_amendment_required"
    sealed_def = seal_investigation_plan(good_def)
    assert sealed_def.stopping_reason == "definition_amendment_required"

    # Nonexistent / future probe cited in pause/proposal must fail closed
    bad_def_ref = dict(good_def)
    bogus_ref = EvidenceRef(
        ref_id="ref_ghost",
        kind="log_probe",
        record_id="probe_nonexistent",
        source_origin_id="orig_x",
        independent_of_fact_sources=True,
        evidence_digest=digest("ghost"),
        captured_at=KNOWN + timedelta(hours=1),
    ).wire()
    bad_def_ref["claim_pauses"] = [{**pause.wire(), "counterexample_refs": [bogus_ref]}]
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_def_ref)

    # 6) Executed llm_propose with model_calls_used=0 or max_model_calls=0 must fail closed
    bad_llm = _baseline_plan_raw()
    bad_llm["budget"]["max_model_calls"] = 0
    bad_llm["consumed"]["model_calls_used"] = 0
    bad_llm["steps"].append(
        InvestigationStep(
            step_index=2,
            round_number=2,
            action_kind="llm_propose",
            target_hypothesis_ids=["h_b"],
            executed=True,
            outcome_summary="生成补充假设。",
            step_digest=digest(["step", 2, "llm"]),
        ).wire()
    )
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_llm)

    # 7) Round-1 redirect cannot be triggered by a Round-2 probe (even if a Round-1 non-log_probe step carries probe_a)
    bad_timing = _baseline_plan_raw()
    bad_timing["steps"][0]["round_number"] = 2
    bad_timing["redirects"][0]["at_round"] = 1
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_timing)

    with pytest.raises(ValidationError):
        InvestigationStep(
            step_index=0,
            round_number=1,
            action_kind="human_clarify",
            target_hypothesis_ids=["h_a"],
            executed=True,
            probe_result_id="probe_a",
            outcome_summary="非法绑定探测。",
            step_digest=digest(["step", "bad", "probe_a"]),
        )

    # 7b) expected_outcome='absent' cannot do a proof-only Round-1 refutation while actual refuting probe is Round 2
    bad_absent_redir = _baseline_plan_raw()
    bad_absent_redir["hypotheses"][0]["predictions"][0]["expected_outcome"] = "absent"
    ev_forbid = LogEventMatch(
        event_id="ev_a_forbid",
        stream_digest=digest(["src_log_a2", "events_a2", "ev_a_forbid"]),
        binding_id="log_a",
        source_id="src_log_a2",
        source_origin_id="orig_log_a2",
        subject="unit_01",
        status="forbidden",
        role="refute",
        start_utc=T0 + timedelta(hours=1),
        end_utc=T0 + timedelta(hours=2),
        known_at_utc=T0 + timedelta(hours=3),
        coordinate=("q_a2", 0),
    )
    cp_a2 = _coverage_proof(
        proof_id="cov_probe_a2",
        binding_id="log_a",
        source_id="src_log_a2",
        source_origin_id="orig_log_a2",
        scanned_rows=2,
        matched_events=1,
        support_events=0,
        refute_events=1,
    )
    probe_a2 = _probe_result(
        probe_id="probe_a2",
        binding_id="log_a",
        subject="unit_01",
        events=[ev_forbid],
        coverage_proof=cp_a2,
    )
    ref_a2 = EvidenceRef(
        ref_id="ref_a2",
        kind="log_probe",
        record_id="probe_a2",
        source_origin_id="orig_log_a2",
        independent_of_fact_sources=True,
        evidence_digest=probe_a2.receipt_digest,
        captured_at=KNOWN,
    )
    bad_absent_redir["probes"].append(probe_a2.wire())
    bad_absent_redir["consumed"]["queries_used"] = 3
    bad_absent_redir["consumed"]["rows_read"] = 20
    bad_absent_redir["steps"].append(
        InvestigationStep(
            step_index=2,
            round_number=2,
            action_kind="log_probe",
            target_hypothesis_ids=["h_a"],
            discriminating_prediction_ids=["pred_a"],
            executed=True,
            probe_result_id="probe_a2",
            outcome_summary="第2轮检出违禁事件。",
            step_digest=digest(["step", 2, "probe_a2"]),
        ).wire()
    )
    bad_absent_redir["hypotheses"][0]["predictions"][0]["refute_refs"] = [ref_a2.wire()]
    bad_absent_redir["hypotheses"][0]["predictions"][0]["distinct_independent_origins"] = 1
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_absent_redir)

    # 7c) Conflicted redirect MUST cite BOTH support and refute refs available by at_round
    bad_conf_redir = _baseline_plan_raw()
    ev_a_sup = LogEventMatch(
        event_id="ev_a_sup",
        stream_digest=digest(["src_log_a", "events_a", "ev_a_sup"]),
        binding_id="log_a",
        source_id="src_log_a",
        source_origin_id="orig_log_a",
        subject="unit_01",
        status="fault",
        role="support",
        start_utc=T0 + timedelta(hours=1),
        end_utc=T0 + timedelta(hours=2),
        known_at_utc=T0 + timedelta(hours=3),
        coordinate=("q_a", 0),
    )
    cp_a_sup = _coverage_proof(
        proof_id="cov_probe_a",
        binding_id="log_a",
        scanned_rows=2,
        matched_events=1,
        support_events=1,
        refute_events=0,
    )
    probe_a_sup = _probe_result(
        probe_id="probe_a",
        binding_id="log_a",
        subject="unit_01",
        events=[ev_a_sup],
        coverage_proof=cp_a_sup,
        overlap_minutes="60",
    )
    ref_a_sup = EvidenceRef(
        ref_id="ref_a_sup",
        kind="log_probe",
        record_id="probe_a",
        source_origin_id="orig_log_a",
        independent_of_fact_sources=True,
        evidence_digest=probe_a_sup.receipt_digest,
        captured_at=KNOWN,
    )
    bad_conf_redir["probes"][0] = probe_a_sup.wire()
    bad_conf_redir["probes"].append(probe_a2.wire())
    bad_conf_redir["consumed"]["queries_used"] = 3
    bad_conf_redir["consumed"]["rows_read"] = 20
    bad_conf_redir["steps"].append(
        InvestigationStep(
            step_index=2,
            round_number=2,
            action_kind="log_probe",
            target_hypothesis_ids=["h_a"],
            discriminating_prediction_ids=["pred_a"],
            executed=True,
            probe_result_id="probe_a2",
            outcome_summary="第2轮检出反驳事件。",
            step_digest=digest(["step", 2, "probe_a2_conf"]),
        ).wire()
    )
    bad_conf_redir["hypotheses"][0]["status"] = "conflicted"
    bad_conf_redir["hypotheses"][0]["predictions"][0]["direction"] = "conflicted"
    bad_conf_redir["hypotheses"][0]["predictions"][0]["coverage_proof"] = None
    bad_conf_redir["hypotheses"][0]["predictions"][0]["support_refs"] = [ref_a_sup.wire()]
    bad_conf_redir["hypotheses"][0]["predictions"][0]["refute_refs"] = [ref_a2.wire()]
    bad_conf_redir["hypotheses"][0]["predictions"][0]["distinct_independent_origins"] = 2
    bad_conf_redir["stopping_reason"] = "conflict_requires_review"
    bad_conf_redir["redirects"][0] = InvestigationRedirect(
        redirect_id="redir_conf_bad",
        at_round=1,
        from_hypothesis_id="h_a",
        to_hypothesis_id="h_b",
        trigger_prediction_id="pred_a",
        trigger_evidence_direction="conflicted",
        trigger_evidence_refs=[ref_a_sup],
        reason="只引用支持单边即声称冲突改向。",
        redirect_digest=digest(["redir_conf_bad", "h_a", "h_b"]),
    ).wire()
    with pytest.raises(ValidationError):
        seal_investigation_plan(bad_conf_redir)
    # Citing both sides at round 2 (after probe_a2 ran) succeeds cleanly
    bad_conf_redir["redirects"][0] = InvestigationRedirect(
        redirect_id="redir_conf_ok",
        at_round=2,
        from_hypothesis_id="h_a",
        to_hypothesis_id="h_b",
        trigger_prediction_id="pred_a",
        trigger_evidence_direction="conflicted",
        trigger_evidence_refs=[ref_a_sup, ref_a2],
        reason="第2轮形成正反双方冲突证据后改向。",
        redirect_digest=digest(["redir_conf_ok", "h_a", "h_b"]),
    ).wire()
    assert seal_investigation_plan(bad_conf_redir).redirects[0].redirect_id == "redir_conf_ok"

    # 8) Under-reported queries_used < len(probes) must fail closed
    under_reported = _baseline_plan_raw()
    under_reported["consumed"] = BudgetConsumption(rounds_used=2, model_calls_used=2, queries_used=1, rows_read=15).wire()
    with pytest.raises(ValidationError):
        seal_investigation_plan(under_reported)


def test_causal_boundary_three_materials_diff_and_templates():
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

    # Three-way diff MUST derive conflict from (base=1, local=2, proposed=3) and distinguish bool vs int
    with pytest.raises(ValidationError):
        KnowledgeDiffChange(
            path="rules.threshold",
            change_kind="modified",
            base_value=1,
            local_value=2,
            proposed_value=3,
        )
    with pytest.raises(ValidationError):
        KnowledgeDiffChange(
            path="rules.flag",
            change_kind="modified",
            base_value=1,
            local_value=True,
            proposed_value=2,
        )
    conf_ch = KnowledgeDiffChange(
        path="rules.threshold",
        change_kind="conflict",
        base_value=1,
        local_value=2,
        proposed_value=3,
        conflict_reason="本地例外已改为 2，提案要求改为 3。",
    )
    ch = KnowledgeDiffChange(
        path="rule_layers.r1.predicate",
        change_kind="modified",
        base_value={"op": "eq", "value": "A"},
        local_value={"op": "eq", "value": "A"},
        proposed_value={"op": "in", "values": ["A", "B"]},
    )
    dd_conf = compute_knowledge_diff_digest(
        preview_id="diff_conf",
        base_release_id="rel_1",
        local_release_id="rel_1",
        proposal_id="prop_1",
        changes=[conf_ch],
        invalidated_release_ids=["rel_1"],
        invalidated_record_ids=["rec_1"],
        preserved_record_ids=["rec_2"],
        local_exceptions_preserved=["ex_local_1"],
    )
    with pytest.raises(ValidationError):
        KnowledgeDiffPreview(
            preview_id="diff_conf",
            base_release_id="rel_1",
            local_release_id="rel_1",
            proposal_id="prop_1",
            changes=[conf_ch],
            has_conflicts=False,
            invalidated_release_ids=["rel_1"],
            invalidated_record_ids=["rec_1"],
            preserved_record_ids=["rec_2"],
            local_exceptions_preserved=["ex_local_1"],
            diff_digest=dd_conf,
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
