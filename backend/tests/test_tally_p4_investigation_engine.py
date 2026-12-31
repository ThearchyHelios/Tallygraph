"""Phase 4 investigation, evidence replay, conditional candidates and amendment preview."""
from __future__ import annotations

import socket
import sqlite3
from datetime import timedelta

import pytest

from app.tally.contracts import digest
from app.tally.tae.investigation_v4 import InvestigationPlannerV4, build_model_step, verify_envelope_offline
from app.tally.tae.mechanisms import MechanismTemplateRegistry, draft_hypothesis_from_template, match_templates
from app.tally.tsm.diff_v4 import compute_three_way_diff, preview_amendment_impact
from app.tally.v2_contracts import (
    INVESTIGATION_EDITION_V4,
    BudgetConsumption,
    CausalClaimBoundary,
    EvidencePrediction,
    EvidenceRef,
    HypothesisInstance,
    InvestigationBudget,
    InvestigationPlanner,
    KnowledgeDiffPreview,
    LogEventMatch,
    MaterialUpdateRecord,
    MechanismTemplate,
    compute_investigation_digest,
    seal_investigation_plan,
)
from tests.test_tally_v2_phase4_contracts import (
    KNOWN, T0, T1, _baseline_plan_raw, _coverage_proof, _probe_result,
)

PLANNER = InvestigationPlannerV4()
HOUR = timedelta(hours=1)


def _hyp(name, *, outcome="present", against=(), origin="driver_edge", defect=False,
         binding=True, prerequisites=True, start=T0, end=T1):
    p = EvidencePrediction(
        prediction_id="p_" + name, hypothesis_id=name, subject="unit_01", target_role="role",
        window_start=start, window_end=end, expected_outcome=outcome, discriminates_against=list(against),
        log_binding_id=("log_" + name if binding is True else binding),
    )
    return HypothesisInstance(
        hypothesis_id=name, label=name, proposition=f"Test hypothesis {name}", origin=origin,
        subject=p.subject, metric_release_id="rel_1", predictions=[p], is_definition_defect=defect,
        preconditions_met=prerequisites,
    )


def _plan(*hypotheses, budget=None, known=KNOWN):
    return PLANNER.initialize(
        investigation_id="case_1", subject="unit_01", release_id="rel_1", anchor_record_id="parent",
        window_start=T0, window_end=T1, known_at=known, hypotheses=list(hypotheses), budget=budget,
    )


def _probe(name, *roles, seq=0, start=T0, end=T1, known=KNOWN, intervals=None, **kwargs):
    bid = "log_" + name
    pid = f"probe_{name}_{seq}"
    proof = _coverage_proof(
        proof_id="proof_" + pid, binding_id=bid, window_start=start, window_end=end, known_at=known,
        matched_events=len(roles), support_events=roles.count("support"), refute_events=roles.count("refute"),
        **kwargs,
    )
    events = []
    for i, role in enumerate(roles):
        a, b = intervals[i] if intervals else (start, end)
        events.append(LogEventMatch(
            event_id=f"e_{i}", stream_digest=digest([name, i]), binding_id=bid, source_id=proof.source_id,
            source_origin_id=proof.source_origin_id, subject="unit_01", status=role, role=role,
            start_utc=a, end_utc=b, known_at_utc=known, coordinate=("q", i),
        ))
    return _probe_result(probe_id=pid, binding_id=bid, events=events, coverage_proof=proof)


def _citation(ref_id, source="source", independent=True):
    return EvidenceRef(
        ref_id=ref_id, kind="document_citation", record_id="doc_reference",
        source_origin_id=source, independent_of_fact_sources=independent,
        evidence_digest=digest(ref_id), captured_at=KNOWN,
    )


def _pivot():
    plan = _plan(_hyp("a", against=["b"]), _hyp("b", against=["a"]))
    first = PLANNER.advance(plan, probe_result=_probe("a"), wall_ms_delta=51, model_calls_delta=1)
    return PLANNER.advance(first, probe_result=_probe("b", "support"), wall_ms_delta=32)


def test_selects_approved_checks_then_distinct_decision_pairs_per_cost():
    assert isinstance(PLANNER, InvestigationPlanner)
    a = _hyp("a", against=["c", "copy", "d"])
    b = _hyp("b", against=["a", "d"])
    c = _hyp("c")
    copy = _hyp("copy", binding="log_c")
    d = _hyp("d")
    defect = _hyp("z", origin="definition_defect", defect=True)
    plan = _plan(c, a, copy, d, b, defect)
    assert plan.edition == INVESTIGATION_EDITION_V4
    assert plan.plan_revision == 1 and plan.parent_plan_revision is None
    assert plan.consumed == BudgetConsumption()
    assert PLANNER.select_next_action(plan).target_hypothesis_ids == ["z"]
    after = PLANNER.advance(plan, probe_result=_probe("z"))
    selected = PLANNER.select_next_action(after)
    assert selected.target_hypothesis_ids == ["a"]
    assert selected.expected_discriminating_pairs == 2
    assert not selected.executed and selected.estimated_cost == 1
    assert after.redirects[0].to_hypothesis_id == "a"
    assert PLANNER.select_next_action(_plan(b, d, c, copy, a)).target_hypothesis_ids == ["a"]

    # b closes earlier. Its two pairs beat the same two pairs at twice the cost.
    b.predictions[0].window_end = T1 - HOUR
    earlier = _plan(a, b, c, copy, d, known=T1 - HOUR)
    assert PLANNER.select_next_action(earlier).target_hypothesis_ids == ["b"]
    for check in (_hyp("z", origin="data_quality"), _hyp("z", prerequisites=False)):
        assert PLANNER.select_next_action(_plan(a, b, c, copy, d, check)).target_hypothesis_ids == ["z"]


def test_coalesces_shared_read_and_skips_observed_predictions():
    plan = _plan(_hyp("a", against=["b"]), _hyp("b", binding="log_a", against=["a"]),
                 _hyp("c", outcome="absent", binding="log_a"))
    step = PLANNER.select_next_action(plan)
    assert step.expected_discriminating_pairs == 1
    assert step.discriminating_prediction_ids == ["p_a", "p_b", "p_c"]
    result = PLANNER.advance(plan, probe_result=_probe("a"))
    assert result.consumed.queries_used == 1
    assert [h.status for h in result.hypotheses] == ["refuted", "refuted", "supported"]
    assert result.stopping_reason == "confirmed"
    assert PLANNER.select_next_action(result) is None
    assert verify_envelope_offline(result.wire()) == result


def test_two_round_automatic_redirection_budget_and_offline_replay(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected I/O")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    plan = _pivot()
    assert plan.plan_revision == 3 and plan.parent_plan_revision == 2
    assert plan.consumed == BudgetConsumption(
        rounds_used=2, queries_used=2, rows_read=20, wall_ms=83, model_calls_used=1,
    )
    assert plan.stopping_reason == "confirmed" and plan.stopping_explanation
    assert [s.probe_result_id for s in plan.steps] == ["probe_a_0", "probe_b_0"]
    assert all(s.action_kind == "log_probe" and s.executed for s in plan.steps)
    assert [s.round_number for s in plan.steps] == [1, 2]
    assert [h.status for h in plan.hypotheses] == ["refuted", "supported"]
    red, = plan.redirects
    assert red.at_round == 1 and red.from_hypothesis_id == "a" and red.to_hypothesis_id == "b"
    assert red.trigger_evidence_direction == "refuted" and red.trigger_prediction_id == "p_a"
    assert red.trigger_coverage_proof_id == plan.probes[0].coverage_proof.proof_id
    assert plan.causal_boundary == CausalClaimBoundary()
    assert plan.unknown_alternatives_notice
    assert PLANNER.verify_envelope_offline(plan.wire()).wire() == plan.wire() == _pivot().wire()
    # Independent contract producers may cite a closed proof without a direct event.
    fixture = seal_investigation_plan(_baseline_plan_raw())
    assert verify_envelope_offline(fixture.wire()) == fixture


@pytest.mark.parametrize("outcome", ["present", "absent"])
@pytest.mark.parametrize("open_condition", [
    dict(obligation=False), dict(visibility=False), dict(closed_wm=False, watermark=T1),
    dict(detection=False), dict(truncated=True, closed_wm=False),
])
def test_missing_any_closure_condition_never_decides_absence(outcome, open_condition):
    plan = _plan(_hyp("a", outcome=outcome))
    result = PLANNER.advance(plan, probe_result=_probe("a", **open_condition))
    p = result.hypotheses[0].predictions[0]
    assert p.coverage_proof.gaps and not p.coverage_proof.absent_refutation_allowed
    assert p.direction == "unobserved" and not p.support_refs and not p.refute_refs
    assert result.stopping_reason == "evidence_unavailable"
    assert PLANNER.select_next_action(result) is None


@pytest.mark.parametrize(("outcome", "direction"), [("present", "refuted"), ("absent", "supported")])
def test_closed_proof_is_scoped_to_prediction_and_requires_full_coverage(outcome, direction):
    plan = _plan(_hyp("a", start=T0 + HOUR, end=T1 - HOUR, outcome=outcome))
    # Both events touch an endpoint only. Probe-level role counts must not leak in.
    wide = _probe("a", "refute", "support", intervals=[(T0, T0 + HOUR), (T1 - HOUR, T1)])
    result = PLANNER.advance(plan, probe_result=wide)
    assert result.hypotheses[0].predictions[0].direction == direction
    assert verify_envelope_offline(result.wire()) == result

    partial = PLANNER.advance(plan, probe_result=_probe("a", start=T0 + 2 * HOUR))
    p = partial.hypotheses[0].predictions[0]
    assert p.direction == "unobserved" and p.coverage_proof is None
    assert PLANNER.select_next_action(partial).action_kind == "log_probe"
    present = PLANNER.advance(partial, probe_result=_probe("a", "support", seq=1, end=T0 + 2 * HOUR))
    assert present.hypotheses[0].status == ("supported" if outcome == "present" else "refuted")


def test_disjoint_receipt_is_metered_but_does_not_settle_a_prediction():
    plan = _plan(_hyp("a", start=T0 + HOUR))
    wrong_window = _probe("a", "support", end=T0 + HOUR, intervals=[(T0, T1)])
    after = PLANNER.advance(plan, probe_result=wrong_window)
    assert after.hypotheses == plan.hypotheses
    assert after.consumed.queries_used == 1 and after.probes == [wrong_window]
    assert verify_envelope_offline(after.wire()) == after


def test_conflicting_roles_cite_both_directions_and_pivot_then_require_review():
    plan = _plan(_hyp("a"), _hyp("b"))
    mixed = _probe("a", "support", "refute", visibility=False)
    result = PLANNER.advance(plan, probe_result=mixed)
    p = result.hypotheses[0].predictions[0]
    assert p.direction == "conflicted" and p.distinct_independent_origins == 1
    assert p.support_refs[0].ref_id != p.refute_refs[0].ref_id
    red, = result.redirects
    assert red.trigger_evidence_direction == "conflicted"
    assert red.trigger_evidence_refs == p.support_refs + p.refute_refs
    assert red.trigger_coverage_proof_id is None
    assert PLANNER.select_next_action(result).target_hypothesis_ids == ["b"]
    done = PLANNER.advance(result, probe_result=_probe("b", "support"))
    assert done.stopping_reason == "conflict_requires_review"
    assert verify_envelope_offline(done.wire()) == done


def test_later_support_does_not_erase_foreign_proof_only_refutation():
    previous = seal_investigation_plan(_baseline_plan_raw())
    result = PLANNER.advance(previous, probe_result=_probe("a", "support", seq=2))
    p = result.hypotheses[0].predictions[0]
    assert p.direction == "conflicted"
    assert p.refute_refs[0].record_id == previous.probes[0].probe_id
    assert result.stopping_reason == "conflict_requires_review"
    assert verify_envelope_offline(result.wire()) == result
    assert previous.hypotheses[0].predictions[0].refute_refs == [] and previous.redirects


def test_late_conflict_supersedes_a_prior_pivot_only_in_the_new_revision():
    old = PLANNER.advance(_plan(_hyp("a"), _hyp("b")), probe_result=_probe("a"))
    late = _material("late_arriving_evidence")
    result = PLANNER.advance(old, probe_result=_probe("a", "support", seq=2, known=KNOWN + HOUR),
                             material_update=late)
    assert old.redirects[0].trigger_evidence_direction == "refuted"
    assert old.redirects[0].at_round == 1
    assert result.redirects[0].trigger_evidence_direction == "conflicted"
    assert result.redirects[0].at_round == 2
    assert len(result.redirects[0].trigger_evidence_refs) == 2
    assert result.steps[:1] == old.steps
    assert verify_envelope_offline(result.wire()) == result


def test_multiple_predictions_partial_support_preconditions_and_conflict():
    h = _hyp("a")
    other = _hyp("b").predictions[0].model_copy(update={"hypothesis_id": "a"})
    h.predictions.append(other)
    partial = PLANNER.advance(_plan(h, _hyp("c")), probe_result=_probe("a", "support"))
    assert partial.hypotheses[0].status == "active"
    assert PLANNER.select_next_action(partial).discriminating_prediction_ids == ["p_b"]
    conflict = PLANNER.advance(partial, probe_result=_probe("b", "refute"))
    assert conflict.hypotheses[0].status == "conflicted"
    assert conflict.redirects[0].at_round == 2
    assert conflict.redirects[0].trigger_prediction_id == "p_b"
    assert conflict.redirects[0].to_hypothesis_id == "c"
    assert verify_envelope_offline(conflict.wire()) == conflict

    pending = PLANNER.advance(_plan(_hyp("z", prerequisites=False)), probe_result=_probe("z", "support"))
    assert pending.hypotheses[0].status == "deferred"
    assert pending.stopping_reason == "evidence_unavailable"


def test_direct_citations_have_explicit_scope_no_summary_inference_or_origin_inflation():
    plan = _plan(_hyp("a", binding=None), _hyp("b"))
    refs = [_citation("support:p_a:1"), _citation("support:p_a:2"),
            _citation("support:p_a:3", "original", False), _citation("refute:p_a:4", "second")]
    result = PLANNER.advance(plan, evidence_refs=refs)
    p = result.hypotheses[0].predictions[0]
    assert p.distinct_independent_origins == 2 and p.direction == "conflicted"
    assert result.redirects[0].trigger_evidence_refs == refs
    assert result.hypotheses[1].status == "active" and result.consumed.queries_used == 0
    assert verify_envelope_offline(result.wire()) == result
    for invalid in ([_citation("unscoped")], [refs[0], refs[0]], [_citation("support:unknown:1")]):
        with pytest.raises(ValueError):
            PLANNER.advance(plan, evidence_refs=invalid)
    with pytest.raises(ValueError):
        PLANNER.advance(_plan(_hyp("a", outcome="absent")), evidence_refs=refs)


def test_external_citations_and_probes_replay_their_own_rounds():
    # A document can contradict a measured threshold or a non-log assertion.
    # It cannot establish the absence of a log event.
    plan = _plan(_hyp("a", outcome="threshold_exceeded"), _hyp("b", binding=None), _hyp("c"))
    first = PLANNER.advance(plan, probe_result=_probe("a", "support"), evidence_refs=[
        _citation("support:p_a:1"), _citation("refute:p_b:1"),
    ])
    assert first.redirects[0].from_hypothesis_id == "b"
    second = PLANNER.advance(first, evidence_refs=[_citation("refute:p_a:2")])
    assert [r.at_round for r in second.redirects] == [1, 2]
    assert second.hypotheses[0].status == "conflicted"
    assert verify_envelope_offline(second.wire()) == second
    changed = second.wire()
    redirect = changed["redirects"][1]
    redirect["at_round"] = 1
    redirect["redirect_digest"] = digest({k: v for k, v in redirect.items() if k != "redirect_digest"})
    with pytest.raises(ValueError):
        verify_envelope_offline(seal_investigation_plan(changed).wire())


@pytest.mark.parametrize(("cap", "limit", "kwargs"), [
    ("max_rounds", 1, {}), ("max_queries", 1, {}), ("max_rows", 10, {}),
    ("max_wall_ms", 1000, {"wall_ms_delta": 1000}),
])
def test_hard_resource_caps_stop_pending_work(cap, limit, kwargs):
    plan = _plan(_hyp("a"), _hyp("b"), budget=InvestigationBudget(**{cap: limit}))
    result = PLANNER.advance(plan, probe_result=_probe("a"), **kwargs)
    assert result.stopping_reason == "budget_exhausted"
    assert PLANNER.select_next_action(result) is None
    with pytest.raises(ValueError):
        PLANNER.advance(result, probe_result=_probe("b"))


def test_budget_accounting_is_strict_and_cannot_credit_back_usage():
    with pytest.raises(ValueError):
        _plan(_hyp("a"), _hyp("b"), budget=InvestigationBudget(max_hypotheses=1))
    budget = InvestigationBudget(max_model_calls=0, max_wall_ms=1000, max_rows=11)
    plan = _plan(_hyp("a"), budget=budget)
    assert PLANNER.select_next_action(plan) is not None
    for deltas in (dict(model_calls_delta=1), dict(wall_ms_delta=1001), dict(wall_ms_delta=-1),
                   dict(model_calls_delta=-1), dict(wall_ms_delta=False)):
        with pytest.raises(ValueError):
            PLANNER.advance(plan, probe_result=_probe("a"), **deltas)
    with pytest.raises(ValueError):
        PLANNER.advance(plan, probe_result=_probe("a", scanned_rows=12))
    assert PLANNER.advance(plan, probe_result=_probe("a")).stopping_reason == "refuted"
    assert PLANNER.advance(plan).stopping_reason == "evidence_unavailable"
    assert plan.consumed == BudgetConsumption() and not plan.steps


def _defect():
    plan = _plan(_hyp("a", origin="definition_defect", defect=True), _hyp("b"))
    return PLANNER.advance(
        plan, probe_result=_probe("a", "support"),
        pause_affected_records=["parent", "derived"], pause_affected_claims=["claim"],
        pause_preserved_records=["unrelated"], amendment_target_object_id="metric",
        amendment_defect_kind="role_mapping", amendment_original_rule_ref="rules.mapping",
        amendment_proposed_patch={"rules": {"mapping": "new"}},
    )


def test_definition_defect_pauses_only_dependencies_and_links_cited_draft():
    result = _defect()
    assert result.stopping_reason == "definition_amendment_required"
    assert PLANNER.select_next_action(result) is None
    notice, = result.claim_pauses
    proposal, = result.amendment_proposals
    assert notice.affected_record_ids == ["parent", "derived"] and notice.affected_claim_ids == ["claim"]
    assert notice.preserved_record_ids == ["unrelated"] and notice.status == "paused"
    assert notice.counterexample_refs == proposal.counterexample_refs == result.hypotheses[0].predictions[0].support_refs
    assert proposal.pause_id == notice.pause_id and proposal.status == "draft_proposal"
    assert proposal.target_object_id == "metric" and proposal.defect_kind == "role_mapping"
    assert proposal.original_rule_ref == "rules.mapping" and proposal.proposed_patch == {"rules": {"mapping": "new"}}
    assert verify_envelope_offline(result.wire()) == result

    # Closed confirmation of predicted absence also has a citable receipt.
    plan = _plan(_hyp("a", origin="data_quality", defect=True, outcome="absent"))
    default = PLANNER.advance(plan, probe_result=_probe("a"))
    assert default.claim_pauses[0].affected_record_ids == ["parent"]
    assert default.amendment_proposals[0].counterexample_refs[0].record_id == "probe_a_0"
    with pytest.raises(ValueError):
        PLANNER.advance(plan, probe_result=_probe("a"), pause_preserved_records=["parent"])


def _material(kind):
    mode = {
        "same_version_partition_completion": "partition_only",
        "late_arriving_evidence": "hypothesis_update_only",
        "cross_version_restatement": "full_restatement",
    }[kind]
    late = mode == "hypothesis_update_only"
    restate = mode == "full_restatement"
    return MaterialUpdateRecord(
        update_id=kind, kind=kind, base_release_id="rel_1", target_release_id="rel_2" if restate else "rel_1",
        prior_known_at=KNOWN if late else None, new_known_at=KNOWN + HOUR if late else None,
        preserves_prior_comparison=not restate, triggers_recomputation=mode, summary="New material",
    )


def test_material_registrations_are_distinct_and_late_evidence_keeps_prior_comparison():
    base = _plan(_hyp("a"), _hyp("b"))
    partition = _material("same_version_partition_completion")
    late = _material("late_arriving_evidence")
    restatement = _material("cross_version_restatement")
    plan = PLANNER.advance(base, material_update=partition)
    assert plan.consumed == base.consumed and plan.hypotheses == base.hypotheses
    first = PLANNER.advance(plan, probe_result=_probe("a", "support"))
    saved = first.wire()
    delayed = _probe("a", "refute", seq=1, known=KNOWN + HOUR)
    with pytest.raises(ValueError):
        PLANNER.advance(first, probe_result=delayed)
    update = PLANNER.advance(first, probe_result=delayed, material_update=late)
    assert first.wire() == saved
    assert update.anchor_record_id == base.anchor_record_id and update.release_id == base.release_id
    assert update.known_at == KNOWN + HOUR
    assert update.hypotheses[0].status == "conflicted"
    assert update.hypotheses[0].predictions[0].distinct_independent_origins == 1
    assert update.redirects[0].at_round == 2
    final = PLANNER.advance(update, material_update=restatement)
    assert final.material_updates == [partition, late, restatement]
    assert final.hypotheses == update.hypotheses
    assert verify_envelope_offline(final.wire()) == final
    with pytest.raises(ValueError):
        PLANNER.advance(base, material_update=restatement, probe_result=_probe("a"))
    with pytest.raises(ValueError):
        PLANNER.advance(base, material_update=late.model_copy(update={"preserves_prior_comparison": False}))


def test_new_cutoff_reopens_an_unavailable_read_without_repeating_the_same_query():
    unavailable = PLANNER.advance(_plan(_hyp("a")), probe_result=_probe("a", visibility=False))
    assert PLANNER.select_next_action(unavailable) is None
    later = PLANNER.advance(unavailable, material_update=_material("late_arriving_evidence"))
    assert later.consumed == unavailable.consumed
    assert PLANNER.select_next_action(later).discriminating_prediction_ids == ["p_a"]
    final = PLANNER.advance(later, probe_result=_probe("a", seq=1, known=KNOWN + HOUR))
    assert final.stopping_reason == "refuted"
    assert verify_envelope_offline(final.wire()) == final


def test_offline_verification_rejects_tampering_even_after_outer_reseal():
    plan = _pivot()
    tampered = plan.wire()
    tampered["stopping_explanation"] = "Tampered"
    with pytest.raises(ValueError):
        verify_envelope_offline(tampered)
    for mutate in (
        lambda p: p["probes"][0]["coverage_proof"].update(visibility_proven=False),
        lambda p: p["probes"][1].update(support_count=0),
        lambda p: p["probes"][1]["events"][0].update(role="refute"),
        lambda p: p["redirects"][0].update(at_round=2),
        lambda p: p["redirects"][0].update(redirect_digest="a" * 64),
        lambda p: p.update(redirects=[]),
        lambda p: p["steps"][0].update(step_digest="a" * 64),
        lambda p: p["steps"][0].update(outcome_summary=""),
        lambda p: p["consumed"].update(queries_used=1),
        lambda p: p["consumed"].update(rounds_used=1),
        lambda p: p["consumed"].update(rows_read=19),
        lambda p: p["consumed"].update(wall_ms=82),
        lambda p: p["consumed"].update(model_calls_used=0),
        lambda p: p["causal_boundary"].update(unknown_mechanisms_retained=False),
        lambda p: p["causal_boundary"].update(overlap_minutes_converted_to_share=True),
        lambda p: p["causal_boundary"].update(auto_causal_estimation_blocked=False),
    ):
        payload = plan.wire()
        mutate(payload)
        payload["envelope_digest"] = compute_investigation_digest(payload)
        with pytest.raises(ValueError):
            verify_envelope_offline(payload)

    hidden = plan.wire()
    hidden["hypotheses"][1]["predictions"][0].update(
        support_refs=[], direction="unobserved", distinct_independent_origins=0, coverage_proof=None,
    )
    hidden["hypotheses"][1]["status"] = "active"
    hidden.update(stopping_reason=None, stopping_explanation="")
    with pytest.raises(ValueError):
        verify_envelope_offline(seal_investigation_plan(hidden).wire())

    defect = _defect().wire()
    defect.update(claim_pauses=[], amendment_proposals=[])
    defect["envelope_digest"] = compute_investigation_digest(defect)
    with pytest.raises(ValueError):
        verify_envelope_offline(defect)


def _template(name="generic", preconditions=("mapped",)):
    return MechanismTemplate(
        template_id=name, name="Review mapping", applicable_metric_kinds=["sum"],
        preconditions=list(preconditions), discriminating_predictions=["Mapping event in observation window"],
        evidence_acquisition_spec={"connector": "log_probe", "role": "assigned"},
        failure_conditions=["No recorded change in a closed window"],
        approved_by="owner", approved_at=KNOWN,
    )


def test_templates_are_conditional_candidates_and_registry_owns_its_copies():
    template = _template()
    specialized = _template("specialized", ["mapped", "permitted"])
    registry = MechanismTemplateRegistry([specialized])
    registry.register(template)
    assert registry.match_templates("ratio", ["mapped"]) == []
    assert registry.match_templates("sum", []) == []
    assert registry.match_templates("sum", ["mapped"]) == [template]
    results = match_templates("sum", ["mapped", "permitted"], templates=[template, specialized])
    assert results == [specialized, template]
    assert all(t.never_default_conclusion and t.sanitized_no_client_facts for t in results)
    assert all(not hasattr(t, "status") for t in results)
    with pytest.raises(ValueError):
        registry.register(template)
    template.preconditions.clear()
    found = registry.match_templates("sum", ["mapped"])
    found[0].evidence_acquisition_spec["entity_id"] = "client_82"
    assert registry.match_templates("sum", ["mapped"]) == [_template()]


@pytest.mark.parametrize("override", [
    dict(never_default_conclusion=False), dict(sanitized_no_client_facts=False),
    dict(evidence_acquisition_spec={"filter": [{"clientEntityId": "abc"}]}),
    dict(evidence_acquisition_spec={"options": {"entity_ids": ["abc"]}}),
    dict(evidence_acquisition_spec={"filters": [{"field": "subject_id", "values": ["abc"]}]}),
    dict(evidence_acquisition_spec={"default_conclusion": "supported"}),
    dict(evidence_acquisition_spec={"subject": "abc"}),
    dict(preconditions=["client_id=ACME"]), dict(discriminating_predictions=["entity_234 changed"]),
    dict(counterexample_patterns=["客户编号 837"]), dict(name="customer_id: ACME"),
])
def test_embedded_client_identifiers_and_unvalidated_template_copies_are_rejected(override):
    invalid = _template().model_copy(update=override)
    with pytest.raises(ValueError):
        match_templates("sum", ["mapped"], templates=[invalid])
    with pytest.raises(ValueError):
        MechanismTemplateRegistry().register(invalid)


def test_three_way_merge_patch_is_typed_recursive_and_preserves_local_exceptions():
    base = {"rules": {"limit": 1, "flag": 0, "deprecated": "x", "unit": "old"},
            "list": [{"a": 1}], "same": 1, "removed_locally": 1}
    local = {"rules": {"limit": True, "flag": 0, "deprecated": "x", "unit": "custom"},
             "list": [{"a": True}], "extra": 2, "same": 2}
    patch = {"rules": {"limit": 3, "flag": False, "added": 0, "deprecated": None},
             "list": [{"a": 2}], "same": 2}
    changes, preserved = compute_three_way_diff(base, local, patch)
    assert [(c.path, c.change_kind) for c in changes] == [
        ("list", "conflict"), ("rules.added", "added"), ("rules.deprecated", "removed"),
        ("rules.flag", "modified"), ("rules.limit", "conflict"), ("same", "modified"),
    ]
    assert changes[4].local_value is True and changes[4].conflict_reason
    assert changes[3].proposed_value is False
    assert preserved == ["extra", "removed_locally", "rules.unit"]
    assert compute_three_way_diff(base, local, dict(reversed(list(patch.items())))) == (changes, preserved)
    changes[0].proposed_value[0]["a"] = 888
    assert patch["list"][0]["a"] == 2


def test_three_way_deletions_and_literal_dot_paths_do_not_overwrite_local_rules():
    base = {"a.b": 1, "a": {"b": 2}, "rule": {"value": 1}, "edited": 4}
    local = {"a.b": 1, "a": {"b": 2}, "rule": {"value": 2}}
    patch = {"a.b": 0, "a": {"b": 3}, "rule": None, "edited": 3}
    changes, preserved = compute_three_way_diff(base, local, patch)
    assert not preserved
    assert {c.path: c.change_kind for c in changes} == {
        "a.b": "modified", r"a\.b": "modified", "edited": "conflict", "rule": "conflict",
    }
    with pytest.raises(ValueError):
        compute_three_way_diff(base, local, {"limit": float("nan")})


def test_preview_uses_only_dependencies_and_seals_deterministically():
    args = dict(
        preview_id="diff", base_release_id="rel_1", local_release_id="local",
        base_definition={"rules": {"mapping": "old", "keep": 3}},
        local_definition={"rules": {"mapping": "local", "keep": 4}},
        proposal=_defect().amendment_proposals[0],
        dependent_release_ids=["rel_2", "rel_1", "rel_2"],
        dependent_record_ids=["parent", "derived", "parent"], unaffected_record_ids=["unrelated", "parent"],
    )
    preview = preview_amendment_impact(**args)
    assert preview.has_conflicts and preview.changes[0].path == "rules.mapping"
    assert preview.local_exceptions_preserved == ["rules.keep"]
    assert preview.invalidated_record_ids == ["derived", "parent"]
    assert preview.preserved_record_ids == ["unrelated"]
    assert preview.invalidated_release_ids == ["rel_1", "rel_2"]
    assert preview_amendment_impact(**args) == KnowledgeDiffPreview.model_validate(preview.wire())
    with pytest.raises(ValueError):
        KnowledgeDiffPreview.model_validate({**preview.wire(), "invalidated_record_ids": []})
    args["local_definition"]["rules"]["mapping"] = "new"
    no_op = preview_amendment_impact(**args)
    assert not no_op.has_conflicts and not no_op.invalidated_record_ids and not no_op.invalidated_release_ids
    assert no_op.preserved_record_ids == ["derived", "parent", "unrelated"]


def _reseal(wire):
    wire["envelope_digest"] = compute_investigation_digest(wire)
    return wire


def test_replay_cannot_strip_the_meter_and_replace_both_digests():
    payload = _pivot().wire()
    payload["steps"][0].update(outcome_summary="", step_digest="a" * 64)
    payload["redirects"][0]["redirect_digest"] = "b" * 64
    payload["consumed"].update(model_calls_used=0, wall_ms=32)
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(payload))
    # Rewriting *every* producer as an old unmetered step is also invalid.
    payload = _pivot().wire()
    for i, step in enumerate(payload["steps"]):
        step.update(outcome_summary="", step_digest=digest(["step", i, step["probe_result_id"]]))
    payload["consumed"].update(model_calls_used=0, wall_ms=0)
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(payload))


def test_replay_checks_legacy_producer_digests_and_usage():
    baseline = seal_investigation_plan(_baseline_plan_raw())
    assert verify_envelope_offline(baseline.wire()) == baseline
    for change in (
        lambda w: w["steps"][1].update(step_digest="a" * 64),
        lambda w: w["redirects"][0].update(redirect_digest="b" * 64),
        lambda w: w["consumed"].update(model_calls_used=1),
    ):
        wire = baseline.wire()
        change(wire)
        with pytest.raises(ValueError):
            verify_envelope_offline(_reseal(wire))


def test_host_model_and_probe_steps_in_one_round_have_independent_replayable_meters():
    plan = _plan(_hyp("a"), _hyp("b"))
    model = build_model_step(
        step_index=0, round_number=1, target_hypothesis_ids=["a"], known_at=KNOWN,
        receipt={"operation": "select_evidence", "private": "unpublished material"}, wall_ms_delta=13,
    )
    assert "unpublished material" not in model.outcome_summary
    pending = model.model_copy(update={"executed": False})
    prepared = seal_investigation_plan({**plan.wire(), "steps": [pending.wire()]})
    result = PLANNER.advance(prepared, probe_result=_probe("a"), wall_ms_delta=5)
    usage = result.consumed.model_copy(update={"model_calls_used": 1, "wall_ms": 18})
    final = seal_investigation_plan({**result.wire(), "steps": [model, result.steps[1]], "consumed": usage})
    assert verify_envelope_offline(final.wire()) == final
    for mutate in (
        lambda w: w["steps"][0].update(outcome_summary="", step_digest="a" * 64),
        lambda w: w["consumed"].update(wall_ms=17),
        lambda w: w["consumed"].update(model_calls_used=0),
    ):
        wire = final.wire()
        mutate(wire)
        with pytest.raises(ValueError):
            verify_envelope_offline(_reseal(wire))


@pytest.mark.parametrize(("outcome", "direction", "side"), [
    ("absent", "supported", "support"), ("present", "refuted", "refute"),
])
def test_uncovered_seed_cannot_decide_log_absence_or_pause_a_claim(outcome, direction, side):
    h = _hyp("a", outcome=outcome, origin="definition_defect", defect=True)
    h.predictions.append(_hyp("b").predictions[0].model_copy(update={"hypothesis_id": "a"}))
    clean = _plan(h)
    ref = _citation(f"{side}:p_a:seed")
    p = h.predictions[0]
    p.direction = direction
    p.distinct_independent_origins = 1
    getattr(p, side + "_refs").append(ref)
    if direction == "refuted":
        h.status = "refuted"
    with pytest.raises(ValueError):
        _plan(h)
    with pytest.raises(ValueError):
        PLANNER.advance(clean, evidence_refs=[ref])

    # These pass the frozen structural validators. Both planner entry points
    # must refuse to treat a document as a closed log read.
    seeded = seal_investigation_plan({**clean.wire(), "hypotheses": [h.wire()]})
    with pytest.raises(ValueError):
        verify_envelope_offline(seeded.wire())
    with pytest.raises(ValueError):
        PLANNER.advance(seeded, probe_result=_probe("a", visibility=False))
    with pytest.raises(ValueError):
        PLANNER.advance(seeded, probe_result=_probe("b", "support"))


def test_observed_refuting_event_can_refute_on_an_open_window():
    result = PLANNER.advance(_plan(_hyp("a")), probe_result=_probe("a", "refute", visibility=False))
    assert result.stopping_reason == "refuted"
    assert verify_envelope_offline(result.wire()) == result


@pytest.mark.parametrize("kind", ["same_version_partition_completion", "cross_version_restatement"])
def test_only_late_evidence_can_widen_the_live_knowledge_cutoff(kind):
    plan = _plan(_hyp("a"))
    later = _probe("a", "support", known=KNOWN + HOUR)
    with pytest.raises(ValueError):
        PLANNER.advance(plan, material_update=_material(kind).model_copy(update={"new_known_at": KNOWN + HOUR}))
    registered = PLANNER.advance(plan, material_update=_material(kind).model_copy(update={"new_known_at": KNOWN}))
    assert registered.known_at == plan.known_at
    with pytest.raises(ValueError):
        PLANNER.advance(registered, probe_result=later)
    allowed = PLANNER.advance(registered, material_update=_material("late_arriving_evidence"), probe_result=later)
    assert allowed.known_at == KNOWN + HOUR and allowed.stopping_reason == "confirmed"


def test_cutoff_change_reopens_an_unresolved_competitor_during_conflict_review():
    first = PLANNER.advance(_plan(_hyp("a"), _hyp("b")), probe_result=_probe("a", "support", "refute"))
    blocked = PLANNER.advance(first, probe_result=_probe("b", visibility=False))
    assert blocked.stopping_reason == "conflict_requires_review"
    later = PLANNER.advance(blocked, material_update=_material("late_arriving_evidence"))
    assert PLANNER.select_next_action(later).target_hypothesis_ids == ["b"]
    assert verify_envelope_offline(later.wire()) == later
    forged = later.wire()
    forged["material_updates"] = []
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(forged))


@pytest.mark.parametrize("reason", ["budget_exhausted", "evidence_unavailable", "confirmed"])
def test_replay_rejects_premature_stops_with_selectable_alternatives(reason):
    plan = PLANNER.advance(_plan(_hyp("a"), _hyp("b")), probe_result=_probe("a", "support"))
    assert PLANNER.select_next_action(plan).target_hypothesis_ids == ["b"]
    wire = plan.wire()
    wire.update(stopping_reason=reason, stopping_explanation="Stop here")
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(wire))


def test_stop_uses_reconstructed_actions_and_metered_work():
    plan = PLANNER.advance(_plan(_hyp("a"), _hyp("b")), probe_result=_probe("a", "support"))
    # Host overhead is part of the sealed wall time, but one remaining
    # millisecond still makes a time-limit stop premature.
    premature = plan.wire()
    premature["consumed"]["wall_ms"] = plan.budget.max_wall_ms - 1
    premature.update(stopping_reason="budget_exhausted", stopping_explanation="Time limit reached")
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(premature))
    hidden = plan.wire()
    hidden["hypotheses"][1]["status"] = "deferred"
    hidden.update(stopping_reason="evidence_unavailable", stopping_explanation="No work remains")
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(hidden))
    real = PLANNER.advance(plan, probe_result=_probe("a", "support", seq=1), wall_ms_delta=plan.budget.max_wall_ms)
    assert real.stopping_reason == "budget_exhausted" and verify_envelope_offline(real.wire()) == real


def test_replay_recognizes_a_real_empty_round_and_manual_stop_requires_explicit_resume():
    plan = _plan(_hyp("a"))
    empty = PLANNER.advance(plan)
    assert empty.stopping_reason == "evidence_unavailable"
    assert verify_envelope_offline(empty.wire()) == empty
    stopped = seal_investigation_plan({**plan.wire(), "stopping_reason": "user_stopped",
                                       "stopping_explanation": "Requested by the reviewer."})
    assert verify_envelope_offline(stopped.wire()) == stopped
    assert PLANNER.select_next_action(stopped) is None
    with pytest.raises(ValueError):
        PLANNER.advance(stopped, probe_result=_probe("a", "support"))
    with pytest.raises(ValueError):
        PLANNER.advance(stopped, material_update=_material("late_arriving_evidence"))
    resumed = PLANNER.advance(stopped, probe_result=_probe("a", "support"), resume=True)
    assert resumed.stopping_reason == "confirmed"
    assert verify_envelope_offline(resumed.wire()) == resumed
    assert stopped.consumed == BudgetConsumption()


def test_conflicted_hypothesis_retains_pivot_when_its_trigger_also_becomes_conflicted():
    h = _hyp("a")
    h.predictions.append(_hyp("b").predictions[0].model_copy(update={"hypothesis_id": "a"}))
    first = PLANNER.advance(_plan(h, _hyp("c")), probe_result=_probe("a", "support"))
    second = PLANNER.advance(first, probe_result=_probe("b"))
    assert second.hypotheses[0].status == "conflicted"
    assert second.redirects[0].trigger_evidence_direction == "refuted"
    late = PLANNER.advance(second, material_update=_material("late_arriving_evidence"),
                           probe_result=_probe("b", "support", seq=1, known=KNOWN + HOUR))
    assert late.hypotheses[0].status == "conflicted"
    redirect, = late.redirects
    assert (redirect.at_round, redirect.from_hypothesis_id, redirect.to_hypothesis_id) == (3, "a", "c")
    assert redirect.trigger_prediction_id == "p_b" and redirect.trigger_evidence_direction == "conflicted"
    assert {r.record_id for r in redirect.trigger_evidence_refs} == {"probe_b_0", "probe_b_1"}
    assert PLANNER.select_next_action(late).target_hypothesis_ids == ["c"]
    assert verify_envelope_offline(late.wire()) == late


@pytest.mark.parametrize("spec", [
    {"filters": [{"fieldName": "customer_id", "operator": "eq", "value": "ACME"}]},
    {"where": {"customer_id__in": ["ACME"]}}, {"fieldName": "customer_id"}, {"customer_id__in": ["ACME"]},
    {"role": "ACME"}, {"connector": "ACME"}, {"role": {"assigned": "ACME"}}, {"connector": ["log_probe"]},
])
def test_template_acquisition_spec_is_an_instance_free_allowlist(spec):
    with pytest.raises(ValueError):
        MechanismTemplateRegistry([_template().model_copy(update={"evidence_acquisition_spec": spec})])


def test_template_drafting_is_opt_in_scoped_and_starts_without_evidence():
    template = _template()
    args = dict(metric_kind="sum", active_preconditions=["mapped"], hypothesis_id="a", subject="unit_01",
                metric_release_id="rel_1", proposition="A change occurred.", predictions=_hyp("a").predictions)
    draft = draft_hypothesis_from_template(template, **args)
    assert draft.origin == "mechanism_template" and draft.mechanism_template_id == template.template_id
    assert draft.status == "active" and draft.predictions[0].direction == "unobserved"
    assert draft.required_prerequisites == template.preconditions
    assert PLANNER.select_next_action(_plan(draft)).target_hypothesis_ids == ["a"]
    witnessed = PLANNER.advance(_plan(draft), probe_result=_probe("a", "support"))
    for override in (dict(metric_kind="ratio"), dict(active_preconditions=[]),
                     dict(predictions=witnessed.hypotheses[0].predictions)):
        with pytest.raises(ValueError):
            draft_hypothesis_from_template(template, **{**args, **override})


@pytest.mark.parametrize(("base", "local", "kind"), [
    ({"x": True}, {"x": None}, "conflict"), ({"x": None}, {"x": None}, "modified"),
])
def test_explicit_null_is_not_absent_in_preview(base, local, kind):
    patch = {"x": None}
    changes, preserved = compute_three_way_diff(base, local, patch)
    change, = changes
    assert change.change_kind == kind and not preserved
    assert change.base_value == base and change.local_value == local and change.proposed_value == {}
    proposal = _defect().amendment_proposals[0].model_copy(update={"proposed_patch": patch})
    preview = preview_amendment_impact(
        preview_id="diff", base_release_id="rel_1", local_release_id="local",
        base_definition=base, local_definition=local, proposal=proposal,
        dependent_release_ids=["rel_1"], dependent_record_ids=["r1"], unaffected_record_ids=["r2"],
    )
    assert preview.invalidated_release_ids == ["rel_1"] and preview.invalidated_record_ids == ["r1"]
    assert preview.preserved_record_ids == ["r2"] and preview.has_conflicts == (kind == "conflict")
    assert KnowledgeDiffPreview.model_validate(preview.wire()) == preview


def test_nested_null_deletion_does_not_lose_independent_local_overrides():
    base = {"rules": {"x": None, "unit": "old"}}
    local = {"rules": {"x": None, "unit": "local"}, "extra": None}
    changes, preserved = compute_three_way_diff(base, local, {"rules": {"x": None}})
    assert preserved == ["extra", "rules.unit"]
    assert [(c.path, c.change_kind) for c in changes] == [("rules", "modified")]
    assert compute_three_way_diff({"x": None}, {}, {}) == ([], ["x"])
    # x is already deleted locally, y still requires deletion.
    combined, _ = compute_three_way_diff({"x": None, "y": None}, {"y": None}, {"x": None, "y": None})
    assert len(combined) == 1 and combined[0].change_kind == "modified"
    assert combined[0].local_value == {"y": None} and combined[0].proposed_value == {}


def _seeded_hypothesis(ref, *, defect=False):
    h = _hyp("a", binding=None, origin="definition_defect" if defect else "driver_edge", defect=defect)
    h.predictions[0] = h.predictions[0].model_copy(update={
        "support_refs": [ref], "direction": "supported", "distinct_independent_origins": 1,
    })
    h.predictions.append(_hyp("b").predictions[0].model_copy(update={"hypothesis_id": "a"}))
    return h


@pytest.mark.parametrize("side", ["support", "refute"])
def test_expired_seed_is_rejected_before_initialization_replay_or_amendment(side):
    doc = _citation(f"{side}:p_a:doc").model_copy(update={
        "captured_at": KNOWN - 2 * HOUR, "valid_until": KNOWN - HOUR,
    })
    h = _seeded_hypothesis(doc, defect=True)
    if side == "refute":
        h.predictions[0] = h.predictions[0].model_copy(update={
            "direction": "refuted", "support_refs": [], "refute_refs": [doc], "required_for_hypothesis": False,
        })
    with pytest.raises(ValueError):
        _plan(h)
    # The frozen contract checks the order of citation dates. The planner also
    # checks whether the citation was admissible at this investigation's cutoff.
    forged = seal_investigation_plan({**_plan(_hyp("a")).wire(), "hypotheses": [h.wire()]})
    with pytest.raises(ValueError):
        verify_envelope_offline(forged.wire())
    with pytest.raises(ValueError):
        PLANNER.advance(forged, probe_result=_probe("b", "support"))
    # Rewinding the prior cutoff to the expiry must not make this seed
    # admissible again or turn the new probe into an amendment and pause.
    late = _material("late_arriving_evidence").model_copy(update={"prior_known_at": KNOWN - HOUR})
    with pytest.raises(ValueError):
        PLANNER.advance(forged, material_update=late, probe_result=_probe("b", "support", known=KNOWN + HOUR))


def test_late_cutoff_cannot_backdate_a_seed_into_a_conflict_redirect():
    doc = _citation("support:p_a:doc")
    h = _seeded_hypothesis(doc)
    h.predictions[1].required_for_hypothesis = False
    h.predictions.append(_hyp("d").predictions[0].model_copy(update={"hypothesis_id": "a"}))
    first = PLANNER.advance(_plan(h, _hyp("c")), probe_result=_probe("b", "refute"))
    assert first.redirects[0].at_round == 1 and first.redirects[0].to_hypothesis_id == "c"
    later = PLANNER.advance(first, material_update=_material("late_arriving_evidence"))
    assert verify_envelope_offline(later.wire()) == later

    future = doc.model_copy(update={"captured_at": KNOWN + HOUR})
    with pytest.raises(ValueError):
        _plan(_seeded_hypothesis(future))
    wire = later.wire()
    wire["hypotheses"][0]["predictions"][0]["support_refs"] = [future.wire()]
    with pytest.raises(ValueError):
        verify_envelope_offline(seal_investigation_plan(wire).wire())

    # Changing both dates used to move the seed past the round-one decision.
    shifted = KNOWN + timedelta(seconds=1)
    wire["hypotheses"][0]["predictions"][0]["support_refs"][0]["captured_at"] = shifted.isoformat()
    wire["material_updates"][0]["prior_known_at"] = shifted.isoformat()
    forged = seal_investigation_plan(wire)
    with pytest.raises(ValueError):
        verify_envelope_offline(forged.wire())
    with pytest.raises(ValueError):
        PLANNER.advance(first, material_update=forged.material_updates[0])

    unseeded = h.model_copy(deep=True)
    unseeded.predictions[0] = _hyp("a", binding=None).predictions[0]
    early = PLANNER.advance(_plan(unseeded, _hyp("c")), probe_result=_probe("b", "refute"))
    assert not early.redirects
    admitted = PLANNER.advance(early, material_update=_material("late_arriving_evidence"), evidence_refs=[future])
    assert admitted.redirects[0].at_round == 2 and verify_envelope_offline(admitted.wire()) == admitted


@pytest.mark.parametrize("offset", [-1, 1])
def test_late_prior_must_equal_the_live_cutoff_even_without_seed_citations(offset):
    late = _material("late_arriving_evidence").model_copy(update={
        "prior_known_at": KNOWN + timedelta(seconds=offset),
    })
    with pytest.raises(ValueError):
        PLANNER.advance(_plan(_hyp("a")), material_update=late)


def test_replay_anchors_seed_cutoff_to_probe_even_if_first_step_uses_a_later_cutoff():
    plan = _plan(_seeded_hypothesis(_citation("support:p_a:seed")))
    late = _material("late_arriving_evidence")
    # The first receipt was captured before the step that delivered it.
    result = PLANNER.advance(plan, material_update=late, probe_result=_probe("b", "support", known=KNOWN))
    assert verify_envelope_offline(result.wire()) == result
    shifted = late.model_copy(update={"prior_known_at": KNOWN + timedelta(seconds=1)})
    forged = seal_investigation_plan({**result.wire(), "material_updates": [shifted]})
    with pytest.raises(ValueError):
        verify_envelope_offline(forged.wire())
    with pytest.raises(ValueError):
        PLANNER.advance(plan, material_update=late, probe_result=_probe("b", "support", known=KNOWN - HOUR))


def test_replay_requires_one_contiguous_cutoff_history_ending_at_the_plan_cutoff():
    first = _material("late_arriving_evidence")
    second = first.model_copy(update={
        "update_id": "second", "prior_known_at": KNOWN + HOUR, "new_known_at": KNOWN + 2 * HOUR,
    })
    other = _material("same_version_partition_completion").model_copy(update={
        "prior_known_at": KNOWN - HOUR, "new_known_at": KNOWN,
    })
    plan = _plan(_hyp("a"), known=KNOWN + 2 * HOUR)
    reordered = seal_investigation_plan({**plan.wire(), "material_updates": [second, other, first]})
    assert verify_envelope_offline(reordered.wire()) == reordered
    for broken in (
        [first],  # missing final transition
        [first, second.model_copy(update={"prior_known_at": KNOWN})],  # fork
        [first, second.model_copy(update={"prior_known_at": KNOWN + HOUR + timedelta(seconds=1)})],
        [first, second.model_copy(update={"prior_known_at": KNOWN + HOUR - timedelta(seconds=1)})],
        [first, second, second.model_copy(update={"update_id": "duplicate"})],
    ):
        forged = seal_investigation_plan({**plan.wire(), "material_updates": broken})
        with pytest.raises(ValueError):
            verify_envelope_offline(forged.wire())


def test_replay_rejects_an_unrecorded_step_cutoff_even_without_probes():
    first = PLANNER.advance(_plan(_hyp("a")), model_calls_delta=1)
    final = PLANNER.advance(first, material_update=_material("late_arriving_evidence"))
    shifted = final.material_updates[0].model_copy(update={"prior_known_at": KNOWN - HOUR})
    forged = seal_investigation_plan({**final.wire(), "material_updates": [shifted]})
    with pytest.raises(ValueError):
        verify_envelope_offline(forged.wire())


def test_seed_valid_at_admission_survives_multiple_cutoffs_beyond_expiry():
    doc = _citation("support:p_a:seed").model_copy(update={"valid_until": KNOWN})
    plan = _plan(_seeded_hypothesis(doc))
    assert verify_envelope_offline(plan.wire()) == plan
    late = _material("late_arriving_evidence")
    with pytest.raises(ValueError):
        PLANNER.advance(plan, material_update=late.model_copy(update={"prior_known_at": KNOWN - HOUR}))
    # This second citation shares the seed's support bucket but was admitted
    # in a later round. Both survive the next cutoff, each at its own expiry.
    extra = _citation("support:p_a:late").model_copy(update={
        "captured_at": KNOWN + HOUR, "valid_until": KNOWN + HOUR,
    })
    first = PLANNER.advance(plan, material_update=late, evidence_refs=[extra])
    assert verify_envelope_offline(first.wire()) == first
    later = _material("late_arriving_evidence").model_copy(update={
        "update_id": "late_2", "prior_known_at": KNOWN + HOUR, "new_known_at": KNOWN + 2 * HOUR,
    })
    final = PLANNER.advance(first, material_update=later, probe_result=_probe("b", "support", known=KNOWN + 2 * HOUR))
    assert final.stopping_reason == "confirmed"
    assert final.hypotheses[0].predictions[0].support_refs == [doc, extra]
    assert verify_envelope_offline(final.wire()) == final
    reordered = seal_investigation_plan({**final.wire(), "material_updates": list(reversed(final.material_updates))})
    assert verify_envelope_offline(reordered.wire()) == reordered


@pytest.mark.parametrize("field", [
    "name", "preconditions", "discriminating_predictions", "failure_conditions", "counterexample_patterns",
])
@pytest.mark.parametrize("selector", [
    'Inspect "customer_id" = "ACME"', '{"customer_id":"ACME"}', "Inspect 'customer_id' = 'ACME'",
    'Inspect “customer_id” = “ACME”', 'Inspect `customer_id` = "ACME"', '{"customer_id__in":["ACME"]}',
    '{"fieldName":"customer_id","operator":"eq","value":"ACME"}', """Inspect "customer_id" IN ('ACME')""",
    'Review [{"filters":[{"field":"region","value":"ACME"}]}] first', "customer_id != 'ACME'",
    "Inspect [customer_id] not in ('ACME')", """Inspect "customer_id" LIKE 'ACME%'""",
    "region_code IN ('ACME')", "Inspect `account_key`<> 'ACME'",
    r'Inspect "{\n \"fieldName\": \"region\"\n}"', """Inspect "customer_id" NOT IN 'ACME'""",
])
def test_client_selectors_cannot_enter_template_text_or_drafts(field, selector):
    template = _template().model_copy(update={field: selector if field == "name" else [selector]})
    with pytest.raises(ValueError):
        MechanismTemplateRegistry([template])
    with pytest.raises(ValueError):
        draft_hypothesis_from_template(
            template, metric_kind="sum", active_preconditions=template.preconditions, hypothesis_id="a",
            subject="unit_01", metric_release_id="rel_1", proposition="Current case", predictions=_hyp("a").predictions,
        )


def test_template_filters_allow_descriptive_prose_and_placeholder_names():
    template = _template().model_copy(update={
        "name": "Review {metric} in the observation window",
        "discriminating_predictions": ["Look for changes like missing events between windows"],
    })
    assert MechanismTemplateRegistry([template]).match_templates("sum", ["mapped"]) == [template]


def test_host_overhead_uses_the_same_budget_for_selection_advance_and_replay():
    plan = _plan(_hyp("a"), _hyp("b"), _hyp("c"), budget=InvestigationBudget(max_wall_ms=1000))
    first = PLANNER.advance(plan, probe_result=_probe("a", "support"), wall_ms_delta=1)
    host = seal_investigation_plan({**first.wire(), "consumed": {**first.consumed.wire(), "wall_ms": 2}})
    assert verify_envelope_offline(host.wire()) == host
    assert PLANNER.select_next_action(host) is not None
    exhausted = PLANNER.advance(host, probe_result=_probe("b", "support"), wall_ms_delta=998)
    assert exhausted.consumed.wall_ms == 1000 and exhausted.stopping_reason == "budget_exhausted"
    assert verify_envelope_offline(exhausted.wire()) == exhausted
    assert PLANNER.select_next_action(exhausted) is None
    with pytest.raises(ValueError):
        PLANNER.advance(exhausted, probe_result=_probe("c"))
    cleared = seal_investigation_plan({**exhausted.wire(), "stopping_reason": None, "stopping_explanation": ""})
    with pytest.raises(ValueError):
        verify_envelope_offline(cleared.wire())
    underreported = seal_investigation_plan({**cleared.wire(), "consumed": {**cleared.consumed.wire(), "wall_ms": 998}})
    with pytest.raises(ValueError):
        verify_envelope_offline(underreported.wire())


def test_host_wall_limit_before_the_first_query_requires_a_budget_stop():
    plan = _plan(_hyp("a"), budget=InvestigationBudget(max_wall_ms=1000))
    wire = plan.wire()
    wire["consumed"]["wall_ms"] = 1000
    with pytest.raises(ValueError):
        verify_envelope_offline(_reseal(wire))
    wire.update(stopping_reason="budget_exhausted", stopping_explanation="Host elapsed time reached the limit.")
    stopped = verify_envelope_offline(_reseal(wire))
    assert PLANNER.select_next_action(stopped) is None
    with pytest.raises(ValueError):
        PLANNER.advance(stopped, probe_result=_probe("a"))


def test_idle_manual_resume_keeps_an_empty_round_replayable_until_new_evidence():
    empty = PLANNER.advance(_plan(_hyp("a")))
    stopped = seal_investigation_plan({**empty.wire(), "stopping_reason": "user_stopped",
                                       "stopping_explanation": "Investigator paused."})
    resumed = PLANNER.advance(stopped, resume=True)
    assert resumed.stopping_reason == "evidence_unavailable"
    assert resumed.consumed == empty.consumed and resumed.steps == empty.steps
    assert verify_envelope_offline(resumed.wire()) == resumed
    later = PLANNER.advance(resumed, material_update=_material("late_arriving_evidence"))
    assert PLANNER.select_next_action(later) is not None
    assert verify_envelope_offline(later.wire()) == later
