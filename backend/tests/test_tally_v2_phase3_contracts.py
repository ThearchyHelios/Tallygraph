"""Phase 3.0.1 R1-hardened frozen contract invariant tests."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.tally.contracts import Period, digest
from app.tally.tsm.binding import Calendar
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
    PredicateExpr,
    PredicateLeaf,
    ReleaseWrapperV2,
    WorkflowBindingV2,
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
    space_id: str = "workspace",
    scalar_only: bool = False,
) -> ReleaseWrapperV2:
    if scalar_only:
        graph = DefinitionGraph(
            lifecycle=lifecycle,
            object_id=object_id,
            name=object_id,
            owner="owner",
            space_id=space_id,
            unit=unit,
            scalar_only=True,
            glossary=BusinessGlossary(terms={}),
            evaluation_scope={"calendar_zone": zone},
            facts={},
            operands={},
            formulas={},
            output="val",
            assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level=min_level),
            binding=PhysicalBindingV2(
                calendar=Calendar(zone=zone),
                workflow=WorkflowBindingV2(
                    workflow_id="wf1",
                    publication_event_id="ev1",
                    graph_version=1,
                    manifest_digest="a" * 32,
                    output_name="val",
                    start_input="start",
                ),
            ),
        )
    else:
        graph = DefinitionGraph(
            lifecycle=lifecycle,
            object_id=object_id,
            name=object_id,
            owner="owner",
            space_id=space_id,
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
    fp = digest(graph.wire())
    return ReleaseWrapperV2(release_id=release_id, space_id=space_id, version=1, definition=graph, fingerprint=fp)


def _pure_composite(
    rev: ReleaseWrapperV2,
    cost: ReleaseWrapperV2,
    *,
    release_id: str = "rel_margin",
    object_id: str = "gross_margin",
    unit: str = "",
    min_level: str = "L2",
    lifecycle: str = "published",
) -> ReleaseWrapperV2:
    graph = DefinitionGraph(
        lifecycle=lifecycle,
        object_id=object_id,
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
    return ReleaseWrapperV2(release_id=release_id, space_id="workspace", version=1, definition=graph, fingerprint=digest(graph.wire()))


def test_pure_metric_ref_rejects_phantom_population_workflow_and_bool_version():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY")
    ref = MetricRef(release_id=rev.release_id, object_id="revenue", version=1, fingerprint=rev.fingerprint)

    # Bool version rejected
    with pytest.raises(ValidationError):
        MetricRef.model_validate({"release_id": "rel_rev", "object_id": "revenue", "version": True, "fingerprint": rev.fingerprint})

    # Phantom population on pure metric_ref rejected
    with pytest.raises(ValidationError, match="evaluation_scope.population"):
        DefinitionGraph(
            lifecycle="published",
            object_id="bad_pop",
            name="坏组合",
            owner="owner",
            glossary=BusinessGlossary(terms={"region": GlossaryTerm(term_id="region", display_name="区", kind="dimension")}),
            evaluation_scope={"population": PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="region", op="eq", values=["E"]))},
            facts={},
            operands={},
            formulas={"rev": FormulaNode(node_id="rev", label="收入", op="metric_ref", metric_ref=ref)},
            output="rev",
            binding=PhysicalBindingV2(),
        )

    # Workflow binding on pure metric_ref rejected
    with pytest.raises(ValidationError, match="WorkflowBindingV2"):
        DefinitionGraph(
            lifecycle="published",
            object_id="bad_wf",
            name="坏组合",
            owner="owner",
            glossary=BusinessGlossary(terms={}),
            facts={},
            operands={},
            formulas={"rev": FormulaNode(node_id="rev", label="收入", op="metric_ref", metric_ref=ref)},
            output="rev",
            binding=PhysicalBindingV2(
                workflow=WorkflowBindingV2(
                    workflow_id="wf1", publication_event_id="ev1", graph_version=1,
                    manifest_digest="a" * 32, output_name="val", start_input="start",
                )
            ),
        )


def test_dag_bundle_hardened_edges_units_scalar_manifest_and_linked_groups():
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
        dependency_digest=_metric_dag_digest(parent, resolved, topo),
    )
    assert bundle.parent_release.release_id == "rel_margin"

    # Scalar child cleanly handled (no KeyError!)
    sc = _leaf_release("rel_scalar", "scalar_rev", unit="CNY", scalar_only=True)
    sc_parent = _pure_composite(sc, cost, release_id="rel_sc_p", object_id="sc_margin")
    sc_resolved = {"rel_scalar": sc, "rel_cost": cost}
    sc_topo = ["rel_scalar", "rel_cost"]
    MetricDagBundle(
        parent_release=sc_parent,
        resolved_releases=sc_resolved,
        topological_releases=sc_topo,
        dependency_digest=_metric_dag_digest(sc_parent, sc_resolved, sc_topo),
    )

    # CNY * 1 - kg * 1 rejected!
    cost_kg = _leaf_release("rel_cost_kg", "cost_kg", unit="kg")
    mul_graph = DefinitionGraph(
        lifecycle="published",
        object_id="mul_mismatch",
        name="量纲冲突",
        owner="owner",
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={
            "r": FormulaNode(node_id="r", label="r", op="metric_ref", metric_ref=MetricRef(release_id=rev.release_id, object_id="revenue", version=1, fingerprint=rev.fingerprint)),
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=cost_kg.release_id, object_id="cost_kg", version=1, fingerprint=cost_kg.fingerprint)),
            "one": FormulaNode(node_id="one", label="1", op="constant", constant_value="1"),
            "rm": FormulaNode(node_id="rm", label="rm", op="multiply", inputs=["r", "one"]),
            "cm": FormulaNode(node_id="cm", label="cm", op="multiply", inputs=["c", "one"]),
            "diff": FormulaNode(node_id="diff", label="diff", op="subtract", inputs=["rm", "cm"]),
        },
        output="diff",
        binding=PhysicalBindingV2(),
    )
    mul_parent = ReleaseWrapperV2(release_id="rel_mul", space_id="workspace", version=1, definition=mul_graph, fingerprint=digest(mul_graph.wire()))
    mul_res = {"rel_rev": rev, "rel_cost_kg": cost_kg}
    mul_topo = ["rel_rev", "rel_cost_kg"]
    with pytest.raises(ValidationError, match="不同单位量纲"):
        MetricDagBundle(
            parent_release=mul_parent,
            resolved_releases=mul_res,
            topological_releases=mul_topo,
            dependency_digest=_metric_dag_digest(mul_parent, mul_res, mul_topo),
        )

    # L2 root -> published L3 middle -> L2 leaf MUST be rejected!
    mid_l3 = _pure_composite(rev, cost, release_id="rel_mid_l3", object_id="mid_l3", min_level="L3")
    root_l2_graph = DefinitionGraph(
        lifecycle="published",
        object_id="root_l2",
        name="根",
        owner="owner",
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={"m": FormulaNode(node_id="m", label="m", op="metric_ref", metric_ref=MetricRef(release_id="rel_mid_l3", object_id="mid_l3", version=1, fingerprint=mid_l3.fingerprint))},
        output="m",
        assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level="L2"),
        binding=PhysicalBindingV2(),
    )
    root_l2 = ReleaseWrapperV2(release_id="rel_root_l2", space_id="workspace", version=1, definition=root_l2_graph, fingerprint=digest(root_l2_graph.wire()))
    r3 = {"rel_rev": rev, "rel_cost": cost, "rel_mid_l3": mid_l3}
    t3 = ["rel_rev", "rel_cost", "rel_mid_l3"]
    with pytest.raises(ValidationError, match="最低 L3"):
        MetricDagBundle(
            parent_release=root_l2,
            resolved_releases=r3,
            topological_releases=t3,
            dependency_digest=_metric_dag_digest(root_l2, r3, t3),
        )

    # Phantom linked player member rejected!
    with pytest.raises(ValidationError, match="不存在的节点"):
        MetricDagBundle(
            parent_release=parent,
            resolved_releases=resolved,
            topological_releases=topo,
            linked_player_groups=[LinkedPlayerGroup(group_id="bad", member_nodes=["phantom_node"], reason="bad")],
            dependency_digest=_metric_dag_digest(parent, resolved, topo),
        )

    # Substituted graph with unchanged manifest fingerprint rejected!
    tampered_rev = rev.model_copy(update={"definition": rev.definition.model_copy(update={"name": "被篡改"})})
    tampered_res = {"rel_rev": tampered_rev, "rel_cost": cost}
    with pytest.raises(ValidationError, match="禁止替换定义图"):
        MetricDagBundle(
            parent_release=parent,
            resolved_releases=tampered_res,
            topological_releases=topo,
            dependency_digest=_metric_dag_digest(parent, tampered_res, topo),
        )


def test_composite_result_reconciles_dag_watermarks_pins_and_exact_totals():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY", min_level="L3")
    cost = _leaf_release("rel_cost", "cost", unit="CNY", min_level="L2")
    parent = _pure_composite(rev, cost, min_level="L2")
    resolved = {"rel_rev": rev, "rel_cost": cost}
    topo = ["rel_rev", "rel_cost"]
    dag = MetricDagBundle(
        parent_release=parent,
        resolved_releases=resolved,
        topological_releases=topo,
        dependency_digest=_metric_dag_digest(parent, resolved, topo),
    )

    period = Period(start="2026-01-01", end="2026-02-01")
    t_rev = datetime(2026, 2, 1, 8, 0, tzinfo=timezone(timedelta(hours=8)))  # 2026-02-01T00:00Z
    t_cost = datetime(2026, 2, 1, 2, 0, tzinfo=timezone(timedelta(hours=8)))  # 2026-01-31T18:00Z >= 16:00Z cut!
    dep_rev = MetricDependencyPin(
        release_id="rel_rev", object_id="revenue", version=1,
        release_fingerprint=rev.fingerprint, graph_fingerprint=digest(rev.definition.wire()),
        referenced_nodes=["rel_margin:rev"], unit="CNY", achieved_level="L3",
        source_pins={"s1": "p1"}, latest_closed_watermark=t_rev, parent_total="100",
    )
    dep_cost = MetricDependencyPin(
        release_id="rel_cost", object_id="cost", version=1,
        release_fingerprint=cost.fingerprint, graph_fingerprint=digest(cost.definition.wire()),
        referenced_nodes=["rel_margin:cost"], unit="CNY", achieved_level="L2",
        source_pins={"s2": "p2"}, latest_closed_watermark=t_cost, parent_total="60",
    )
    closure = CommonWatermarkClosure(
        parent_release_id="rel_margin",
        parent_fingerprint=parent.fingerprint,
        period=period,
        calendar=Calendar(zone="Asia/Shanghai"),
        dependencies=[dep_rev, dep_cost],
        common_watermark=t_cost,
        minimum_achieved_level="L2",
    )

    def _res(rel: ReleaseWrapperV2, level: str, total: str, pins: dict[str, str]) -> ExecutionResultV2:
        return ExecutionResultV2(
            plan_id="p" * 32,
            parent_total=total,
            assurance=AssuranceReceipt(
                requested_level=level, achieved_level=level, trust_label=f"{level} ok", control_digest="f" * 32,
            ),
            replay_material={
                "release_id": rel.release_id,
                "release_fingerprint": rel.fingerprint,
                "graph_fingerprint": digest(rel.definition.wire()),
                "period": period.wire(),
                "actor_domain": "dom1",
                "groups": [],
                "source_pins": pins,
            },
        )

    valid = CompositeExecutionResultV3(
        dag=dag,
        parent_result=_res(parent, "L2", "2/5", {"s1": "p1", "s2": "p2"}),
        child_results={
            "rel_rev": _res(rev, "L3", "100", {"s1": "p1"}),
            "rel_cost": _res(cost, "L2", "60", {"s2": "p2"}),
        },
        watermark_closure=closure,
    )
    assert valid.parent_result.parent_total == "2/5"

    # Dropping L2 child + pin together to fake L3 MUST fail because dag still requires rel_cost!
    bad_closure = CommonWatermarkClosure(
        parent_release_id="rel_margin",
        parent_fingerprint=parent.fingerprint,
        period=period,
        calendar=Calendar(zone="Asia/Shanghai"),
        dependencies=[dep_rev],
        common_watermark=t_rev,
        minimum_achieved_level="L3",
    )
    with pytest.raises(ValidationError, match="完全一致"):
        CompositeExecutionResultV3(
            dag=dag,
            parent_result=_res(parent, "L3", "2/5", {"s1": "p1"}),
            child_results={"rel_rev": _res(rev, "L3", "100", {"s1": "p1"})},
            watermark_closure=bad_closure,
        )

    # Numeric epoch timestamp & watermark before period end rejected!
    with pytest.raises(ValidationError, match="数值或布尔时间戳"):
        MetricDependencyPin.model_validate({**dep_rev.wire(), "latest_closed_watermark": 0})
    early_dep = dep_cost.model_copy(update={"latest_closed_watermark": datetime(2026, 1, 15, 0, 0, tzinfo=UTC)})
    with pytest.raises(ValidationError, match="早于期间截止边界"):
        CommonWatermarkClosure(
            parent_release_id="rel_margin", parent_fingerprint=parent.fingerprint, period=period,
            calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_rev, early_dep],
            common_watermark=early_dep.latest_closed_watermark, minimum_achieved_level="L2",
        )


def test_planner_axis_and_multidim_strict_contracts():
    p_cur = Period(start="2026-02-01", end="2026-03-01")
    p_ref = Period(start="2026-01-01", end="2026-02-01")
    goal = AnalysisGoal(goal="locate_drivers", comparing=True, groups=["region"], max_plan_nodes=4, max_query_cost=5)
    obs = ObservationReuseRef(
        observation_id="obs1", release_fingerprint="a" * 32, side="target", period=p_cur,
        groups=["region"], source_pins_digest="b" * 32, actor_domain="dom1",
    )
    step = PlannedMethodStep(
        step_id="s1", method_id="c05_additive", operation="C05", sides=["target", "reference"],
        groups=["region"], estimated_cost=2, reused_observations=[obs], required_proofs=["partition_complete"],
    )
    plan = AnalysisPlanV3(
        plan_id="p" * 32, edition=EDITION_V3, goal=goal, release_fingerprint="a" * 32,
        actor_domain="dom1", source_pins_digest="b" * 32, period=p_cur, reference_period=p_ref,
        selected_steps=[step], explored_nodes=2, explored_cost=3,
    )
    assert plan.complete is True

    # Cross-actor reuse rejected!
    with pytest.raises(ValidationError, match="跨主体授权域"):
        AnalysisPlanV3(
            plan_id="p" * 32, goal=goal, release_fingerprint="a" * 32,
            actor_domain="dom_other", source_pins_digest="b" * 32, period=p_cur, reference_period=p_ref,
            selected_steps=[step],
        )

    # Disjoint common axes rejected!
    a1 = AxisCandidate(term_id="r1", label="大区", origin="direct_fact", identity_signature="f1.r", fact_coverage=["f1"])
    a2 = AxisCandidate(term_id="r2", label="渠道", origin="direct_fact", identity_signature="f2.c", fact_coverage=["f2"])
    with pytest.raises(ValidationError, match="事实覆盖域"):
        AxisDiscoveryResult(common_axes=[a1, a2], criterion="common")

    # Boolean cell index & impossible 1-cell cancellation rejected!
    with pytest.raises(ValidationError):
        MultiDimCandidate.model_validate({
            "candidate_id": "c" * 32, "predicate": {"region": "E"}, "labels": ["华东"],
            "cells": [True], "support": [1, 1], "global_net": "10", "abs_upper_bound": "10",
            "cancellation_ratio": "0", "rank": 1,
        })
    with pytest.raises(ValidationError, match="单格切片不可能发生子格正负抵消"):
        MultiDimCandidate(
            candidate_id="c" * 32, predicate={"region": "E"}, labels=["华东"],
            cells=[0], support=[1, 1], global_net="0", abs_upper_bound="10",
            cancellation_ratio="1", rank=1, reserved_for_cancellation=True,
        )

    # Complete search with zero visits on non-empty cells rejected!
    with pytest.raises(ValidationError, match="visited 不得为 0"):
        MultiDimSearchResult(
            groups=["region", "channel"], total_cells=4, candidates=[],
            searched_axes=[["region"]], visited=0, complete=True, scope_disclosure="全量",
        )
