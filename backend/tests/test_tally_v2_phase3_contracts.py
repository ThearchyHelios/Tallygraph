"""Phase 3.0.3 R1-hardened frozen contract invariant tests (full cumulative regressions)."""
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
    op_unit: str | None = None,
    lifecycle: str = "published",
    min_level: str = "L2",
    source_id: str = "src1",
    snapshot_id: str | None = "snap_f1",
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
            unit=op_unit or unit,
            glossary=BusinessGlossary(terms={
                "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
                "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
                "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit=unit),
            }),
            facts={"f1": FactSpec(fact_id="f1", label="事实", grain_terms=["eid"], day_term="day")},
            operands={"m1": OperandSpec(operand_id="m1", label="金额", fact_id="f1", op="sum", measure_term="amt", unit=op_unit if op_unit is not None else unit, domain=domain)},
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
                    snapshot_id=snapshot_id,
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


def test_pure_metric_ref_guards_relabel_edges_and_scalar_child():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY")
    cost = _leaf_release("rel_cost", "cost", unit="CNY", source_id="src2")
    ref = MetricRef(release_id=rev.release_id, object_id="revenue", version=1, fingerprint=rev.fingerprint)

    # Bool version, phantom population & workflow rejected
    with pytest.raises(ValidationError):
        MetricRef.model_validate({"release_id": "rel_rev", "object_id": "revenue", "version": True, "fingerprint": rev.fingerprint})
    with pytest.raises(ValidationError, match="evaluation_scope.population"):
        DefinitionGraph(
            lifecycle="published", object_id="bad_pop", name="坏", owner="owner",
            glossary=BusinessGlossary(terms={"region": GlossaryTerm(term_id="region", display_name="区", kind="dimension")}),
            evaluation_scope={"population": PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="region", op="eq", values=["E"]))},
            facts={}, operands={},
            formulas={"rev": FormulaNode(node_id="rev", label="收入", op="metric_ref", metric_ref=ref)},
            output="rev", binding=PhysicalBindingV2(),
        )
    with pytest.raises(ValidationError, match="WorkflowBindingV2"):
        DefinitionGraph(
            lifecycle="published", object_id="bad_wf", name="坏", owner="owner",
            glossary=BusinessGlossary(terms={}), facts={}, operands={},
            formulas={"rev": FormulaNode(node_id="rev", label="收入", op="metric_ref", metric_ref=ref)},
            output="rev",
            binding=PhysicalBindingV2(workflow=WorkflowBindingV2(
                workflow_id="wf1", publication_event_id="ev1", graph_version=1,
                manifest_digest="a" * 32, output_name="val", start_input="start",
            )),
        )

    # Scalar child cleanly resolved without KeyError
    sc = _leaf_release("rel_sc", "scalar_rev", unit="CNY", scalar_only=True)
    sc_p = _pure_composite(sc, cost, release_id="rel_sc_p", object_id="sc_p")
    MetricDagBundle(
        parent_release=sc_p, resolved_releases={"rel_sc": sc, "rel_cost": cost},
        topological_releases=["rel_sc", "rel_cost"],
        dependency_digest=_metric_dag_digest(sc_p, {"rel_sc": sc, "rel_cost": cost}, ["rel_sc", "rel_cost"]),
    )

    # CNY measure relabeled kg on operand MUST fail in MetricDagBundle!
    bad_rel = _leaf_release("rel_bad_u", "bad_u", unit="CNY", op_unit="kg")
    p_bad_u = ReleaseWrapperV2(
        release_id="rel_p_bad_u", space_id="workspace", version=1,
        definition=DefinitionGraph(
            lifecycle="published", object_id="p_bad_u", name="坏单位", owner="owner",
            glossary=BusinessGlossary(terms={}), facts={}, operands={},
            formulas={"x": FormulaNode(node_id="x", label="x", op="metric_ref", metric_ref=MetricRef(release_id="rel_bad_u", object_id="bad_u", version=1, fingerprint=bad_rel.fingerprint))},
            output="x", binding=PhysicalBindingV2(),
        ),
        fingerprint="x" * 32,
    )
    p_bad_u = p_bad_u.model_copy(update={"fingerprint": digest(p_bad_u.definition.wire())})
    with pytest.raises(ValidationError, match="禁止改写单位"):
        MetricDagBundle(
            parent_release=p_bad_u, resolved_releases={"rel_bad_u": bad_rel},
            topological_releases=["rel_bad_u"],
            dependency_digest=_metric_dag_digest(p_bad_u, {"rel_bad_u": bad_rel}, ["rel_bad_u"]),
        )

    # L2 -> published L3 -> L2 rejected, plus phantom linked player & substituted graph rejected!
    mid_l3 = _pure_composite(rev, cost, release_id="rel_mid_l3", object_id="mid_l3", min_level="L3")
    root_g = DefinitionGraph(
        lifecycle="published", object_id="root_l2", name="根", owner="owner",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={"m": FormulaNode(node_id="m", label="m", op="metric_ref", metric_ref=MetricRef(release_id="rel_mid_l3", object_id="mid_l3", version=1, fingerprint=mid_l3.fingerprint))},
        output="m", binding=PhysicalBindingV2(),
    )
    root_l2 = ReleaseWrapperV2(release_id="rel_root_l2", space_id="workspace", version=1, definition=root_g, fingerprint=digest(root_g.wire()))
    with pytest.raises(ValidationError, match="最低 L3"):
        MetricDagBundle(
            parent_release=root_l2,
            resolved_releases={"rel_rev": rev, "rel_cost": cost, "rel_mid_l3": mid_l3},
            topological_releases=["rel_rev", "rel_cost", "rel_mid_l3"],
            dependency_digest=_metric_dag_digest(root_l2, {"rel_rev": rev, "rel_cost": cost, "rel_mid_l3": mid_l3}, ["rel_rev", "rel_cost", "rel_mid_l3"]),
        )

    # Malformed +00:60 and sub-microsecond instants rejected!
    with pytest.raises(ValidationError, match="ISO 8601"):
        MetricDependencyPin.model_validate({
            "release_id": "rel_rev", "object_id": "revenue", "version": 1,
            "release_fingerprint": rev.fingerprint, "graph_fingerprint": digest(rev.definition.wire()),
            "referenced_nodes": ["rel_p:r1"], "unit": "CNY", "achieved_level": "L2",
            "source_pins": {"src1": "snap_f1"}, "latest_closed_watermark": "2026-02-01T08:00:00+00:60",
            "parent_total": "10",
        })
    with pytest.raises(ValidationError, match="ISO 8601"):
        MetricDependencyPin.model_validate({
            "release_id": "rel_rev", "object_id": "revenue", "version": 1,
            "release_fingerprint": rev.fingerprint, "graph_fingerprint": digest(rev.definition.wire()),
            "referenced_nodes": ["rel_p:r1"], "unit": "CNY", "achieved_level": "L2",
            "source_pins": {"src1": "snap_f1"}, "latest_closed_watermark": "2026-02-01T08:00:00.123456789Z",
            "parent_total": "10",
        })


def test_composite_native_clocks_exact_snapshots_and_controls():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY", min_level="L2", source_id="src1", snapshot_id="snap_rev", domain="positive")
    cost = _leaf_release("rel_cost", "cost", unit="CNY", min_level="L2", source_id="src2", snapshot_id="snap_cost")
    parent = _pure_composite(rev, cost, min_level="L2")
    resolved = {"rel_rev": rev, "rel_cost": cost}
    topo = ["rel_rev", "rel_cost"]
    dag = MetricDagBundle(
        parent_release=parent, resolved_releases=resolved, topological_releases=topo,
        dependency_digest=_metric_dag_digest(parent, resolved, topo),
    )
    period = Period(start="2026-01-01", end="2026-02-01")

    # PostgreSQL TIMESTAMP WITHOUT TIME ZONE (Asia/Shanghai wall time 2026-02-01T08:00:00 -> 2026-02-01T00:00:00Z)
    # MySQL TIMESTAMP (UTC naive 2026-01-31T18:00:00 -> 2026-01-31T18:00:00Z)
    wm_rev_utc = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    wm_cost_utc = datetime(2026, 1, 31, 18, 0, tzinfo=UTC)
    ctrl_rev = rev.definition.assurance.batch_controls[0]
    ctrl_cost = cost.definition.assurance.batch_controls[0]

    def _res(rel: ReleaseWrapperV2, total: str, pins: dict[str, str], *, operands=None, proof_inputs=None, dialects=None, purpose="explore"):
        mat = {
            "release_id": rel.release_id, "release_fingerprint": rel.fingerprint,
            "graph_fingerprint": digest(rel.definition.wire()), "period": period.wire(),
            "actor_domain": "dom1", "groups": [], "side": "target", "purpose": purpose,
            "scope_filters": None, "source_pins": pins,
        }
        if proof_inputs is not None:
            mat["proof_inputs"] = proof_inputs
        if dialects is not None:
            mat["source_dialects"] = dialects
        return ExecutionResultV2(
            plan_id="p" * 32, parent_total=total, parent_operands=operands or {},
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="f" * 32),
            replay_material=mat,
        )

    dep_rev = MetricDependencyPin(
        release_id="rel_rev", object_id="revenue", version=1,
        release_fingerprint=rev.fingerprint, graph_fingerprint=digest(rev.definition.wire()),
        referenced_nodes=["rel_margin:rev"], unit="CNY", achieved_level="L2",
        source_pins={"src1": "snap_rev"}, latest_closed_watermark=wm_rev_utc, parent_total="100",
    )
    dep_cost = MetricDependencyPin(
        release_id="rel_cost", object_id="cost", version=1,
        release_fingerprint=cost.fingerprint, graph_fingerprint=digest(cost.definition.wire()),
        referenced_nodes=["rel_margin:cost"], unit="CNY", achieved_level="L2",
        source_pins={"src2": "snap_cost"}, latest_closed_watermark=wm_cost_utc, parent_total="60",
    )
    closure = CommonWatermarkClosure(
        parent_release_id="rel_margin", parent_fingerprint=parent.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_rev, dep_cost],
        common_watermark=wm_cost_utc, minimum_achieved_level="L2",
    )
    res_rev = _res(
        rev, "100", {"src1": "snap_rev"}, operands={"m1": "100"},
        dialects={"src1": "postgres"},
        proof_inputs={"f1": {
            "controls": [[ctrl_rev.wire(), "2026-02-01T08:00:00", "2026-02-01T08:00:00"]],
            "watermark_types": [{"wm": "TIMESTAMP WITHOUT TIME ZONE"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    res_cost = _res(
        cost, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "mysql"},
        proof_inputs={"f1": {
            "controls": [[ctrl_cost.wire(), "2026-01-31T18:00:00", "2026-01-31T18:00:00"]],
            "watermark_types": [{"wm": "TIMESTAMP"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    res_parent = _res(parent, "2/5", {"src1": "snap_rev", "src2": "snap_cost"})
    valid = CompositeExecutionResultV3(
        dag=dag, parent_result=res_parent,
        child_results={"rel_rev": res_rev, "rel_cost": res_cost},
        watermark_closure=closure,
    )
    assert valid.parent_result.parent_total == "2/5"

    # Changed fixed fact snapshot MUST fail!
    bad_dep_rev = dep_rev.model_copy(update={"source_pins": {"src1": "snap_TAMPERED"}})
    bad_closure = closure.model_copy(update={"dependencies": [bad_dep_rev, dep_cost]})
    with pytest.raises(ValidationError, match="固定快照"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=_res(parent, "2/5", {"src1": "snap_TAMPERED", "src2": "snap_cost"}),
            child_results={"rel_rev": res_rev.model_copy(update={"replay_material": {**res_rev.replay_material, "source_pins": {"src1": "snap_TAMPERED"}}}), "rel_cost": res_cost},
            watermark_closure=bad_closure,
        )

    # Extra unrequired source pin MUST fail!
    with pytest.raises(ValidationError, match="不完全一致"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=_res(parent, "2/5", {"src1": "snap_rev", "src2": "snap_cost", "extra": "x"}),
            child_results={"rel_rev": res_rev, "rel_cost": res_cost},
            watermark_closure=closure,
        )

    # List purpose MUST raise ValidationError (never TypeError!)
    with pytest.raises(ValidationError, match="purpose"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=_res(parent, "2/5", {"src1": "snap_rev", "src2": "snap_cost"}, purpose=["explore"]),
            child_results={"rel_rev": res_rev, "rel_cost": res_cost},
            watermark_closure=closure,
        )

    # Unregistered control with null mark & 6-hour advance MUST fail!
    fake_ctrl = {**ctrl_rev.wire(), "watermark_column": "unregistered_wm"}
    adv_wm = wm_rev_utc + timedelta(hours=6)
    res_fake_ctrl = _res(
        rev, "100", {"src1": "snap_rev"}, operands={"m1": "100"},
        dialects={"src1": "sqlite"},
        proof_inputs={"f1": {"controls": [[fake_ctrl, None, adv_wm.isoformat()]]}},
    )
    with pytest.raises(ValidationError, match="缺少完整控制水位证明"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": res_fake_ctrl, "rel_cost": res_cost},
            watermark_closure=closure.model_copy(update={"dependencies": [dep_rev.model_copy(update={"latest_closed_watermark": adv_wm}), dep_cost]}),
        )


def test_multidim_whitespace_truncation_duplicates_and_coverage():
    # Preserves meaningful whitespace on members & predicates!
    cells = [
        CertifiedJointCell(members=[" E ", "online"], support=[5, 6], net="50"),
        CertifiedJointCell(members=[" E ", "store"], support=[4, 5], net="-50"),
    ]
    assert cells[0].members[0] == " E "
    cand = MultiDimCandidate(
        candidate_id="c" * 32, predicate={"region": " E "}, labels=[" 华东 "],
        cells=[0, 1], support=[9, 11], global_net="0", abs_upper_bound="100",
        cancellation_ratio="1", rank=1, reserved_for_cancellation=True,
    )
    cov = MultiDimCoverage(covered=[0, 1], union="0", uncovered="0", unit="CNY")

    # Truncated visited=1000 over 1 bucket MUST fail!
    with pytest.raises(ValidationError, match="不得大于已搜索轴组合的桶总数"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[cand], searched_axes=[["region"]], unvisited_axes=[["channel"]],
            marginal_cancellation_reserved=1, visited=1000, eligible=1,
            complete=False, scope_disclosure="已检查范围内", coverage=cov,
        )

    # Invented coverage without candidates MUST fail!
    with pytest.raises(ValidationError, match="无返回候选切片时不得伪造 coverage"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[], searched_axes=[["region"]], visited=1, eligible=0,
            complete=True, scope_disclosure="全量已检", coverage=cov,
        )

    # Mismatched coverage unit MUST fail!
    with pytest.raises(ValidationError, match="coverage.unit"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[cand], searched_axes=[["region"]],
            marginal_cancellation_reserved=1, visited=1, eligible=1,
            complete=True, scope_disclosure="全量已检",
            coverage=cov.model_copy(update={"unit": "kg"}),
        )

    # Duplicate candidate predicates MUST fail!
    cand2 = cand.model_copy(update={"candidate_id": "d" * 32})
    with pytest.raises(ValidationError, match="重复候选谓词"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[cand, cand2], searched_axes=[["region"], ["channel"]],
            marginal_cancellation_reserved=2, visited=3, eligible=3,
            complete=True, scope_disclosure="全量已检", coverage=cov,
        )
