"""Phase 3.0 frozen contract invariant tests (cross-metric DAG, goal-driven planner & multi-dim discovery)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.tally.contracts import Period, digest
from app.tally.v2_contracts import (
    EDITION_V3,
    AnalysisGoal,
    AnalysisPlanV3,
    AssurancePolicy,
    AssuranceReceipt,
    AxisCandidate,
    AxisDiscoveryResult,
    AxisRejection,
    BatchControlRef,
    BusinessGlossary,
    CommonWatermarkClosure,
    CompositeExecutionResultV3,
    DefinitionGraph,
    ExecutionResultV2,
    FactBindingV2,
    FactSpec,
    FormulaNode,
    GlossaryTerm,
    LinkedPlayerGroup,
    MetricDagBundle,
    MetricDependencyPin,
    MetricRef,
    MultiDimCandidate,
    MultiDimSearchResult,
    ObservationReuseRef,
    OperandSpec,
    PhysicalBindingV2,
    PlannedMethodStep,
    ReleaseWrapperV2,
)
from app.tally.v2_contracts.phase3_planning import _metric_dag_digest


def _leaf_release(
    release_id: str,
    object_id: str,
    *,
    unit: str = "CNY",
    lifecycle: str = "published",
    min_level: str = "L2",
    zone: str = "Asia/Shanghai",
) -> ReleaseWrapperV2:
    from app.tally.tsm.binding import Calendar

    graph = DefinitionGraph(
        lifecycle=lifecycle,
        object_id=object_id,
        name=object_id,
        owner="owner",
        unit=unit,
        glossary=BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
            "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit=unit),
        }),
        evaluation_scope={"calendar_zone": zone},
        facts={"f1": FactSpec(fact_id="f1", label="事实", grain_terms=["eid"], day_term="day")},
        operands={"m1": OperandSpec(operand_id="m1", label="金额", fact_id="f1", op="sum", measure_term="amt", unit=unit)},
        formulas={},
        output="m1",
        assurance=AssurancePolicy(
            enterprise_floor="L2",
            minimum_publish_level=min_level,
            batch_controls=[BatchControlRef(source_id="src1", fact_id="f1", watermark_column="wm")]
            if min_level == "L2"
            else [],
            rosters=[] if min_level == "L2" else [{
                "fact_id": "f1",
                "source_id": "src_roster",
                "table": "roster_tbl",
                "snapshot_id": "snap_r1",
                "day_column": "d",
                "key_columns": ["eid"],
                "content_digest": "a" * 32,
                "independent_attested": True,
            }],
        ),
        binding=PhysicalBindingV2(
            calendar=Calendar(zone=zone),
            facts={"f1": FactBindingV2(
                fact_id="f1",
                source_id="src1",
                table="tbl1",
                snapshot_id="snap_f1",
                day_column="d",
                term_columns={"day": "d", "eid": "eid", "amt": "amt"},
            )},
        ),
    )
    fp = digest([release_id, graph.wire()])
    return ReleaseWrapperV2(release_id=release_id, space_id="workspace", version=1, definition=graph, fingerprint=fp)


def _pure_composite(rev: ReleaseWrapperV2, cost: ReleaseWrapperV2, *, unit: str = "", min_level: str = "L2") -> ReleaseWrapperV2:
    graph = DefinitionGraph(
        lifecycle="published",
        object_id="gross_margin",
        name="毛利率",
        owner="owner",
        unit=unit,
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={
            "rev": FormulaNode(
                node_id="rev",
                label="收入",
                op="metric_ref",
                metric_ref=MetricRef(release_id=rev.release_id, object_id=rev.definition.object_id, version=rev.version, fingerprint=rev.fingerprint),
            ),
            "cost": FormulaNode(
                node_id="cost",
                label="成本",
                op="metric_ref",
                metric_ref=MetricRef(release_id=cost.release_id, object_id=cost.definition.object_id, version=cost.version, fingerprint=cost.fingerprint),
            ),
            "profit": FormulaNode(node_id="profit", label="毛利", op="subtract", inputs=["rev", "cost"]),
            "rate": FormulaNode(node_id="rate", label="毛利率", op="divide", inputs=["profit", "rev"], unit=unit),
        },
        output="rate",
        assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level=min_level),
        binding=PhysicalBindingV2(),
    )
    fp = digest(["rel_margin", graph.wire()])
    return ReleaseWrapperV2(release_id="rel_margin", space_id="workspace", version=1, definition=graph, fingerprint=fp)


def test_pure_metric_ref_graph_and_dag_bundle_invariants():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY")
    cost = _leaf_release("rel_cost", "cost", unit="CNY")
    parent = _pure_composite(rev, cost)
    resolved = {"rel_rev": rev, "rel_cost": cost}
    topo = ["rel_rev", "rel_cost"]
    bundle = MetricDagBundle(
        parent_release=parent,
        resolved_releases=resolved,
        topological_releases=topo,
        linked_player_groups=[LinkedPlayerGroup(group_id="rev_coupled", member_nodes=["profit", "rev"], shared_primitives=["rev"], reason="共享收入分母")],
        dependency_digest=_metric_dag_digest(resolved, topo),
    )
    assert bundle.parent_release.release_id == "rel_margin"

    # Unit mismatch across add/subtract through metric_ref MUST fail closed even with blank node unit.
    cost_kg = _leaf_release("rel_cost_kg", "cost", unit="kg")
    bad_parent = _pure_composite(rev, cost_kg)
    bad_resolved = {"rel_rev": rev, "rel_cost_kg": cost_kg}
    bad_topo = ["rel_rev", "rel_cost_kg"]
    with pytest.raises(ValidationError, match="禁止直接加减不同单位"):
        MetricDagBundle(
            parent_release=bad_parent,
            resolved_releases=bad_resolved,
            topological_releases=bad_topo,
            dependency_digest=_metric_dag_digest(bad_resolved, bad_topo),
        )

    # Published L3 parent cannot depend on L2 child.
    l3_parent = _pure_composite(rev, cost, min_level="L3")
    with pytest.raises(ValidationError, match="最低 L3"):
        MetricDagBundle(
            parent_release=l3_parent,
            resolved_releases=resolved,
            topological_releases=topo,
            dependency_digest=_metric_dag_digest(resolved, topo),
        )


def test_common_watermark_closure_and_composite_result_invariants():
    t1 = datetime(2026, 1, 31, 18, 0, tzinfo=timezone(timedelta(hours=8)))  # 10:00Z
    t2 = datetime(2026, 1, 31, 9, 30, tzinfo=UTC)  # earlier!
    period = Period(start="2026-01-01", end="2026-02-01")
    dep1 = MetricDependencyPin(
        node_id="rev", release_id="rel_rev", object_id="revenue", version=1,
        release_fingerprint="a" * 32, graph_fingerprint="b" * 32, unit="CNY",
        achieved_level="L3", source_pins={"s1": "p1"}, latest_closed_watermark=t1, parent_total="100",
    )
    dep2 = MetricDependencyPin(
        node_id="cost", release_id="rel_cost", object_id="cost", version=1,
        release_fingerprint="c" * 32, graph_fingerprint="d" * 32, unit="CNY",
        achieved_level="L2", source_pins={"s2": "p2"}, latest_closed_watermark=t2, parent_total="60",
    )
    closure = CommonWatermarkClosure(
        parent_release_id="rel_margin",
        parent_fingerprint="e" * 32,
        period=period,
        calendar_zone="Asia/Shanghai",
        dependencies=[dep1, dep2],
        common_watermark=t2,
        minimum_achieved_level="L2",
    )
    assert closure.minimum_achieved_level == "L2"

    # Cannot upgrade minimum_achieved_level above worst child or claim later watermark.
    with pytest.raises(ValidationError, match="最小值"):
        CommonWatermarkClosure(
            parent_release_id="rel_margin", parent_fingerprint="e" * 32, period=period,
            calendar_zone="Asia/Shanghai", dependencies=[dep1, dep2],
            common_watermark=t2, minimum_achieved_level="L3",
        )
    with pytest.raises(ValidationError, match="最早 UTC"):
        CommonWatermarkClosure(
            parent_release_id="rel_margin", parent_fingerprint="e" * 32, period=period,
            calendar_zone="Asia/Shanghai", dependencies=[dep1, dep2],
            common_watermark=t1, minimum_achieved_level="L2",
        )

    def _exec_res(level: str, total: str, pins: dict[str, str]) -> ExecutionResultV2:
        return ExecutionResultV2(
            plan_id="p" * 32,
            parent_total=total,
            assurance=AssuranceReceipt(
                requested_level=level,
                achieved_level=level,
                trust_label=f"{level} ok",
                control_digest="f" * 32 if level != "L1" else None,
            ),
            replay_material={"source_pins": pins},
        )

    # CompositeExecutionResultV3 forbids parent claiming L3 when closure floor is L2.
    with pytest.raises(ValidationError, match="不得高于任一依赖子指标"):
        CompositeExecutionResultV3(
            parent_result=_exec_res("L3", "2/5", {"s1": "p1", "s2": "p2"}),
            child_results={
                "rel_rev": _exec_res("L3", "100", {"s1": "p1"}),
                "rel_cost": _exec_res("L2", "60", {"s2": "p2"}),
            },
            watermark_closure=closure,
        )


def test_goal_driven_plan_axis_and_multidim_honesty_invariants():
    goal = AnalysisGoal(goal="locate_drivers", comparing=True, groups=["region"], max_plan_nodes=4, max_query_cost=5)
    step = PlannedMethodStep(
        step_id="s1",
        method_id="c05_additive",
        operation="C05",
        sides=["target", "reference"],
        groups=["region"],
        estimated_cost=2,
        reused_observations=[ObservationReuseRef(
            observation_id="obs1", release_fingerprint="a" * 32, side="target",
            groups=["region"], source_pins_digest="b" * 32, actor_domain="dom1",
        )],
        required_proofs=["partition_complete"],
    )
    plan = AnalysisPlanV3(
        plan_id="p" * 32,
        edition=EDITION_V3,
        goal=goal,
        release_fingerprint="a" * 32,
        selected_steps=[step],
    )
    assert plan.complete is True

    # Cross-version observation reuse MUST fail closed.
    with pytest.raises(ValidationError, match="跨发布版本"):
        AnalysisPlanV3(
            plan_id="p" * 32, goal=goal, release_fingerprint="z" * 32, selected_steps=[step],
        )

    # Unexplored branches require complete=False.
    with pytest.raises(ValidationError, match="complete 必须为 False"):
        AnalysisPlanV3(
            plan_id="p" * 32, goal=goal, release_fingerprint="a" * 32,
            selected_steps=[step], unexplored_branches=["c08_joint"], complete=True,
        )

    # Axis deduplication & disjointness.
    a1 = AxisCandidate(term_id="region", label="大区", origin="direct_fact", identity_signature="f1.region", fact_coverage=["f1"])
    a2 = AxisCandidate(term_id="region_dup", label="大区副本", origin="direct_fact", identity_signature="f1.region", fact_coverage=["f1"])
    with pytest.raises(ValidationError, match="等价身份签名"):
        AxisDiscoveryResult(common_axes=[a1, a2], criterion="common")
    with pytest.raises(ValidationError, match="同时出现"):
        AxisDiscoveryResult(
            common_axes=[a1],
            rejected_axes=[AxisRejection(term_id="region", code="dup", reason="bad")],
            criterion="common",
        )

    # MultiDimCandidate enforces safe upper bound >= |global_net| and exact cancellation_ratio.
    cand = MultiDimCandidate(
        candidate_id="c" * 32,
        predicate={"region": "east"},
        labels=["华东"],
        cells=[0, 1],
        support=[10, 12],
        global_net="0",
        abs_upper_bound="100",
        cancellation_ratio="1",
        rank=1,
        reserved_for_cancellation=True,
    )
    assert cand.reserved_for_cancellation is True
    with pytest.raises(ValidationError, match="abs_upper_bound"):
        MultiDimCandidate(
            candidate_id="c" * 32, predicate={"region": "east"}, labels=["华东"],
            cells=[0], support=[1, 1], global_net="-50", abs_upper_bound="20",
            cancellation_ratio="0", rank=1,
        )

    # Truncated multi-dim search MUST disclose "已检查范围内".
    with pytest.raises(ValidationError, match="已检查范围内"):
        MultiDimSearchResult(
            groups=["region", "channel"],
            candidates=[cand],
            searched_axes=[["region"]],
            unvisited_axes=[["region", "channel"]],
            complete=False,
            scope_disclosure="全部结果",
        )
