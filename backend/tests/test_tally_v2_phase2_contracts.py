"""Phase 2.0 R1-hardened contract verification suite (sealed positive baselines + single-factor mutations)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.tally.contracts import Period, digest
from app.tally.v2_contracts import (
    AggregateAccumulator,
    AggregateNode,
    AlignNode,
    AssuranceCheckNode,
    AssurancePolicy,
    AssuranceReceipt,
    BatchControlRef,
    BiTemporalAttributionResult,
    BiTemporalEvidence,
    BusinessGlossary,
    CompiledRuleSchedule,
    CompiledStatement,
    DefinitionGraph,
    EntityRelation,
    EvaluationScope,
    ExecutionResultV2,
    FactAssuranceProof,
    FactBindingV2,
    FactSpec,
    FormulaEvalNode,
    GlossaryTerm,
    JoinKeyPair,
    JoinNode,
    LogicalPlan,
    LookupNode,
    NumericPolicy,
    OperandSpec,
    PhysicalBindingV2,
    PhysicalPlan,
    PredicateExpr,
    PredicateLeaf,
    ProbeContrastSummary,
    PushdownDecision,
    RegistrationCommandV2,
    RelationProbeSpec,
    ReleaseWrapperV2,
    RosterBinding,
    RuleConflictWitness,
    RuleLayer,
    RuleWindowSlice,
    ScanNode,
    SemanticProjectionDigest,
    TemporalJoinProof,
    TemporalProbeSpec,
)

JAN = Period(start=date(2026, 1, 1), end=date(2026, 2, 1))
T0 = datetime(2026, 2, 1, 8, 0, tzinfo=UTC)
T1 = datetime(2026, 2, 10, 8, 0, tzinfo=UTC)


def _phase2_multirole_graph(*, numeric: NumericPolicy | None = None, extra_relations: dict | None = None,
                            rule_layers: list[RuleLayer] | None = None) -> DefinitionGraph:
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
    default_layers = [
        RuleLayer(
            layer_id="base_paid",
            priority=0,
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"])),
            provenance_ref="doc:p1:L1",
        ),
        RuleLayer(
            layer_id="west_settled_jan15",
            priority=10,
            overrides=["base_paid"],
            effective=Period(start=date(2026, 1, 15), end=date(2026, 2, 1)),
            target_scope="population",
            applies_to=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="region", op="eq", values=["WEST"])),
            effect="require",
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["SETTLED"])),
            provenance_ref="doc:p2:L8",
        ),
    ]
    relations = {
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
        "emp_at_as_of": EntityRelation(
            edge_id="emp_at_as_of",
            from_fact="orders",
            to_table="public.emp_org_scd2",
            to_source_id="dim_pg",
            role="as_of_org",
            join_keys=[("emp_id", "emp_id")],
            cardinality="N:1",
            temporal_mode="scd2_interval",
            temporal_anchor="as_of_date",
            valid_from_col="valid_from",
            valid_to_col="valid_to",
            known_at_col="known_at",
            snapshot_id="dim_snap_1",
            exposed_terms={"current_dept": "dept_code"},
        ),
    }
    if extra_relations:
        relations.update(extra_relations)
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
                moved_day_policy="reject_moved_day",
            )
        },
        operands={
            "amt": OperandSpec(operand_id="amt", label="金额", fact_id="orders", op="sum", measure_term="amount", unit="CNY")
        },
        formulas={},
        output="amt",
        rule_layers=default_layers if rule_layers is None else rule_layers,
        assurance=AssurancePolicy(
            minimum_publish_level="L2",
            batch_controls=[BatchControlRef(source_id="erp_pg", fact_id="orders", watermark_column="wm_at")],
        ),
        numeric=numeric or NumericPolicy(mode="strict_exact"),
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
            relations=relations,
        ),
    )


def _sealed_cell(release: ReleaseWrapperV2, as_of: datetime, total: str, pins: dict[str, str], *,
                 purpose: str = "restate", level: str = "L2", actor: str = "actor:1",
                 graph_fp: str | None = None, release_fp: str | None = None) -> ExecutionResultV2:
    receipt = AssuranceReceipt(
        achieved_level=level,
        requested_level=level,
        trust_label=f"{level} · 已核对批次",
        control_digest="d" * 32 if level != "L1" else None,
    )
    return ExecutionResultV2(
        plan_id="p" * 16,
        parent_total=total,
        parent_operands={"amt": total},
        assurance=receipt,
        replay_material={
            "purpose": purpose,
            "period": JAN.wire(),
            "release_id": release.release_id,
            "graph_fingerprint": graph_fp if graph_fp is not None else digest(release.definition.wire()),
            "release_fingerprint": release_fp if release_fp is not None else release.fingerprint,
            "as_of": as_of.isoformat(),
            "actor_domain": actor,
            "groups": ["order_dept"],
            "scope_filters": None,
            "source_pins": pins,
        },
    )


def test_phase2_entity_relation_and_definition_graph_hardened_guards():
    graph = _phase2_multirole_graph()
    assert DefinitionGraph.model_validate(graph.wire()) == graph

    # Legacy empty static relation remains valid and keeps Phase 1 wire digest unchanged.
    static_edge = EntityRelation(
        edge_id="e1", from_fact="orders", to_table="dim_org", to_source_id="erp_pg",
        role="org", join_keys=[("emp_id", "emp_id")],
    )
    assert set(static_edge.wire()) & {
        "temporal_anchor", "valid_time_kind", "revision_col", "cancelled_col",
        "unmatched_policy", "snapshot_id", "physical_types",
    } == set()

    # Reject empty temporal edge, fanout temporal cardinality, as_of_date without known_at, DOUBLE in strict_exact.
    with pytest.raises(ValidationError):
        EntityRelation(
            edge_id="empty_temp", from_fact="orders", to_table="dim", to_source_id="erp_pg",
            role="org", join_keys=[("emp_id", "emp_id")], temporal_mode="scd2_interval",
            valid_from_col="vf", valid_to_col="vt", exposed_terms={},
        )
    with pytest.raises(ValidationError):
        EntityRelation(
            edge_id="fanout_temp", from_fact="orders", to_table="dim", to_source_id="erp_pg",
            role="org", join_keys=[("emp_id", "emp_id")], cardinality="1:N", temporal_mode="scd2_interval",
            valid_from_col="vf", valid_to_col="vt", exposed_terms={"order_dept": "d"},
        )
    with pytest.raises(ValidationError):
        EntityRelation(
            edge_id="no_known", from_fact="orders", to_table="dim", to_source_id="erp_pg",
            role="org", join_keys=[("emp_id", "emp_id")], temporal_mode="scd2_interval",
            temporal_anchor="as_of_date", valid_from_col="vf", valid_to_col="vt", exposed_terms={"order_dept": "d"},
        )
    with pytest.raises(ValidationError):
        _phase2_multirole_graph(
            extra_relations={
                "bad_float": EntityRelation(
                    edge_id="bad_float", from_fact="orders", to_table="dim_f", to_source_id="erp_pg",
                    role="f", join_keys=[("emp_id", "emp_id")],
                    physical_types={"weight": "DOUBLE PRECISION"}, exposed_terms={"region": "r"},
                )
            }
        )
    # Reject unregistered exposed_terms, duplicate term origin, relation-supplied grain, reserved 'population' operand.
    with pytest.raises(ValidationError):
        _phase2_multirole_graph(
            extra_relations={
                "unreg": EntityRelation(
                    edge_id="unreg", from_fact="orders", to_table="dim_u", to_source_id="erp_pg",
                    role="u", join_keys=[("emp_id", "emp_id")], exposed_terms={"ghost_term": "g"},
                )
            }
        )
    wire = graph.wire()
    wire["operands"]["population"] = {**wire["operands"]["amt"], "operand_id": "population"}
    wire["output"] = "population"
    with pytest.raises(ValidationError):
        DefinitionGraph.model_validate(wire)

    # Standalone effect='include' without overrides is forbidden.
    with pytest.raises(ValidationError):
        RuleLayer(
            layer_id="bad_inc", effect="include", overrides=[],
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"])),
            provenance_ref="doc:bad",
        )


def test_lookup_node_cross_source_plan_and_per_fact_proof_guards():
    scan = ScanNode(node_id="scan_0", fact_id="orders", source_id="erp_pg", table="public.orders",
                    period=JAN, projected_terms=["biz_day", "order_id", "emp_id", "amount"])
    lookup = LookupNode(node_id="lookup_0", edge_id="emp_at_as_of", source_id="dim_pg",
                        table="public.emp_org_scd2", snapshot_id="dim_snap_1",
                        temporal_mode="scd2_interval", as_of=T1, projected_columns=["emp_id", "dept_code"])
    join = JoinNode(node_id="join_0", left_id="scan_0", right_id="lookup_0", edge_id="emp_at_as_of")
    agg = AggregateNode(node_id="agg_0", input_id="join_0", group_terms=["current_dept"],
                        accumulators=[AggregateAccumulator(operand_id="amt", op="sum", measure_term="amount")])
    fe = FormulaEvalNode(node_id="eval", input_ids=["agg_0"], output_node="amt")
    ac = AssuranceCheckNode(node_id="assurance", input_id="eval", target_level="L2")
    logical = LogicalPlan(
        release_id="rel_1", release_fingerprint="a" * 32,
        nodes={n.node_id: n for n in (scan, lookup, join, agg, fe, ac)},
        root_id="assurance", assurance_target="L2",
    )
    stmt_fact = CompiledStatement(source_id="erp_pg", dialect="postgres", sql="SELECT 1",
                                  statement_digest="1" * 32, node_ids=["scan_0"])
    stmt_dim = CompiledStatement(source_id="dim_pg", dialect="postgres", sql="SELECT 1",
                                 statement_digest="2" * 32, node_ids=["lookup_0"])
    # Valid hybrid plan with both sources pinned.
    plan = PhysicalPlan(
        plan_id="p" * 32, logical=logical,
        decision=PushdownDecision(engine="hybrid_streaming", dialect="postgres",
                                  pushed_node_ids=["scan_0", "lookup_0"],
                                  local_node_ids=["join_0", "agg_0", "eval", "assurance"]),
        numeric_policy=NumericPolicy(), actor_domain="actor:1",
        source_pins={"erp_pg": "pin_erp", "dim_pg": "dim_snap_1"},
        statements=[stmt_fact, stmt_dim],
    )
    assert len(plan.statements) == 2

    # Fallback engine with unknown node_id, unpinned statement, missing pushed lookup, or pushed cross-source join MUST fail closed.
    bad_stmt = CompiledStatement(source_id="erp_pg", dialect="postgres", sql="SELECT 1",
                                 statement_digest="3" * 32, node_ids=["ghost_node"])
    with pytest.raises(ValidationError):
        PhysicalPlan.model_validate({**plan.wire(), "statements": [bad_stmt.wire()]})
    with pytest.raises(ValidationError):
        PhysicalPlan.model_validate({**plan.wire(), "source_pins": {"erp_pg": "pin_erp"}})
    # Missing pushed lookup statement in hybrid_streaming / python_exact_ref MUST fail (covered != pushed_set).
    for eng in ("hybrid_streaming", "python_exact_ref"):
        with pytest.raises(ValidationError):
            PhysicalPlan.model_validate({
                **plan.wire(),
                "decision": {**plan.decision.wire(), "engine": eng},
                "statements": [stmt_fact.wire()],
            })
    # Cross-source join pushed into SQL (even alone or on unrelated pinned source) MUST fail in all 3 engines.
    for eng in ("sql_pushdown", "hybrid_streaming", "python_exact_ref"):
        with pytest.raises(ValidationError):
            PhysicalPlan.model_validate({
                **plan.wire(),
                "decision": {
                    **plan.decision.wire(),
                    "engine": eng,
                    "pushed_node_ids": ["scan_0", "lookup_0", "join_0"],
                    "local_node_ids": ["agg_0", "eval", "assurance"],
                },
                "statements": [
                    stmt_fact.wire(),
                    stmt_dim.wire(),
                    CompiledStatement(source_id="erp_pg", dialect="postgres", sql="SELECT 1",
                                      statement_digest="4" * 32, node_ids=["join_0"]).wire(),
                ],
            })
    # Same-source join-only statement placed on an unrelated pinned source MUST fail in all 3 engines.
    same_lookup = LookupNode(node_id="lookup_s", edge_id="emp_at_order", source_id="erp_pg",
                             table="public.emp_org_scd2", temporal_mode="scd2_interval",
                             projected_columns=["emp_id", "dept_code"])
    same_join = JoinNode(node_id="join_s", left_id="scan_0", right_id="lookup_s", edge_id="emp_at_order")
    same_agg = AggregateNode(node_id="agg_s", input_id="join_s", group_terms=["order_dept"],
                             accumulators=[AggregateAccumulator(operand_id="amt", op="sum", measure_term="amount")])
    same_logical = LogicalPlan(
        release_id="rel_1", release_fingerprint="a" * 32,
        nodes={n.node_id: n for n in (scan, same_lookup, same_join, same_agg,
                                      FormulaEvalNode(node_id="eval", input_ids=["agg_s"], output_node="amt"),
                                      AssuranceCheckNode(node_id="assurance", input_id="eval", target_level="L2"))},
        root_id="assurance", assurance_target="L2",
    )
    # Valid same-source pushed join passes.
    valid_same_join = PhysicalPlan(
        plan_id="q" * 32, logical=same_logical,
        decision=PushdownDecision(engine="sql_pushdown", dialect="postgres",
                                  pushed_node_ids=["scan_0", "lookup_s", "join_s", "agg_s"],
                                  local_node_ids=["eval", "assurance"]),
        numeric_policy=NumericPolicy(), actor_domain="actor:1",
        source_pins={"erp_pg": "pin_erp", "other_pg": "pin_other"},
        statements=[CompiledStatement(source_id="erp_pg", dialect="postgres", sql="SELECT 1",
                                      statement_digest="5" * 32, node_ids=["scan_0", "lookup_s", "join_s", "agg_s"])],
    )
    assert len(valid_same_join.statements) == 1
    for eng in ("sql_pushdown", "hybrid_streaming", "python_exact_ref"):
        with pytest.raises(ValidationError):
            PhysicalPlan(
                plan_id="q" * 32, logical=same_logical,
                decision=PushdownDecision(engine=eng, dialect="postgres",
                                          pushed_node_ids=["scan_0", "lookup_s", "join_s"],
                                          local_node_ids=["agg_s", "eval", "assurance"]),
                numeric_policy=NumericPolicy(), actor_domain="actor:1",
                source_pins={"erp_pg": "pin_erp", "other_pg": "pin_other"},
                statements=[
                    CompiledStatement(source_id="erp_pg", dialect="postgres", sql="SELECT 1",
                                      statement_digest="6" * 32, node_ids=["scan_0", "lookup_s"]),
                    CompiledStatement(source_id="other_pg", dialect="postgres", sql="SELECT 1",
                                      statement_digest="7" * 32, node_ids=["join_s"]),
                ],
            )

    # AlignNode rejects duplicate inputs.
    with pytest.raises(ValidationError):
        AlignNode(node_id="align", input_ids=["agg_0", "agg_0"], align_terms=["current_dept"])

    # TemporalJoinProof rejects unmatched > input, reject policy with unmatched, or missing as_of_applied.
    jp = TemporalJoinProof(
        fact_id="orders", edge_id="emp_at_as_of", role="as_of_org", temporal_mode="scd2_interval",
        temporal_anchor="as_of_date", cardinality="N:1", unmatched_policy="allow_null",
        to_source_id="dim_pg", to_table="public.emp_org_scd2", to_source_pin="dim_snap_1",
        as_of_applied=T1, input_fact_rows=10, joined_rows=10, max_matches_per_fact=1,
        overlap_violations=0, unmatched_rows=2, statement_digests=["2" * 32], proof_digest="c" * 32,
    )
    assert jp.unmatched_rows == 2
    with pytest.raises(ValidationError):
        TemporalJoinProof.model_validate({**jp.wire(), "unmatched_rows": 88})
    with pytest.raises(ValidationError):
        TemporalJoinProof.model_validate({**jp.wire(), "unmatched_policy": "reject"})
    with pytest.raises(ValidationError):
        TemporalJoinProof.model_validate({**jp.wire(), "as_of_applied": None})

    # Per-fact AssuranceReceipt blocks masking one fact's missing_days via another fact's empty days.
    fp_ok = FactAssuranceProof(
        fact_id="f1", achieved_level="L2", raw_row_count=10, verified_empty_days=[date(2026, 1, 2)],
        control_digest="a" * 32, source_pin="p1", statement_digests=["1" * 32],
    )
    fp_gap = FactAssuranceProof(
        fact_id="f2", achieved_level="L1", raw_row_count=5, missing_days=[date(2026, 1, 2)],
        source_pin="p2", statement_digests=["2" * 32],
    )
    with pytest.raises(ValidationError):
        AssuranceReceipt(
            achieved_level="L2", requested_level="L2", trust_label="L2 · 越级",
            control_digest="a" * 32, verified_empty_days=[date(2026, 1, 2)],
            fact_proofs={"f1": fp_ok, "f2": fp_gap},
        )


def test_rule_schedule_bitemporal_restatement_and_probe_hardened_guards():
    leaf = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="status", op="eq", values=["PAID"]))
    # Named active layers without effective_predicate or lowered_predicate fail closed.
    with pytest.raises(ValidationError):
        RuleWindowSlice(period=JAN, active_layer_ids=["base_paid"], effective_predicate=None)
    s_ok = RuleWindowSlice(period=JAN, active_layer_ids=["base_paid"], effective_predicate=leaf)
    sched = CompiledRuleSchedule(
        fact_id="orders", day_term="biz_day", target_scope="population", period=JAN,
        slices=[s_ok], lowered_predicate=leaf, mdd_proof_digest="a" * 32,
    )
    assert sched.lowered_predicate == leaf
    with pytest.raises(ValidationError):
        CompiledRuleSchedule(
            fact_id="orders", day_term="biz_day", period=JAN,
            slices=[s_ok], lowered_predicate=None, mdd_proof_digest="a" * 32,
        )
    # Identity schedule with 0 rules passes.
    ident = CompiledRuleSchedule(
        fact_id="orders", day_term="biz_day", period=JAN,
        slices=[RuleWindowSlice(period=JAN)], lowered_predicate=None, mdd_proof_digest="b" * 32,
    )
    assert ident.lowered_predicate is None
    # Piecewise schedule mode supports up to 129 slices without relaxing the 128-node PredicateExpr bound.
    p1 = Period(start=date(2026, 1, 1), end=date(2026, 1, 16))
    p2 = Period(start=date(2026, 1, 16), end=date(2026, 2, 1))
    pw = CompiledRuleSchedule(
        fact_id="orders", day_term="biz_day", period=JAN, lowered_mode="piecewise_slices",
        slices=[RuleWindowSlice(period=p1, active_layer_ids=["base_paid"], effective_predicate=leaf),
                RuleWindowSlice(period=p2)],
        lowered_predicate=None, mdd_proof_digest="c" * 32,
    )
    assert pw.lowered_mode == "piecewise_slices" and pw.lowered_predicate is None
    with pytest.raises(ValidationError):
        CompiledRuleSchedule(
            fact_id="orders", day_term="biz_day", period=JAN, lowered_mode="piecewise_slices",
            slices=[s_ok], lowered_predicate=None, mdd_proof_digest="c" * 32,
        )

    # RuleConflictWitness distinguishes proved counterexample vs mdd_unknown_fail_closed.
    w_proved = RuleConflictWitness(
        left_layer_id="l1", right_layer_id="l2", proof_status="counterexample_proved",
        relation="different", typed_witness={"status": "PAID", "region": "WEST"},
        witness_description="status=PAID & region=WEST", overlapping_domain_digest="b" * 32,
    )
    assert w_proved.typed_witness["region"] == "WEST"
    with pytest.raises(ValidationError):
        RuleConflictWitness(
            left_layer_id="l1", right_layer_id="l2", proof_status="counterexample_proved",
            relation="unknown", witness_description="budget exceeded", overlapping_domain_digest="b" * 32,
        )

    # Sealed BiTemporalEvidence baseline + single-factor mutations (using genuine rule change g1 -> g2).
    g1 = _phase2_multirole_graph()
    g2 = _phase2_multirole_graph(rule_layers=[])
    r1 = ReleaseWrapperV2(release_id="rel_1", space_id="ws", version=1, definition=g1, fingerprint="1" * 32)
    r2 = ReleaseWrapperV2(release_id="rel_2", space_id="ws", version=2, definition=g2, fingerprint="2" * 32)
    r2_same_graph = ReleaseWrapperV2(release_id="rel_2b", space_id="ws", version=2, definition=g1, fingerprint="3" * 32)
    pins_0 = {"erp_pg": "pin_t0", "dim_pg": "dim_snap_1"}
    pins_1 = {"erp_pg": "pin_t1", "dim_pg": "dim_snap_1"}
    c00 = _sealed_cell(r1, T0, "100", pins_0)
    c01 = _sealed_cell(r1, T1, "115", pins_1)
    c11 = _sealed_cell(r2, T1, "140", pins_1)
    ev = BiTemporalEvidence(
        original_release=r1, current_release=r2, period=JAN,
        as_of_before=T0, as_of_after=T1, mode="ordered_data_first",
        cell_00=c00, cell_01=c01, cell_11=c11,
    )
    assert ev.cell_11.parent_total == "140"

    # Production TAE/TSE coordinates produced by execution_coordinates() MUST be accepted!
    from app.tally.tsm.identity import execution_coordinates
    from app.tally.v2_contracts import ExecutionRequestV2
    req_prod = ExecutionRequestV2(release_id=r1.release_id, purpose="restate", period=JAN, groups=["order_dept"], as_of=T0)
    prod_coords = {
        **execution_coordinates(g1, req_prod, "target"),
        "release_fingerprint": r1.fingerprint,
        "actor_domain": "actor:1",
        "source_pins": pins_0,
    }
    prod_cell = ExecutionResultV2(
        plan_id="p" * 16, parent_total="100", parent_operands={"amt": "100"},
        assurance=AssuranceReceipt(achieved_level="L2", requested_level="L2", trust_label="L2 · prod", control_digest="d" * 32),
        replay_material=prod_coords,
    )
    ev_prod = BiTemporalEvidence(
        original_release=r1, current_release=r2, period=JAN,
        as_of_before=T0, as_of_after=T1, mode="ordered_data_first",
        cell_00=prod_cell, cell_01=c01, cell_11=c11,
    )
    assert ev_prod.cell_00.replay_material["graph_fingerprint"] == digest(g1.wire())
    assert ev_prod.cell_00.replay_material["release_fingerprint"] == r1.fingerprint

    # Same release (pure data revision) is permitted!
    ev_same_rel = BiTemporalEvidence(
        original_release=r1, current_release=r1, period=JAN,
        as_of_before=T0, as_of_after=T1, mode="ordered_data_first",
        cell_00=c00, cell_01=c01, cell_11=c01,
    )
    assert ev_same_rel.original_release == ev_same_rel.current_release

    # Two releases wrapping the exact same DefinitionGraph with conflicting totals at same instant & pins MUST fail.
    with pytest.raises(ValidationError):
        BiTemporalEvidence(
            original_release=r1, current_release=r2_same_graph, period=JAN,
            as_of_before=T0, as_of_after=T1, mode="ordered_data_first",
            cell_00=c00, cell_01=c01, cell_11=_sealed_cell(r2_same_graph, T1, "140", pins_1),
        )

    # Mutations: wrong purpose, L1 cell, mismatched graph/release fingerprints, contradictory duplicate observation,
    # and same UTC instant written with different timezone offsets (+00:00 vs +08:00) having conflicting totals or pins.
    with pytest.raises(ValidationError):
        BiTemporalEvidence.model_validate({**ev.wire(), "cell_00": _sealed_cell(r1, T0, "100", pins_0, purpose="explore").wire()})
    with pytest.raises(ValidationError):
        BiTemporalEvidence.model_validate({**ev.wire(), "cell_00": _sealed_cell(r1, T0, "100", pins_0, level="L1").wire()})
    with pytest.raises(ValidationError):
        BiTemporalEvidence.model_validate({**ev.wire(), "cell_00": _sealed_cell(r1, T0, "100", pins_0, graph_fp=r1.fingerprint).wire()})
    with pytest.raises(ValidationError):
        BiTemporalEvidence.model_validate({**ev.wire(), "cell_00": _sealed_cell(r1, T0, "100", pins_0, release_fp="f" * 32).wire()})
    with pytest.raises(ValidationError):
        BiTemporalEvidence.model_validate({**ev_same_rel.wire(), "cell_11": _sealed_cell(r1, T1, "999", pins_1).wire()})
    t0_plus8 = T0.astimezone(timezone(timedelta(hours=8)))
    # Same UTC instant (+00:00 vs +08:00) with conflicting total MUST fail closed.
    with pytest.raises(ValidationError):
        BiTemporalEvidence(
            original_release=r1, current_release=r1, period=JAN,
            as_of_before=T0, as_of_after=t0_plus8, mode="ordered_data_first",
            cell_00=_sealed_cell(r1, T0, "100", pins_0),
            cell_01=_sealed_cell(r1, t0_plus8, "101", pins_0),
            cell_11=_sealed_cell(r1, t0_plus8, "101", pins_0),
        )
    # Same UTC instant (+00:00 vs +08:00) with different source_pins MUST fail closed.
    with pytest.raises(ValidationError):
        BiTemporalEvidence(
            original_release=r1, current_release=r2, period=JAN,
            as_of_before=T0, as_of_after=t0_plus8, mode="ordered_data_first",
            cell_00=_sealed_cell(r1, T0, "100", pins_0),
            cell_01=_sealed_cell(r1, t0_plus8, "100", pins_1),
            cell_11=_sealed_cell(r2, t0_plus8, "120", pins_1),
        )

    # BiTemporalAttributionResult: naive/reversed times rejected, insufficient_evidence supported.
    with pytest.raises(ValidationError):
        BiTemporalAttributionResult(
            method="bitemporal.ordered_data_first/1", period=JAN, as_of_before=T1, as_of_after=T0,
            original_reported="100", current_restated="101", total_delta="1",
            data_revision_delta="999", qualification_and_rule_delta="-998",
        )
    insuff = BiTemporalAttributionResult(
        status="insufficient_evidence", method="bitemporal.ordered_data_first/1",
        period=JAN, as_of_before=T0, as_of_after=T1, uncertain_items=["事实表缺少 known_at 列，无法还原历史所知。"],
    )
    assert insuff.total_delta is None

    # Probe specs enforce T-tags, named JoinKeyPair (no tuples), self-join guard, per-fact registration controls.
    rp = RelationProbeSpec(
        table="T1", dimension_table="T2", role="order_time_org",
        join_keys=[JoinKeyPair(fact_col="emp_id", dim_col="emp_id")],
        temporal_mode="scd2_interval", valid_from_col="valid_from", valid_to_col="valid_to", fact_day_col="order_day",
        dim_revision_col="dim_rev", dim_cancelled_col="dim_cancelled",
        fact_known_at_col="known_at", fact_key_cols=["oid"], fact_revision_mode="latest",
        fact_revision_col="rev_no", fact_cancelled_col="is_cancelled",
    )
    assert rp.table == "T1" and rp.dim_revision_col == "dim_rev" and rp.fact_known_at_col == "known_at"
    with pytest.raises(ValidationError):
        RelationProbeSpec(
            table="T1", dimension_table="T2", role="org",
            join_keys=[JoinKeyPair(fact_col="emp_id", dim_col="emp_id")],
            fact_revision_mode="latest",
        )
    with pytest.raises(ValidationError):
        RelationProbeSpec(
            table="public.orders", dimension_table="T2", role="org",
            join_keys=[JoinKeyPair(fact_col="emp_id", dim_col="emp_id")],
        )
    tp = TemporalProbeSpec(
        table="T1", day_col="order_day", key_cols=["oid"], revision_mode="increments",
        revision_col="rev_no", known_at_col="known_at", require_continuous_increments=True,
    )
    assert tp.require_continuous_increments is True
    summary = ProbeContrastSummary(probe_kind="relation_cardinality", table="T1", input_rows=10, matched_rows=10)
    assert summary.fanout_keys_count == 0 and summary.diagnostic_mode == "closed"
    raw_summary = ProbeContrastSummary(
        probe_kind="relation_cardinality", table="T1", diagnostic_mode="raw_only", input_rows=10, matched_rows=10
    )
    assert raw_summary.wire()["diagnostic_mode"] == "raw_only"

    ctrl_l2 = RosterBinding(mode="L2_batch_control", source_id="erp_pg")
    ctrl_l1 = RosterBinding(mode="L1_explore_only")
    cmd = RegistrationCommandV2(
        study_id="st_1", packet_id="pkt_12345678", expected_head_revision=1, option_digest="a" * 32,
        variant_index=0, period=JAN, roster_binding=ctrl_l2, fact_controls={"orders": ctrl_l2},
        assurance_level="L2", confirm_semantics=True, confirm_authority=True,
    )
    assert "orders" in cmd.fact_controls
    with pytest.raises(ValidationError):
        RegistrationCommandV2.model_validate({**cmd.wire(), "fact_controls": {"orders": ctrl_l1.wire()}})
    proj = SemanticProjectionDigest(
        proposal_digest="1" * 32, facts_digest="2" * 32, relations_digest="3" * 32,
        rule_layers_digest="4" * 32, controls_digest="5" * 32, combined_digest="6" * 32,
    )
    assert proj.combined_digest == "6" * 32
