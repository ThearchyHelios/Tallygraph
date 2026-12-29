"""Phase 3.0.2 R1-hardened frozen contract invariant tests."""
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
    BatchControlRef,
    BusinessGlossary,
    CertifiedJointCell,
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
    MultiDimCoverage,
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
    source_id: str = "src1",
    domain: str = "signed",
    scalar_only: bool = False,
) -> ReleaseWrapperV2:
    if scalar_only:
        graph = DefinitionGraph(
            lifecycle=lifecycle,
            object_id=object_id,
            name=object_id,
            owner="owner",
            unit=unit,
            scalar_only=True,
            glossary=BusinessGlossary(terms={}),
            facts={},
            operands={},
            formulas={},
            output="val",
            assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level=min_level),
            binding=PhysicalBindingV2(
                workflow=WorkflowBindingV2(
                    workflow_id="wf1", publication_event_id="ev1", graph_version=1,
                    manifest_digest="a" * 32, output_name="val", start_input="start",
                )
            ),
        )
    else:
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
            facts={"f1": FactSpec(fact_id="f1", label="事实", grain_terms=["eid"], day_term="day")},
            operands={"m1": OperandSpec(operand_id="m1", label="金额", fact_id="f1", op="sum", measure_term="amt", unit=unit, domain=domain)},
            formulas={},
            output="m1",
            assurance=AssurancePolicy(
                enterprise_floor="L2",
                minimum_publish_level=min_level,
                batch_controls=[BatchControlRef(source_id=source_id, fact_id="f1", watermark_column="wm")]
                if min_level == "L2"
                else [],
                rosters=[] if min_level == "L2" else [{
                    "fact_id": "f1",
                    "source_id": f"{source_id}_roster",
                    "table": "roster_tbl",
                    "snapshot_id": "snap_r1",
                    "day_column": "d",
                    "key_columns": ["eid"],
                    "content_digest": "a" * 32,
                    "independent_attested": True,
                }],
            ),
            binding=PhysicalBindingV2(
                facts={"f1": FactBindingV2(
                    fact_id="f1",
                    source_id=source_id,
                    table="tbl1",
                    snapshot_id="snap_f1",
                    day_column="d",
                    term_columns={"day": "d", "eid": "eid", "amt": "amt"},
                )},
            ),
        )
    return ReleaseWrapperV2(release_id=release_id, space_id="workspace", version=1, definition=graph, fingerprint=digest(graph.wire()))


def _pure_composite(
    rev: ReleaseWrapperV2,
    cost: ReleaseWrapperV2,
    *,
    release_id: str = "rel_margin",
    object_id: str = "gross_margin",
    unit: str = "",
    min_level: str = "L2",
) -> ReleaseWrapperV2:
    graph = DefinitionGraph(
        lifecycle="published",
        object_id=object_id,
        name="毛利率",
        owner="owner",
        unit=unit,
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={
            "rev": FormulaNode(
                node_id="rev", label="收入", op="metric_ref",
                metric_ref=MetricRef(release_id=rev.release_id, object_id=rev.definition.object_id, version=rev.version, fingerprint=rev.fingerprint),
            ),
            "cost": FormulaNode(
                node_id="cost", label="成本", op="metric_ref",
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


def test_pure_metric_ref_nested_deferred_and_relabel_guards():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY")
    cost_kg = _leaf_release("rel_cost_kg", "cost_kg", unit="kg", source_id="src2")

    # Nested deferred refs in hybrid graph are accepted by DefinitionGraph for DAG resolution.
    ref1 = MetricRef(release_id=rev.release_id, object_id="revenue", version=1, fingerprint=rev.fingerprint)
    hybrid = DefinitionGraph(
        lifecycle="published",
        object_id="hybrid_nested",
        name="混合嵌套",
        owner="owner",
        unit="CNY",
        glossary=BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
            "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
        }),
        facts={"f1": FactSpec(fact_id="f1", label="事实", grain_terms=["eid"], day_term="day")},
        operands={"m1": OperandSpec(operand_id="m1", label="本地", fact_id="f1", op="sum", measure_term="amt", unit="CNY")},
        formulas={
            "r1": FormulaNode(node_id="r1", label="r1", op="metric_ref", metric_ref=ref1),
            "r2": FormulaNode(node_id="r2", label="r2", op="metric_ref", metric_ref=ref1),
            "sub": FormulaNode(node_id="sub", label="sub", op="add", inputs=["r1", "r2"]),
            "tot": FormulaNode(node_id="tot", label="tot", op="add", inputs=["m1", "sub"]),
        },
        output="tot",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="f1", watermark_column="wm")]),
        binding=PhysicalBindingV2(facts={"f1": FactBindingV2(fact_id="f1", source_id="src1", table="t1", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"})}),
    )
    assert hybrid.output == "tot"

    # kg * 1 explicitly relabeled as CNY MUST be rejected!
    bad_relabel = DefinitionGraph(
        lifecycle="published",
        object_id="bad_relabel",
        name="偷换量纲",
        owner="owner",
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={
            "k": FormulaNode(node_id="k", label="k", op="metric_ref", metric_ref=MetricRef(release_id="rel_cost_kg", object_id="cost_kg", version=1, fingerprint=cost_kg.fingerprint)),
            "one": FormulaNode(node_id="one", label="1", op="constant", constant_value="1"),
            "fake_cny": FormulaNode(node_id="fake_cny", label="假CNY", op="multiply", inputs=["k", "one"], unit="CNY"),
        },
        output="fake_cny",
        binding=PhysicalBindingV2(),
    )
    bad_parent = ReleaseWrapperV2(release_id="rel_bad_relabel", space_id="workspace", version=1, definition=bad_relabel, fingerprint=digest(bad_relabel.wire()))
    with pytest.raises(ValidationError, match="禁止用显式单位 CNY 改写量纲"):
        MetricDagBundle(
            parent_release=bad_parent,
            resolved_releases={"rel_cost_kg": cost_kg},
            topological_releases=["rel_cost_kg"],
            dependency_digest=_metric_dag_digest(bad_parent, {"rel_cost_kg": cost_kg}, ["rel_cost_kg"]),
        )

    # Lossy sub-minute offset (+01:00:30) rejected!
    with pytest.raises(ValidationError, match="整分钟"):
        MetricDependencyPin.model_validate({
            "release_id": "rel_rev", "object_id": "revenue", "version": 1,
            "release_fingerprint": rev.fingerprint, "graph_fingerprint": digest(rev.definition.wire()),
            "referenced_nodes": ["rel_p:r1"], "unit": "CNY", "achieved_level": "L2",
            "source_pins": {"src1": "p1"}, "latest_closed_watermark": "2026-02-01T08:00:00+01:00:30",
            "parent_total": "10",
        })


def test_composite_bottom_up_reconciliation_watermarks_aliases_and_domains():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY", min_level="L2", source_id="src1", domain="positive")
    cost = _leaf_release("rel_cost", "cost", unit="CNY", min_level="L2", source_id="src2")
    mid_g = DefinitionGraph(
        lifecycle="published",
        object_id="gross_profit",
        name="毛利",
        owner="owner",
        unit="CNY",
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={
            "r": FormulaNode(node_id="r", label="r", op="metric_ref", metric_ref=MetricRef(release_id="rel_rev", object_id="revenue", version=1, fingerprint=rev.fingerprint)),
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id="rel_cost", object_id="cost", version=1, fingerprint=cost.fingerprint)),
            "p": FormulaNode(node_id="p", label="p", op="subtract", inputs=["r", "c"]),
        },
        output="p",
        binding=PhysicalBindingV2(),
    )
    mid = ReleaseWrapperV2(release_id="rel_mid", space_id="workspace", version=1, definition=mid_g, fingerprint=digest(mid_g.wire()))
    top_g = DefinitionGraph(
        lifecycle="published",
        object_id="margin_rate",
        name="毛利率",
        owner="owner",
        glossary=BusinessGlossary(terms={}),
        facts={},
        operands={},
        formulas={
            "p": FormulaNode(node_id="p", label="p", op="metric_ref", metric_ref=MetricRef(release_id="rel_mid", object_id="gross_profit", version=1, fingerprint=mid.fingerprint)),
            "r2": FormulaNode(node_id="r2", label="r2", op="metric_ref", metric_ref=MetricRef(release_id="rel_rev", object_id="revenue", version=1, fingerprint=rev.fingerprint)),
            "rate": FormulaNode(node_id="rate", label="rate", op="divide", inputs=["p", "r2"]),
        },
        output="rate",
        binding=PhysicalBindingV2(),
    )
    top = ReleaseWrapperV2(release_id="rel_top", space_id="workspace", version=1, definition=top_g, fingerprint=digest(top_g.wire()))
    resolved = {"rel_rev": rev, "rel_cost": cost, "rel_mid": mid}
    topo = ["rel_rev", "rel_cost", "rel_mid"]
    dag = MetricDagBundle(
        parent_release=top, resolved_releases=resolved, topological_releases=topo,
        dependency_digest=_metric_dag_digest(top, resolved, topo),
    )

    period = Period(start="2026-01-01", end="2026-02-01")
    wm_rev = datetime(2026, 2, 1, 8, 0, tzinfo=timezone(timedelta(hours=8)))  # 00:00Z
    wm_cost = datetime(2026, 2, 1, 2, 0, tzinfo=timezone(timedelta(hours=8)))  # 2026-01-31T18:00Z

    def _mk_res(rel: ReleaseWrapperV2, total: str, pins: dict[str, str], *, operands=None, wm: datetime | None = None, side="target", purpose="explore", scope_filters=None):
        mat = {
            "release_id": rel.release_id,
            "release_fingerprint": rel.fingerprint,
            "graph_fingerprint": digest(rel.definition.wire()),
            "period": period.wire(),
            "actor_domain": "dom1",
            "groups": [],
            "side": side,
            "purpose": purpose,
            "scope_filters": scope_filters,
            "source_pins": pins,
        }
        if wm is not None and rel.definition.assurance.batch_controls:
            ctrl = rel.definition.assurance.batch_controls[0]
            mat["proof_inputs"] = {ctrl.fact_id: {"controls": [[ctrl.wire(), wm.isoformat(), wm.isoformat()]]}}
        return ExecutionResultV2(
            plan_id="p" * 32,
            parent_total=total,
            parent_operands=operands or {},
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="f" * 32),
            replay_material=mat,
        )

    dep_rev = MetricDependencyPin(
        release_id="rel_rev", object_id="revenue", version=1,
        release_fingerprint=rev.fingerprint, graph_fingerprint=digest(rev.definition.wire()),
        referenced_nodes=["rel_mid:r", "rel_top:r2"], unit="CNY", achieved_level="L2",
        source_pins={"src1": "p1"}, latest_closed_watermark=wm_rev, parent_total="100",
    )
    dep_cost = MetricDependencyPin(
        release_id="rel_cost", object_id="cost", version=1,
        release_fingerprint=cost.fingerprint, graph_fingerprint=digest(cost.definition.wire()),
        referenced_nodes=["rel_mid:c"], unit="CNY", achieved_level="L2",
        source_pins={"src2": "p2"}, latest_closed_watermark=wm_cost, parent_total="60",
    )
    dep_mid = MetricDependencyPin(
        release_id="rel_mid", object_id="gross_profit", version=1,
        release_fingerprint=mid.fingerprint, graph_fingerprint=digest(mid.definition.wire()),
        referenced_nodes=["rel_top:p"], unit="CNY", achieved_level="L2",
        source_pins={"src1": "p1", "src2": "p2"}, latest_closed_watermark=wm_cost, parent_total="40",
    )
    closure = CommonWatermarkClosure(
        parent_release_id="rel_top", parent_fingerprint=top.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_rev, dep_cost, dep_mid],
        common_watermark=wm_cost, minimum_achieved_level="L2",
    )
    valid = CompositeExecutionResultV3(
        dag=dag,
        parent_result=_mk_res(top, "2/5", {"src1": "p1", "src2": "p2"}),
        child_results={
            "rel_rev": _mk_res(rev, "100", {"src1": "p1"}, operands={"m1": "100"}, wm=wm_rev),
            "rel_cost": _mk_res(cost, "60", {"src2": "p2"}, operands={"m1": "60"}, wm=wm_cost),
            "rel_mid": _mk_res(mid, "40", {"src1": "p1", "src2": "p2"}),
        },
        watermark_closure=closure,
        reused_child_aliases={"rel_top:r2": "rel_rev"},
    )
    assert valid.reused_child_aliases == {"rel_top:r2": "rel_rev"}

    # Intermediate 100 - 60 = 999 copied by root MUST fail closed!
    bad_dep_mid = dep_mid.model_copy(update={"parent_total": "999"})
    bad_closure = closure.model_copy(update={"dependencies": [dep_rev, dep_cost, bad_dep_mid]})
    with pytest.raises(ValidationError, match="精确公式重算结果不一致"):
        CompositeExecutionResultV3(
            dag=dag,
            parent_result=_mk_res(top, "999/100", {"src1": "p1", "src2": "p2"}),
            child_results={
                "rel_rev": _mk_res(rev, "100", {"src1": "p1"}, operands={"m1": "100"}, wm=wm_rev),
                "rel_cost": _mk_res(cost, "60", {"src2": "p2"}, operands={"m1": "60"}, wm=wm_cost),
                "rel_mid": _mk_res(mid, "999", {"src1": "p1", "src2": "p2"}),
            },
            watermark_closure=bad_closure,
            reused_child_aliases={"rel_top:r2": "rel_rev"},
        )

    # Positive operand of -1 rejected!
    neg_dep_rev = dep_rev.model_copy(update={"parent_total": "-1"})
    neg_dep_mid = dep_mid.model_copy(update={"parent_total": "-61"})
    neg_closure = closure.model_copy(update={"dependencies": [neg_dep_rev, dep_cost, neg_dep_mid]})
    with pytest.raises(ValidationError, match="正值操作数"):
        CompositeExecutionResultV3(
            dag=dag,
            parent_result=_mk_res(top, "61", {"src1": "p1", "src2": "p2"}),
            child_results={
                "rel_rev": _mk_res(rev, "-1", {"src1": "p1"}, operands={"m1": "-1"}, wm=wm_rev),
                "rel_cost": _mk_res(cost, "60", {"src2": "p2"}, operands={"m1": "60"}, wm=wm_cost),
                "rel_mid": _mk_res(mid, "-61", {"src1": "p1", "src2": "p2"}),
            },
            watermark_closure=neg_closure,
            reused_child_aliases={"rel_top:r2": "rel_rev"},
        )

    # Six-hour watermark advance with unchanged child proof_inputs MUST fail closed!
    adv_wm = wm_rev + timedelta(hours=6)
    adv_dep_rev = dep_rev.model_copy(update={"latest_closed_watermark": adv_wm})
    adv_closure = closure.model_copy(update={"dependencies": [adv_dep_rev, dep_cost, dep_mid]})
    with pytest.raises(ValidationError, match="控制证明回执中的闭合水位"):
        CompositeExecutionResultV3(
            dag=dag,
            parent_result=_mk_res(top, "2/5", {"src1": "p1", "src2": "p2"}),
            child_results={
                "rel_rev": _mk_res(rev, "100", {"src1": "p1"}, operands={"m1": "100"}, wm=wm_rev),
                "rel_cost": _mk_res(cost, "60", {"src2": "p2"}, operands={"m1": "60"}, wm=wm_cost),
                "rel_mid": _mk_res(mid, "40", {"src1": "p1", "src2": "p2"}),
            },
            watermark_closure=adv_closure,
            reused_child_aliases={"rel_top:r2": "rel_rev"},
        )

    # Omitting required reused_child_aliases fails closed!
    with pytest.raises(ValidationError, match="reused_child_aliases"):
        CompositeExecutionResultV3(
            dag=dag,
            parent_result=_mk_res(top, "2/5", {"src1": "p1", "src2": "p2"}),
            child_results={
                "rel_rev": _mk_res(rev, "100", {"src1": "p1"}, operands={"m1": "100"}, wm=wm_rev),
                "rel_cost": _mk_res(cost, "60", {"src2": "p2"}, operands={"m1": "60"}, wm=wm_cost),
                "rel_mid": _mk_res(mid, "40", {"src1": "p1", "src2": "p2"}),
            },
            watermark_closure=closure,
            reused_child_aliases={},
        )


def test_planner_counters_and_cell_derived_multidim_search():
    p_cur = Period(start="2026-02-01", end="2026-03-01")
    p_ref = Period(start="2026-01-01", end="2026-02-01")
    goal = AnalysisGoal(goal="locate_drivers", comparing=True, groups=["region"], max_plan_nodes=4, max_query_cost=5)
    step = PlannedMethodStep(
        step_id="s1", method_id="c05_additive", operation="C05", sides=["target", "reference"],
        groups=["region"], estimated_cost=2, required_proofs=["partition_complete"],
    )
    # explored_nodes=0 / explored_cost=0 with a cost-2 step MUST fail!
    with pytest.raises(ValidationError, match="explored_nodes"):
        AnalysisPlanV3(
            plan_id="p" * 32, goal=goal, release_fingerprint="a" * 32,
            actor_domain="dom1", source_pins_digest="b" * 32, period=p_cur, reference_period=p_ref,
            selected_steps=[step], explored_nodes=0, explored_cost=2,
        )
    with pytest.raises(ValidationError, match="explored_cost"):
        AnalysisPlanV3(
            plan_id="p" * 32, goal=goal, release_fingerprint="a" * 32,
            actor_domain="dom1", source_pins_digest="b" * 32, period=p_cur, reference_period=p_ref,
            selected_steps=[step], explored_nodes=1, explored_cost=0,
        )

    # Certified +50 and -50 cells require exact abs_upper_bound=100, typed MultiDimCoverage & exact visited buckets!
    cells = [
        CertifiedJointCell(members=["E", "online"], support=[5, 6], net="50"),
        CertifiedJointCell(members=["E", "store"], support=[4, 5], net="-50"),
    ]
    cand = MultiDimCandidate(
        candidate_id="c" * 32, predicate={"region": "E"}, labels=["华东"],
        cells=[0, 1], support=[9, 11], global_net="0", abs_upper_bound="100",
        cancellation_ratio="1", rank=1, reserved_for_cancellation=True,
    )
    cov = MultiDimCoverage(covered=[0, 1], union="0", uncovered="0", unit="CNY")
    ok = MultiDimSearchResult(
        groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
        candidates=[cand], searched_axes=[["region"], ["channel"], ["region", "channel"]],
        marginal_cancellation_reserved=1, visited=5, unsupported=0, eligible=5,
        complete=True, scope_disclosure="全量已检", coverage=cov,
    )
    assert ok.visited == 5

    # Marginal bound 0 over +50 and -50 cells MUST fail closed!
    bad_cand = cand.model_copy(update={"abs_upper_bound": "0", "cancellation_ratio": "0", "reserved_for_cancellation": False})
    with pytest.raises(ValidationError, match="abs_upper_bound 与联合格绝对贡献之和不一致"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[bad_cand], searched_axes=[["region"]], visited=1, eligible=1,
            complete=True, scope_disclosure="全量已检", coverage=cov,
        )

    # covered=[False, True] rejected by StrictInt!
    with pytest.raises(ValidationError):
        MultiDimCoverage.model_validate({"covered": [False, True], "union": "0", "uncovered": "0"})

    # Three complete axis combinations (5 distinct buckets) with visited=1 MUST fail!
    with pytest.raises(ValidationError, match="桶总数"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[cand], searched_axes=[["region"], ["channel"], ["region", "channel"]],
            marginal_cancellation_reserved=1, visited=1, eligible=1,
            complete=True, scope_disclosure="全量已检", coverage=cov,
        )
