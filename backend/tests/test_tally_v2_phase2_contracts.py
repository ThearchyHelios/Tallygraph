"""Phase 2.0 frozen contract verification suite (Temporal Joins, RuleLayers, Bi-Temporal Restatement)."""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from app.tally.contracts import Period
from app.tally.v2_contracts import (
    AssurancePolicy,
    AssuranceReceipt,
    BatchControlRef,
    BiTemporalAttributionResult,
    BiTemporalEvidence,
    BusinessGlossary,
    CompiledRuleSchedule,
    DefinitionGraph,
    EntityRelation,
    EvaluationScope,
    ExecutionResultV2,
    FactBindingV2,
    FactSpec,
    FormulaNode,
    GlossaryTerm,
    NumericPolicy,
    OperandSpec,
    PhysicalBindingV2,
    PredicateExpr,
    PredicateLeaf,
    RelationProbeSpec,
    ReleaseWrapperV2,
    RuleConflictWitness,
    RuleLayer,
    RuleWindowSlice,
    TemporalJoinProof,
    TemporalProbeSpec,
)


def _phase2_multirole_graph() -> DefinitionGraph:
    glossary = BusinessGlossary(
        terms={
            "biz_day": GlossaryTerm(term_id="biz_day", display_name="业务日", kind="date", value_kind="date"),
            "order_id": GlossaryTerm(term_id="order_id", display_name="订单号", kind="identity", value_kind="identity"),
            "emp_id": GlossaryTerm(term_id="emp_id", display_name="经办人", kind="identity", value_kind="identity"),
            "order_dept": GlossaryTerm(term_id="order_dept", display_name="下单归属部门", kind="dimension", value_kind="code"),
            "current_dept": GlossaryTerm(term_id="current_dept", display_name="当前所属部门", kind="dimension", value_kind="code"),
            "region": GlossaryTerm(term_id="region", display_name="大区", kind="dimension", value_kind="code"),
            "status": GlossaryTerm(term_id="status", display_name="状态", kind="attribute", value_kind="code"),
            "amount": GlossaryTerm(term_id="amount", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
        }
    )
    base_rule = RuleLayer(
        layer_id="base_paid",
        priority=0,
        predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"])),
        provenance_ref="doc:p1:L1",
    )
    west_override = RuleLayer(
        layer_id="west_settled_jan15",
        priority=10,
        overrides=["base_paid"],
        effective=Period(start=date(2026, 1, 15), end=date(2026, 2, 1)),
        target_scope="population",
        applies_to=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="region", op="eq", values=["WEST"])),
        effect="require",
        predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["SETTLED"])),
        provenance_ref="doc:p2:L8",
    )
    return DefinitionGraph(
        object_id="dept_sales",
        name="部门有效销售额",
        owner="finance",
        unit="CNY",
        glossary=glossary,
        evaluation_scope=EvaluationScope(calendar_zone="Asia/Shanghai"),
        facts={
            "orders": FactSpec(
                fact_id="orders",
                label="订单事实",
                grain_terms=["order_id"],
                day_term="biz_day",
                revision_mode="latest",
            )
        },
        operands={
            "amt": OperandSpec(operand_id="amt", label="金额", fact_id="orders", op="sum", measure_term="amount", unit="CNY")
        },
        formulas={},
        output="amt",
        rule_layers=[base_rule, west_override],
        assurance=AssurancePolicy(
            minimum_publish_level="L2",
            batch_controls=[BatchControlRef(source_id="erp_pg", fact_id="orders", watermark_column="wm_at")],
        ),
        numeric=NumericPolicy(mode="strict_exact"),
        binding=PhysicalBindingV2(
            facts={
                "orders": FactBindingV2(
                    fact_id="orders",
                    source_id="erp_pg",
                    table="public.orders",
                    day_column="order_day",
                    known_at_column="known_at",
                    revision_column="rev_no",
                    cancelled_column="is_cancelled",
                    term_columns={
                        "biz_day": "order_day",
                        "order_id": "oid",
                        "emp_id": "emp_id",
                        "region": "region_cd",
                        "status": "status_cd",
                        "amount": "amount_dec",
                    },
                )
            },
            relations={
                "emp_at_order": EntityRelation(
                    edge_id="emp_at_order",
                    from_fact="orders",
                    to_table="public.emp_org_scd2",
                    to_source_id="erp_pg",
                    role="order_time_org",
                    join_keys=[("emp_id", "emp_id")],
                    cardinality="N:1",
                    temporal_mode="scd2_interval",
                    temporal_anchor="fact_day",
                    valid_from_col="valid_from",
                    valid_to_col="valid_to",
                    known_at_col="known_at",
                    exposed_terms={"order_dept": "dept_code"},
                ),
                "emp_at_period_end": EntityRelation(
                    edge_id="emp_at_period_end",
                    from_fact="orders",
                    to_table="public.emp_org_scd2",
                    to_source_id="erp_pg",
                    role="period_end_org",
                    join_keys=[("emp_id", "emp_id")],
                    cardinality="N:1",
                    temporal_mode="scd2_interval",
                    temporal_anchor="period_end",
                    valid_from_col="valid_from",
                    valid_to_col="valid_to",
                    known_at_col="known_at",
                    exposed_terms={"current_dept": "dept_code"},
                ),
            },
        ),
    )


def test_phase2_multirole_scd2_and_rule_layer_validation():
    graph = _phase2_multirole_graph()
    reloaded = DefinitionGraph.model_validate(graph.wire())
    assert reloaded == graph

    # Default Phase 1 wire omits new optional fields to preserve historical release digests.
    static_edge = EntityRelation(
        edge_id="e1", from_fact="orders", to_table="dim_org", to_source_id="erp_pg",
        role="org", join_keys=[("emp_id", "emp_id")], exposed_terms={"order_dept": "dept_code"},
    )
    assert set(static_edge.wire()) & {"temporal_anchor", "revision_col", "cancelled_col", "snapshot_id", "physical_types"} == set()

    # Reject identical valid_from/valid_to, duplicate join keys, non-scd2 anchor, cross-scope override.
    with pytest.raises(ValidationError):
        EntityRelation(
            edge_id="bad_scd2", from_fact="orders", to_table="dim", to_source_id="erp_pg",
            role="org", join_keys=[("emp_id", "emp_id")], temporal_mode="scd2_interval",
            valid_from_col="v_dt", valid_to_col="v_dt",
        )
    with pytest.raises(ValidationError):
        EntityRelation(
            edge_id="bad_anchor", from_fact="orders", to_table="dim", to_source_id="erp_pg",
            role="org", join_keys=[("emp_id", "emp_id")], temporal_mode="static", temporal_anchor="period_end",
        )
    with pytest.raises(ValidationError):
        bad_layers = list(graph.rule_layers) + [
            RuleLayer(
                layer_id="cross_scope", overrides=["base_paid"], target_scope="amt",
                predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"])),
                provenance_ref="doc:bad",
            )
        ]
        DefinitionGraph.model_validate({**graph.wire(), "rule_layers": [l.wire() for l in bad_layers]})


def test_compiled_rule_schedule_and_temporal_join_proof_invariants():
    period = Period(start=date(2026, 1, 1), end=date(2026, 2, 1))
    s1 = RuleWindowSlice(period=Period(start=date(2026, 1, 1), end=date(2026, 1, 15)), active_layer_ids=["base_paid"])
    s2 = RuleWindowSlice(
        period=Period(start=date(2026, 1, 15), end=date(2026, 2, 1)),
        active_layer_ids=["base_paid", "west_settled_jan15"],
    )
    sched = CompiledRuleSchedule(period=period, slices=[s1, s2], mdd_proof_digest="a" * 32)
    assert len(sched.slices) == 2

    # Gap between slices fails closed.
    gap = RuleWindowSlice(period=Period(start=date(2026, 1, 16), end=date(2026, 2, 1)), active_layer_ids=["base_paid"])
    with pytest.raises(ValidationError):
        CompiledRuleSchedule(period=period, slices=[s1, gap], mdd_proof_digest="a" * 32)

    # Unresolved conflict fails closed.
    conflict = RuleConflictWitness(
        left_layer_id="l1", right_layer_id="l2", relation="different",
        witness_description="status=PAID & region=WEST", overlapping_domain_digest="b" * 32,
    )
    with pytest.raises(ValidationError):
        CompiledRuleSchedule(period=period, slices=[s1, s2], mdd_proof_digest="a" * 32, conflicts=[conflict])

    # Zero fan-out and zero overlap proof enforced.
    ok_proof = TemporalJoinProof(
        edge_id="emp_at_order", role="order_time_org", temporal_mode="scd2_interval",
        cardinality="N:1", to_source_id="erp_pg", to_table="public.emp_org_scd2",
        input_fact_rows=100, joined_rows=100, overlap_violations=0, unmatched_rows=0, proof_digest="c" * 32,
    )
    assert ok_proof.joined_rows == 100
    with pytest.raises(ValidationError):
        TemporalJoinProof(
            edge_id="emp_at_order", role="order_time_org", temporal_mode="scd2_interval",
            cardinality="N:1", to_source_id="erp_pg", to_table="public.emp_org_scd2",
            input_fact_rows=100, joined_rows=102, overlap_violations=0, proof_digest="c" * 32,
        )
    with pytest.raises(ValidationError):
        TemporalJoinProof(
            edge_id="emp_at_order", role="order_time_org", temporal_mode="scd2_interval",
            cardinality="N:1", to_source_id="erp_pg", to_table="public.emp_org_scd2",
            input_fact_rows=100, joined_rows=100, overlap_violations=1, proof_digest="c" * 32,
        )


def test_bitemporal_evidence_and_exact_conservation():
    g1 = _phase2_multirole_graph()
    r1 = ReleaseWrapperV2(release_id="rel_1", space_id="ws", version=1, definition=g1, fingerprint="1" * 32)
    r2 = ReleaseWrapperV2(release_id="rel_2", space_id="ws", version=2, definition=g1, fingerprint="2" * 32)
    receipt = AssuranceReceipt(
        achieved_level="L2", requested_level="L2", trust_label="L2 · 已核对批次", control_digest="d" * 32
    )
    cell = ExecutionResultV2(plan_id="p" * 16, parent_total="100", parent_operands={"amt": "100"}, assurance=receipt)
    t0, t1 = datetime(2026, 2, 1, 8, 0, tzinfo=UTC), datetime(2026, 2, 10, 8, 0, tzinfo=UTC)
    ev = BiTemporalEvidence(
        original_release=r1, current_release=r2, period=Period(start=date(2026, 1, 1), end=date(2026, 2, 1)),
        as_of_before=t0, as_of_after=t1, mode="ordered_data_first",
        cell_00=cell, cell_01=cell, cell_11=cell,
    )
    assert ev.mode == "ordered_data_first"

    # Naive datetime or reversed as_of rejected.
    with pytest.raises(ValidationError):
        BiTemporalEvidence(
            original_release=r1, current_release=r2, period=Period(start=date(2026, 1, 1), end=date(2026, 2, 1)),
            as_of_before=datetime(2026, 2, 1, 8, 0), as_of_after=t1, mode="ordered_data_first",
            cell_00=cell, cell_01=cell, cell_11=cell,
        )
    with pytest.raises(ValidationError):
        BiTemporalEvidence(
            original_release=r1, current_release=r2, period=Period(start=date(2026, 1, 1), end=date(2026, 2, 1)),
            as_of_before=t1, as_of_after=t0, mode="ordered_data_first",
            cell_00=cell, cell_01=cell, cell_11=cell,
        )

    # Exact rational conservation enforced on BiTemporalAttributionResult.
    ok = BiTemporalAttributionResult(
        method="bitemporal.ordered_data_first/1",
        period=Period(start=date(2026, 1, 1), end=date(2026, 2, 1)),
        as_of_before=t0, as_of_after=t1, unit="CNY",
        original_reported="100", current_restated="135/2", total_delta="-65/2",
        data_revision_delta="-15/2", qualification_and_rule_delta="-25",
    )
    assert ok.total_delta == "-65/2"
    with pytest.raises(ValidationError):
        BiTemporalAttributionResult(
            method="bitemporal.ordered_data_first/1",
            period=Period(start=date(2026, 1, 1), end=date(2026, 2, 1)),
            as_of_before=t0, as_of_after=t1, unit="CNY",
            original_reported="100", current_restated="120", total_delta="20",
            data_revision_delta="15", qualification_and_rule_delta="10",
        )

    rp = RelationProbeSpec(
        fact_table="T1", dimension_table="T2", join_keys=[("emp_id", "emp_id")],
        temporal_mode="scd2_interval", valid_from_col="valid_from", valid_to_col="valid_to", fact_day_col="order_day",
    )
    tp = TemporalProbeSpec(
        table="T1", day_col="order_day", key_cols=["oid"],
        revision_col="rev_no", cancelled_col="is_cancelled", known_at_col="known_at",
    )
    assert rp.temporal_mode == "scd2_interval" and tp.revision_col == "rev_no"
