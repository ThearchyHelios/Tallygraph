"""Phase 3.0.4 R1-hardened frozen contract tests (including real SQLite TSE TG_CLOSURE output)."""
from __future__ import annotations

import sqlite3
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
    ExecutionRequestV2,
    ExecutionResultV2,
    FactAssuranceProof,
    FactBindingV2,
    FactSpec,
    FormulaNode,
    GlossaryTerm,
    MetricDagBundle,
    MetricDependencyPin,
    MetricRef,
    MultiDimCandidate,
    MultiDimCoverage,
    MultiDimSearchResult,
    OperandSpec,
    PhysicalBindingV2,
    PlannedMethodStep,
    PredicateExpr,
    PredicateLeaf,
    ReleaseWrapperV2,
    WorkflowBindingV2,
    local_fact_subgraph,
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
            lifecycle=lifecycle, object_id=object_id, name=object_id, owner="owner",
            unit=unit, scalar_only=True, glossary=BusinessGlossary(terms={}),
            facts={}, operands={}, formulas={}, output="val",
            assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level=min_level),
            binding=PhysicalBindingV2(workflow=WorkflowBindingV2(
                workflow_id="wf1", publication_event_id="ev1", graph_version=1,
                manifest_digest="a" * 32, output_name="val", start_input="start",
            )),
        )
    else:
        graph = DefinitionGraph(
            lifecycle=lifecycle, object_id=object_id, name=object_id, owner="owner",
            unit=op_unit or unit,
            glossary=BusinessGlossary(terms={
                "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
                "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
                "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit=unit),
            }),
            facts={"f1": FactSpec(fact_id="f1", label="事实", grain_terms=["eid"], day_term="day")},
            operands={"m1": OperandSpec(operand_id="m1", label="金额", fact_id="f1", op="sum", measure_term="amt", unit=op_unit if op_unit is not None else unit, domain=domain)},
            formulas={}, output="m1",
            assurance=AssurancePolicy(
                enterprise_floor="L2",
                minimum_publish_level=min_level,
                batch_controls=[BatchControlRef(source_id=source_id, fact_id="f1", watermark_column="wm")]
                if min_level == "L2" else [],
                rosters=[] if min_level == "L2" else [{
                    "fact_id": "f1", "source_id": f"{source_id}_roster", "table": "roster_tbl",
                    "snapshot_id": "snap_r1", "day_column": "d", "key_columns": ["eid"],
                    "content_digest": "a" * 32, "independent_attested": True,
                }],
            ),
            binding=PhysicalBindingV2(facts={"f1": FactBindingV2(
                fact_id="f1", source_id=source_id, table="tbl1", snapshot_id=snapshot_id,
                day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"},
            )}),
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
        lifecycle="published", object_id=object_id, name="毛利率", owner="owner", unit=unit,
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={
            "rev": FormulaNode(node_id="rev", label="收入", op="metric_ref", metric_ref=MetricRef(release_id=rev.release_id, object_id=rev.definition.object_id, version=rev.version, fingerprint=rev.fingerprint)),
            "cost": FormulaNode(node_id="cost", label="成本", op="metric_ref", metric_ref=MetricRef(release_id=cost.release_id, object_id=cost.definition.object_id, version=cost.version, fingerprint=cost.fingerprint)),
            "profit": FormulaNode(node_id="profit", label="毛利", op="subtract", inputs=["rev", "cost"]),
            "rate": FormulaNode(node_id="rate", label="毛利率", op="divide", inputs=["profit", "rev"], unit=unit),
        },
        output="rate",
        assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level=min_level),
        binding=PhysicalBindingV2(),
    )
    return ReleaseWrapperV2(release_id=release_id, space_id="workspace", version=1, definition=graph, fingerprint=digest(graph.wire()))


def _sealed_result(
    rel: ReleaseWrapperV2,
    period: Period,
    total: str,
    pins: dict[str, str],
    *,
    operands=None,
    proof_inputs=None,
    dialects=None,
    level="L2",
    requested=None,
    purpose="explore",
) -> ExecutionResultV2:
    from app.tally.tsm.identity import execution_coordinates
    from app.tally.tse import assurance as tse_assurance
    from app.tally.tse.planner_v2 import branches, lower_dispatch
    from app.tally.tse.pushdown import FactSQL, lower_verified_plan

    g = rel.definition
    req_level = requested or level
    daily_full = {(period.start + timedelta(days=i)).isoformat(): 1 for i in range(period.days)}
    if not g.facts:
        receipt = AssuranceReceipt(
            requested_level=req_level, achieved_level=level,
            trust_label=tse_assurance.trust_label(level),
            control_digest=("f" * 32 if level != "L1" else None),
        )
        mat = {
            "release_id": rel.release_id, "release_fingerprint": rel.fingerprint,
            "graph_fingerprint": digest(g.wire()), "period": period.wire(),
            "actor_domain": "dom1", "groups": [], "side": "target", "purpose": purpose,
            "scope_filters": None, "as_of": None, "source_pins": pins,
        }
        return ExecutionResultV2(
            plan_id="p" * 32, parent_total=total, parent_operands=operands or {},
            assurance=receipt, replay_material=mat,
        )

    src_dialects = dialects or {sid: "sqlite" for sid in pins}
    first_dialect = src_dialects[g.binding.facts[sorted(g.facts)[0]].source_id]
    req = ExecutionRequestV2(release_id=rel.release_id, purpose=purpose, period=period, requested_assurance=req_level)
    logical, schedules = lower_dispatch(g, req, rel.fingerprint, "target", None)
    builders = [FactSQL(g, b, first_dialect) for b in branches(logical)]
    default_col_types = {"d": "DATE", "eid": "TEXT", "amt": "INTEGER"}
    for b in builders:
        b.control_types = {col: default_col_types.get(col, "TEXT") for col in sorted(set(b.binding.term_columns.values()))}
    plan = lower_verified_plan(g, logical, builders, pins, "dom1", True, source_dialects=src_dialects)
    stmts_by_node = {nid: stmt for stmt in plan.statements for nid in stmt.node_ids}

    fact_proofs = {}
    p_inputs = {}
    assurance_qs_all: list[dict] = []
    data_qs_all: list[dict] = []
    for b in builders:
        fid = b.fact.fact_id
        fb = b.binding
        raw_fin = (proof_inputs or {}).get(fid, {})
        f_in = {
            "daily_counts": raw_fin.get("daily_counts", daily_full),
            "controls": raw_fin.get("controls", []),
            "fact_types": raw_fin.get("fact_types", b.control_types),
            "lookup_types": raw_fin.get("lookup_types", {}),
            "watermark_types": raw_fin.get("watermark_types", []),
            "knowledge_cutoff": raw_fin.get("knowledge_cutoff"),
        }
        p_inputs[fid] = f_in
        raw_rows = sum(f_in["daily_counts"].values())
        checks: list[tuple[Any, int]] = [(s, 1) for _, s in tse_assurance._revision_statements(b)]
        checks.append((tse_assurance._daily_statement(b), sum(1 for v in f_in["daily_counts"].values() if v > 0)))
        roster, f_ctrls = tse_assurance._obligations(g.assurance, req_level, fid)
        wt_iter = iter(f_in["watermark_types"])
        for ctrl in f_ctrls:
            c_dial = src_dialects[ctrl.source_id]
            if ctrl.control_table:
                checks.append((tse_assurance._control_statement(b, ctrl, c_dial), period.days))
            if ctrl.watermark_column:
                wt = next(wt_iter, {})
                try:
                    kc = datetime.fromisoformat(str(f_in["knowledge_cutoff"]).replace("Z", "+00:00"))
                    wm_stmt = tse_assurance._watermark_statement(b, ctrl, c_dial, wt, kc)
                    checks.append((wm_stmt, 1))
                except Exception:
                    # Intentional malformed negative fixture (e.g. empty/garbage watermark_types)
                    checks.append((None, 1))
        stmt_digests = []
        f_sources = []
        for s_idx, (stmt, r_cnt) in enumerate(checks):
            if stmt is not None:
                sd, sid, nodes = stmt.statement_digest, stmt.source_id, stmt.node_ids
            else:
                sd, sid, nodes = digest([rel.release_id, fid, "bad_wm", s_idx]), fb.source_id, ["assurance"]
            stmt_digests.append(sd)
            f_sources.append(sid)
            assurance_qs_all.append({"fact_id": fid, "statement_digest": sd, "source_id": sid, "nodes": nodes, "rows": r_cnt})
        scan_stmt = stmts_by_node[b.branch.scan.node_id]
        data_qs_all.append({
            "fact_id": fid, "statement_digest": scan_stmt.statement_digest,
            "source_id": scan_stmt.source_id, "nodes": scan_stmt.node_ids, "rows": raw_rows,
        })
        c_digest = tse_assurance._control_digest(fid, pins, f_sources, f_in) if level != "L1" else None
        fact_proofs[fid] = FactAssuranceProof(
            fact_id=fid, achieved_level=level, raw_row_count=raw_rows,
            control_digest=c_digest, source_pin=pins[fb.source_id], statement_digests=stmt_digests,
        )
    queries = [*assurance_qs_all, *data_qs_all]
    outer_digest = digest({fid: p.control_digest for fid, p in fact_proofs.items()}) if level != "L1" else None
    receipt = AssuranceReceipt(
        requested_level=req_level, achieved_level=level,
        trust_label=tse_assurance.trust_label(level),
        allow_empty_days=g.assurance.allow_empty_days,
        numeric_mode=g.numeric.mode,
        control_digest=outer_digest, fact_proofs=fact_proofs,
    )
    coords = execution_coordinates(g, req, "target")
    mat = {
        **coords,
        "source_pins": pins,
        "actor_domain": "dom1",
        "decision": plan.decision.wire(),
        "release_fingerprint": rel.fingerprint,
        "parent_support": {fid: fp.raw_row_count for fid, fp in fact_proofs.items()},
        "raw_counts": {fid: fp.raw_row_count for fid, fp in fact_proofs.items()},
        "proof_inputs": p_inputs,
        "source_dialects": src_dialects,
        "queries": queries,
        "partition_digest": digest([]),
        **tse_assurance.proof_material(receipt, schedules, queries),
        "aggregate_rows": len(builders),
    }
    mat["proof_digest"] = digest([plan.plan_id, mat, receipt.wire()])
    return ExecutionResultV2(
        plan_id=plan.plan_id, parent_total=total, parent_operands=operands or {},
        assurance=receipt, replay_material=mat,
    )


def test_pure_metric_ref_guards_relabel_edges_and_scalar_child():
    rev = _leaf_release("rel_rev", "revenue", unit="CNY")
    cost = _leaf_release("rel_cost", "cost", unit="CNY", source_id="src2")
    ref = MetricRef(release_id=rev.release_id, object_id="revenue", version=1, fingerprint=rev.fingerprint)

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

    sc = _leaf_release("rel_sc", "scalar_rev", unit="CNY", scalar_only=True)
    sc_p = _pure_composite(sc, cost, release_id="rel_sc_p", object_id="sc_p")
    MetricDagBundle(
        parent_release=sc_p, resolved_releases={"rel_sc": sc, "rel_cost": cost},
        topological_releases=["rel_sc", "rel_cost"],
        dependency_digest=_metric_dag_digest(sc_p, {"rel_sc": sc, "rel_cost": cost}, ["rel_sc", "rel_cost"]),
    )

    bad_rel = _leaf_release("rel_bad_u", "bad_u", unit="CNY", op_unit="kg")
    p_bad_g = DefinitionGraph(
        lifecycle="published", object_id="p_bad_u", name="坏单位", owner="owner",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={"x": FormulaNode(node_id="x", label="x", op="metric_ref", metric_ref=MetricRef(release_id="rel_bad_u", object_id="bad_u", version=1, fingerprint=bad_rel.fingerprint))},
        output="x", binding=PhysicalBindingV2(),
    )
    p_bad_u = ReleaseWrapperV2(release_id="rel_p_bad_u", space_id="workspace", version=1, definition=p_bad_g, fingerprint=digest(p_bad_g.wire()))
    with pytest.raises(ValidationError, match="禁止改写单位"):
        MetricDagBundle(
            parent_release=p_bad_u, resolved_releases={"rel_bad_u": bad_rel},
            topological_releases=["rel_bad_u"],
            dependency_digest=_metric_dag_digest(p_bad_u, {"rel_bad_u": bad_rel}, ["rel_bad_u"]),
        )


def test_composite_proof_validation_sqlite_9digit_pg_timestamptz_seals_and_floor():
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
    wm_rev_utc = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    wm_cost_utc = datetime(2026, 1, 31, 18, 0, tzinfo=UTC)
    ctrl_rev = rev.definition.assurance.batch_controls[0]
    ctrl_cost = cost.definition.assurance.batch_controls[0]

    # SQLite 9-fractional-digit TG_CLOSURE receipt key MUST pass!
    res_rev = _sealed_result(
        rev, period, "100", {"src1": "snap_rev"}, operands={"m1": "100"},
        dialects={"src1": "sqlite"},
        proof_inputs={"f1": {
            "controls": [[ctrl_rev.wire(), "2026-02-01T00:00:00.000000000Z", "2026-02-01T00:00:00.000000000Z"]],
            "watermark_types": [{"wm": "TEXT"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    # PostgreSQL TIMESTAMPTZ with offset passes; naive TIMESTAMPTZ MUST fail!
    res_cost = _sealed_result(
        cost, period, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "postgres"},
        proof_inputs={"f1": {
            "controls": [[ctrl_cost.wire(), "2026-02-01T02:00:00+08:00", "2026-02-01T02:00:00+08:00"]],
            "watermark_types": [{"wm": "TIMESTAMP WITH TIME ZONE"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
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
    res_parent = _sealed_result(parent, period, "2/5", {"src1": "snap_rev", "src2": "snap_cost"})
    valid = CompositeExecutionResultV3(
        dag=dag, parent_result=res_parent,
        child_results={"rel_rev": res_rev, "rel_cost": res_cost},
        watermark_closure=closure,
    )
    assert valid.parent_result.parent_total == "2/5"

    # Naive PostgreSQL TIMESTAMPTZ MUST fail!
    naive_pg = _sealed_result(
        cost, period, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "postgres"},
        proof_inputs={"f1": {
            "controls": [[ctrl_cost.wire(), "2026-01-31T18:00:00", "2026-01-31T18:00:00"]],
            "watermark_types": [{"wm": "TIMESTAMPTZ"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": res_rev, "rel_cost": naive_pg},
            watermark_closure=closure,
        )

    # Appending duplicate control entry to move watermark MUST fail!
    dup_ctrl_cost = _sealed_result(
        cost, period, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "sqlite"},
        proof_inputs={"f1": {
            "controls": [
                [ctrl_cost.wire(), "2026-01-31T18:00:00.000000000Z", "2026-01-31T18:00:00.000000000Z"],
                [ctrl_cost.wire(), "2026-02-01T00:00:00.000000000Z", "2026-02-01T00:00:00.000000000Z"],
            ],
            "watermark_types": [{"wm": "TEXT"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": res_rev, "rel_cost": dup_ctrl_cost},
            watermark_closure=closure,
        )

    # Deleting daily_counts & advancing watermark with stale proof_digest MUST fail!
    tampered_mat = {
        **res_rev.replay_material,
        "proof_inputs": {
            "f1": {
                "controls": [[ctrl_rev.wire(), "2026-02-01T06:00:00.000000000Z", "2026-02-01T06:00:00.000000000Z"]],
                "watermark_types": [{"wm": "TEXT"}],
                "knowledge_cutoff": "2026-02-02T00:00:00Z",
            }
        },
    }
    tampered_rev = res_rev.model_copy(update={"replay_material": tampered_mat})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": tampered_rev, "rel_cost": res_cost},
            watermark_closure=closure.model_copy(update={"dependencies": [dep_rev.model_copy(update={"latest_closed_watermark": wm_rev_utc + timedelta(hours=6)}), dep_cost]}),
        )

    # Empty watermark_types map MUST fail!
    empty_wt = _sealed_result(
        cost, period, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "mysql"},
        proof_inputs={"f1": {
            "controls": [[ctrl_cost.wire(), "2026-01-31T18:00:00", "2026-01-31T18:00:00"]],
            "watermark_types": [{}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": res_rev, "rel_cost": empty_wt},
            watermark_closure=closure,
        )

    # TIMESTAMP_GARBAGE rejected by authoritative TSE replay!
    garbage_wt = _sealed_result(
        cost, period, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "postgres"},
        proof_inputs={"f1": {
            "controls": [[ctrl_cost.wire(), "2026-01-31T18:00:00Z", "2026-01-31T18:00:00Z"]],
            "watermark_types": [{"wm": "TIMESTAMP_GARBAGE"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": res_rev, "rel_cost": garbage_wt},
            watermark_closure=closure,
        )

    # Deleted fact_proofs on L2/L3 child MUST fail!
    stripped_rev = res_rev.model_copy(update={"assurance": res_rev.assurance.model_copy(update={"fact_proofs": {}})})
    with pytest.raises(ValidationError, match="逐事实 fact_proofs"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": stripped_rev, "rel_cost": res_cost},
            watermark_closure=closure,
        )

    # Published release reported at L1 MUST fail!
    l1_parent = _sealed_result(parent, period, "2/5", {"src1": "snap_rev", "src2": "snap_cost"}, level="L1", requested="L1")
    with pytest.raises(ValidationError, match="最低 L2"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=l1_parent,
            child_results={"rel_rev": res_rev, "rel_cost": res_cost},
            watermark_closure=closure,
        )


async def test_real_tse_sqlite_tg_closure_result_accepted_by_composite_contract(tmp_path):
    """Execute a genuine TSE SQLite watermark query and validate its sealed receipt in CompositeExecutionResultV3."""
    from types import SimpleNamespace
    from app.tally.tse import assurance as tse_assurance
    from app.tally.tse.executor_v2 import PlanExecutor

    db_path = tmp_path / "wm_real.sqlite"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE rev_tbl (d DATE, eid TEXT, amt INTEGER, wm TEXT)")
    con.execute("INSERT INTO rev_tbl VALUES ('2026-01-01', 'e1', 100, '2026-02-01T00:00:00Z')")
    con.commit()
    con.close()

    rev = _leaf_release("rel_rev_live", "rev_live", unit="CNY", min_level="L2", source_id="src_live", snapshot_id=None)
    rev_g = rev.definition.model_copy(update={
        "binding": rev.definition.binding.model_copy(update={
            "facts": {"f1": rev.definition.binding.facts["f1"].model_copy(update={"table": "rev_tbl"})}
        })
    })
    rev = ReleaseWrapperV2(release_id="rel_rev_live", space_id="workspace", version=1, definition=rev_g, fingerprint=digest(rev_g.wire()))
    p_g = DefinitionGraph(
        lifecycle="published", object_id="rev_x2", name="双倍收入", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={
            "r": FormulaNode(node_id="r", label="r", op="metric_ref", metric_ref=MetricRef(release_id=rev.release_id, object_id="rev_live", version=1, fingerprint=rev.fingerprint)),
            "two": FormulaNode(node_id="two", label="2", op="constant", constant_value="2"),
            "out": FormulaNode(node_id="out", label="out", op="multiply", inputs=["r", "two"]),
        },
        output="out", assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level="L2"), binding=PhysicalBindingV2(),
    )
    parent = ReleaseWrapperV2(release_id="rel_p_live", space_id="workspace", version=1, definition=p_g, fingerprint=digest(p_g.wire()))
    dag = MetricDagBundle(
        parent_release=parent, resolved_releases={rev.release_id: rev},
        topological_releases=[rev.release_id],
        dependency_digest=_metric_dag_digest(parent, {rev.release_id: rev}, [rev.release_id]),
    )
    period = Period(start="2026-01-01", end="2026-01-02")
    req = ExecutionRequestV2(release_id=rev.release_id, purpose="explore", period=period, requested_assurance="L2")
    src = SimpleNamespace(
        id="src_live", name="live", kind="sqlite", enabled=True, readonly=True,
        origin="manual", options={}, host=None, port=None, username=None, password=None,
        database=str(db_path), schema_cache=None,
    )
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    exe = PlanExecutor({"src_live": src}, principal=principal)
    logical = exe.build_logical_plan(rev.definition, req, release_fingerprint=rev.fingerprint)
    physical = exe.compile_physical_plan(
        rev.definition, logical, dialect="sqlite", source_pins=exe.source_pins, actor_domain=exe.actor_domain,
    )
    real_child = await exe.execute(rev.definition, physical)
    tse_assurance.verify_replay_proofs(rev.definition, req, real_child, side="target", release_fingerprint=rev.fingerprint)
    # Confirm SQLite TG_CLOSURE really emitted 9 fractional digits!
    emitted_wm = real_child.replay_material["proof_inputs"]["f1"]["controls"][0][2]
    assert emitted_wm.endswith(".000000000Z")

    wm_utc = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    live_pin = real_child.replay_material["source_pins"]["src_live"]
    dep = MetricDependencyPin(
        release_id=rev.release_id, object_id="rev_live", version=1,
        release_fingerprint=rev.fingerprint, graph_fingerprint=digest(rev.definition.wire()),
        referenced_nodes=[f"{parent.release_id}:r"], unit="CNY", achieved_level="L2",
        source_pins={"src_live": live_pin}, latest_closed_watermark=wm_utc, parent_total=real_child.parent_total,
    )
    closure = CommonWatermarkClosure(
        parent_release_id=parent.release_id, parent_fingerprint=parent.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep],
        common_watermark=wm_utc, minimum_achieved_level="L2",
    )
    parent_res = ExecutionResultV2(
        plan_id="p" * 32, parent_total="200",
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": parent.release_id, "release_fingerprint": parent.fingerprint,
            "graph_fingerprint": digest(parent.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": {"src_live": live_pin},
        },
    )
    comp = CompositeExecutionResultV3(
        dag=dag, parent_result=parent_res, child_results={rev.release_id: real_child}, watermark_closure=closure,
    )
    assert comp.parent_result.parent_total == "200"


async def test_real_tse_sqlite_cross_source_scd2_lookup_accepted_by_composite_contract(tmp_path):
    """Genuine cross-source SCD-2 lookup appends scan+lookup digests after assurance and MUST pass."""
    from types import SimpleNamespace
    from app.tally.tse import assurance as tse_assurance
    from app.tally.tse.executor_v2 import PlanExecutor
    from app.tally.v2_contracts import EntityRelation

    fact_db = tmp_path / "fact.sqlite"
    con = sqlite3.connect(fact_db)
    con.execute("CREATE TABLE orders (d DATE, eid TEXT, staff TEXT, amt INTEGER, wm TEXT)")
    con.execute("INSERT INTO orders VALUES ('2026-01-01', 'e1', 'u1', 100, '2026-02-01T00:00:00Z')")
    con.commit()
    con.close()

    dim_db = tmp_path / "dim.sqlite"
    con2 = sqlite3.connect(dim_db)
    con2.execute("CREATE TABLE staff_dim (staff TEXT, dept TEXT, vf DATE, vt DATE)")
    con2.execute("INSERT INTO staff_dim VALUES ('u1', 'D1', '2025-01-01', '2027-01-01')")
    con2.commit()
    con2.close()

    rev_g = DefinitionGraph(
        lifecycle="published", object_id="rev_xsrc", name="跨源收入", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
            "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
            "dept": GlossaryTerm(term_id="dept", display_name="部门", kind="dimension", value_kind="code"),
        }),
        facts={"f1": FactSpec(fact_id="f1", label="订单", grain_terms=["eid"], day_term="day")},
        operands={"m1": OperandSpec(operand_id="m1", label="金额", fact_id="f1", op="sum", measure_term="amt", unit="CNY")},
        formulas={}, output="m1",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src_f", fact_id="f1", watermark_column="wm")]),
        binding=PhysicalBindingV2(
            facts={"f1": FactBindingV2(fact_id="f1", source_id="src_f", table="orders", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"})},
            relations={"e_dept": EntityRelation(
                edge_id="e_dept", from_fact="f1", to_table="staff_dim", to_source_id="src_d",
                role="dept_role", join_keys=[("staff", "staff")], cardinality="N:1",
                temporal_mode="scd2_interval", valid_from_col="vf", valid_to_col="vt",
                exposed_terms={"dept": "dept"},
            )},
        ),
    )
    rev = ReleaseWrapperV2(release_id="rel_xsrc", space_id="workspace", version=1, definition=rev_g, fingerprint=digest(rev_g.wire()))
    p_g = DefinitionGraph(
        lifecycle="published", object_id="rev_xsrc_p", name="跨源组合", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={"dept": GlossaryTerm(term_id="dept", display_name="部门", kind="dimension", value_kind="code")}),
        facts={}, operands={},
        formulas={"r": FormulaNode(node_id="r", label="r", op="metric_ref", metric_ref=MetricRef(release_id=rev.release_id, object_id="rev_xsrc", version=1, fingerprint=rev.fingerprint))},
        output="r", binding=PhysicalBindingV2(),
    )
    parent = ReleaseWrapperV2(release_id="rel_xsrc_p", space_id="workspace", version=1, definition=p_g, fingerprint=digest(p_g.wire()))
    dag = MetricDagBundle(
        parent_release=parent, resolved_releases={rev.release_id: rev}, topological_releases=[rev.release_id],
        dependency_digest=_metric_dag_digest(parent, {rev.release_id: rev}, [rev.release_id]),
    )
    period = Period(start="2026-01-01", end="2026-01-02")
    req = ExecutionRequestV2(release_id=rev.release_id, purpose="explore", period=period, groups=["dept"], requested_assurance="L2")
    srcs = {
        "src_f": SimpleNamespace(id="src_f", name="f", kind="sqlite", enabled=True, readonly=True, origin="manual", options={}, host=None, port=None, username=None, password=None, database=str(fact_db), schema_cache=None),
        "src_d": SimpleNamespace(id="src_d", name="d", kind="sqlite", enabled=True, readonly=True, origin="manual", options={}, host=None, port=None, username=None, password=None, database=str(dim_db), schema_cache=None),
    }
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    exe = PlanExecutor(srcs, principal=principal)
    logical = exe.build_logical_plan(rev.definition, req, release_fingerprint=rev.fingerprint)
    physical = exe.compile_physical_plan(rev.definition, logical, dialect="sqlite", source_pins=exe.source_pins, actor_domain=exe.actor_domain)
    real_child = await exe.execute(rev.definition, physical)
    tse_assurance.verify_replay_proofs(rev.definition, req, real_child, side="target", release_fingerprint=rev.fingerprint)

    wm_utc = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    live_pins = real_child.replay_material["source_pins"]
    dep = MetricDependencyPin(
        release_id=rev.release_id, object_id="rev_xsrc", version=1,
        release_fingerprint=rev.fingerprint, graph_fingerprint=digest(rev.definition.wire()),
        referenced_nodes=[f"{parent.release_id}:r"], unit="CNY", achieved_level="L2",
        source_pins=live_pins, latest_closed_watermark=wm_utc, parent_total=real_child.parent_total,
    )
    closure = CommonWatermarkClosure(
        parent_release_id=parent.release_id, parent_fingerprint=parent.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep],
        common_watermark=wm_utc, minimum_achieved_level="L2",
    )
    parent_res = ExecutionResultV2(
        plan_id="p" * 32, parent_total="100",
        full_partitions=[{"dept": "D1", "groups": {"dept": "D1"}, "members": ["D1"], "value": "100"}],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": parent.release_id, "release_fingerprint": parent.fingerprint,
            "graph_fingerprint": digest(parent.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": ["dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": live_pins,
            "metric_ref_values": {"r": "100"},
        },
    )
    comp = CompositeExecutionResultV3(
        dag=dag, parent_result=parent_res, child_results={rev.release_id: real_child}, watermark_closure=closure,
    )
    assert comp.parent_result.parent_total == "100"


async def test_real_tse_sqlite_l3_two_row_roster_and_l1_draft_accepted(tmp_path):
    """Genuine L3 2-row roster covering 1 in-period fact AND L1 draft with unused controls MUST pass."""
    from types import SimpleNamespace
    from app.tally.tse import assurance as tse_assurance
    from app.tally.tse.executor_v2 import PlanExecutor
    from app.tally.v2_contracts import RosterSourceRef

    fact_db = tmp_path / "fact_l3.sqlite"
    con = sqlite3.connect(fact_db)
    con.execute("CREATE TABLE rev_l3 (d DATE, eid TEXT, amt INTEGER)")
    con.execute("INSERT INTO rev_l3 VALUES ('2026-01-01', 'e1', 100)")
    con.commit()
    con.close()

    ros_db = tmp_path / "roster_l3.sqlite"
    con2 = sqlite3.connect(ros_db)
    con2.execute("CREATE TABLE ros_tbl (d DATE, eid TEXT)")
    # Two rows in roster: one in-period ('2026-01-01'), one out-of-period ('2026-01-05') -> roster_rows=2 > raw_row_count=1!
    con2.execute("INSERT INTO ros_tbl VALUES ('2026-01-01', 'e1'), ('2026-01-05', 'e2')")
    con2.commit()
    con2.close()

    import hashlib
    ros_sha = hashlib.sha256(ros_db.read_bytes()).hexdigest()
    ros_pin = "snap_ros_l3"
    srcs = {
        "src_f": SimpleNamespace(id="src_f", name="f", kind="sqlite", enabled=True, readonly=True, origin="manual", options={}, host=None, port=None, username=None, password=None, database=str(fact_db), schema_cache=None),
        "src_r": SimpleNamespace(id="src_r", name="r", kind="sqlite", enabled=True, readonly=True, origin="upload", immutable=True, snapshot_id=ros_pin, expected_sha256=ros_sha, options={}, host=None, port=None, username=None, password=None, database=str(ros_db), schema_cache=None),
    }
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    probe_exe = PlanExecutor(srcs, principal=principal)
    ros_digest = ros_sha

    rev_g = DefinitionGraph(
        lifecycle="published", object_id="rev_l3", name="L3收入", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
            "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
        }),
        facts={"f1": FactSpec(fact_id="f1", label="事实", grain_terms=["eid"], day_term="day")},
        operands={"m1": OperandSpec(operand_id="m1", label="金额", fact_id="f1", op="sum", measure_term="amt", unit="CNY")},
        formulas={}, output="m1",
        assurance=AssurancePolicy(
            enterprise_floor="L2", minimum_publish_level="L3",
            rosters=[RosterSourceRef(
                fact_id="f1", source_id="src_r", table="ros_tbl", snapshot_id=ros_pin,
                day_column="d", key_columns=["eid"], content_digest=ros_digest, independent_attested=True,
            )],
        ),
        binding=PhysicalBindingV2(facts={"f1": FactBindingV2(fact_id="f1", source_id="src_f", table="rev_l3", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"})}),
    )
    rev = ReleaseWrapperV2(release_id="rel_l3", space_id="workspace", version=1, definition=rev_g, fingerprint=digest(rev_g.wire()))
    p_g = DefinitionGraph(
        lifecycle="published", object_id="rev_l3_p", name="L3组合", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={"r": FormulaNode(node_id="r", label="r", op="metric_ref", metric_ref=MetricRef(release_id=rev.release_id, object_id="rev_l3", version=1, fingerprint=rev.fingerprint))},
        output="r", assurance=AssurancePolicy(enterprise_floor="L2", minimum_publish_level="L3"), binding=PhysicalBindingV2(),
    )
    parent = ReleaseWrapperV2(release_id="rel_l3_p", space_id="workspace", version=1, definition=p_g, fingerprint=digest(p_g.wire()))
    dag = MetricDagBundle(
        parent_release=parent, resolved_releases={rev.release_id: rev}, topological_releases=[rev.release_id],
        dependency_digest=_metric_dag_digest(parent, {rev.release_id: rev}, [rev.release_id]),
    )
    period = Period(start="2026-01-01", end="2026-01-02")
    req = ExecutionRequestV2(release_id=rev.release_id, purpose="explore", period=period, requested_assurance="L3")
    logical = probe_exe.build_logical_plan(rev.definition, req, release_fingerprint=rev.fingerprint)
    physical = probe_exe.compile_physical_plan(rev.definition, logical, dialect="sqlite", source_pins=probe_exe.source_pins, actor_domain=probe_exe.actor_domain)
    real_child = await probe_exe.execute(rev.definition, physical)
    tse_assurance.verify_replay_proofs(rev.definition, req, real_child, side="target", release_fingerprint=rev.fingerprint)
    assert real_child.assurance.achieved_level == "L3"
    assert real_child.replay_material["proof_inputs"]["f1"]["controls"][0][3] == 2

    live_pins = real_child.replay_material["source_pins"]
    dep = MetricDependencyPin(
        release_id=rev.release_id, object_id="rev_l3", version=1,
        release_fingerprint=rev.fingerprint, graph_fingerprint=digest(rev.definition.wire()),
        referenced_nodes=[f"{parent.release_id}:r"], unit="CNY", achieved_level="L3",
        source_pins=live_pins, latest_closed_watermark=None, parent_total=real_child.parent_total,
    )
    closure = CommonWatermarkClosure(
        parent_release_id=parent.release_id, parent_fingerprint=parent.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep],
        common_watermark=None, minimum_achieved_level="L3", incomplete_watermarks=[rev.release_id],
    )
    parent_res = ExecutionResultV2(
        plan_id="p" * 32, parent_total="100",
        assurance=AssuranceReceipt(requested_level="L3", achieved_level="L3", trust_label="L3 ok", control_digest="c" * 32),
        replay_material={
            "release_id": parent.release_id, "release_fingerprint": parent.fingerprint,
            "graph_fingerprint": digest(parent.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": live_pins,
        },
    )
    comp = CompositeExecutionResultV3(
        dag=dag, parent_result=parent_res, child_results={rev.release_id: real_child}, watermark_closure=closure,
    )
    assert comp.parent_result.assurance.achieved_level == "L3"

    # Projected-key digest (non-file digest, text/identity grain -> 1 roster read, NOT 2!) MUST also pass!
    from app.tally.tse.assurance import _RosterDigest
    rd = _RosterDigest()
    rd.add(("2026-01-01", "e1"))
    rd.add(("2026-01-05", "e2"))
    proj_digest = rd.finish()
    rev_proj_g = rev_g.model_copy(update={
        "assurance": rev_g.assurance.model_copy(update={
            "rosters": [rev_g.assurance.rosters[0].model_copy(update={"content_digest": proj_digest})]
        })
    })
    rev_proj = ReleaseWrapperV2(release_id="rel_l3_proj", space_id="workspace", version=1, definition=rev_proj_g, fingerprint=digest(rev_proj_g.wire()))
    p_proj_g = p_g.model_copy(update={
        "object_id": "rev_l3_proj_p",
        "formulas": {"r": FormulaNode(node_id="r", label="r", op="metric_ref", metric_ref=MetricRef(release_id=rev_proj.release_id, object_id="rev_l3", version=1, fingerprint=rev_proj.fingerprint))},
    })
    parent_proj = ReleaseWrapperV2(release_id="rel_l3_proj_p", space_id="workspace", version=1, definition=p_proj_g, fingerprint=digest(p_proj_g.wire()))
    dag_proj = MetricDagBundle(
        parent_release=parent_proj, resolved_releases={rev_proj.release_id: rev_proj}, topological_releases=[rev_proj.release_id],
        dependency_digest=_metric_dag_digest(parent_proj, {rev_proj.release_id: rev_proj}, [rev_proj.release_id]),
    )
    req_proj = ExecutionRequestV2(release_id=rev_proj.release_id, purpose="explore", period=period, requested_assurance="L3")
    log_p = probe_exe.build_logical_plan(rev_proj.definition, req_proj, release_fingerprint=rev_proj.fingerprint)
    phys_p = probe_exe.compile_physical_plan(rev_proj.definition, log_p, dialect="sqlite", source_pins=probe_exe.source_pins, actor_domain=probe_exe.actor_domain)
    real_proj = await probe_exe.execute(rev_proj.definition, phys_p)
    tse_assurance.verify_replay_proofs(rev_proj.definition, req_proj, real_proj, side="target", release_fingerprint=rev_proj.fingerprint)
    dep_p = dep.model_copy(update={
        "release_id": rev_proj.release_id, "release_fingerprint": rev_proj.fingerprint,
        "graph_fingerprint": digest(rev_proj.definition.wire()), "referenced_nodes": [f"{parent_proj.release_id}:r"],
    })
    closure_p = closure.model_copy(update={
        "parent_release_id": parent_proj.release_id, "parent_fingerprint": parent_proj.fingerprint,
        "dependencies": [dep_p], "incomplete_watermarks": [rev_proj.release_id],
    })
    parent_res_p = parent_res.model_copy(update={
        "replay_material": {**parent_res.replay_material, "release_id": parent_proj.release_id,
                            "release_fingerprint": parent_proj.fingerprint, "graph_fingerprint": digest(parent_proj.definition.wire())}
    })
    comp_p = CompositeExecutionResultV3(
        dag=dag_proj, parent_result=parent_res_p, child_results={rev_proj.release_id: real_proj}, watermark_closure=closure_p,
    )
    assert comp_p.parent_result.assurance.achieved_level == "L3"

    # Dropping validation read and resealing MUST fail!
    qs_drop = [q for q in real_proj.replay_material["queries"] if not (q["nodes"] == ["assurance"] and q["source_id"] == "src_f" and q["rows"] == 1 and q["statement_digest"] == real_proj.assurance.fact_proofs["f1"].statement_digests[-1])]
    fp_drop = real_proj.assurance.fact_proofs["f1"].model_copy(update={"statement_digests": real_proj.assurance.fact_proofs["f1"].statement_digests[:-1]})
    rec_drop = real_proj.assurance.model_copy(update={"fact_proofs": {"f1": fp_drop}})
    mat_drop = {**real_proj.replay_material, "queries": qs_drop, "statement_digests": [q["statement_digest"] for q in qs_drop], "fact_proofs": rec_drop.wire()["fact_proofs"]}
    mat_drop.pop("proof_digest", None)
    mat_drop["proof_digest"] = digest([real_proj.plan_id, mat_drop, rec_drop.wire()])
    bad_proj = real_proj.model_copy(update={"assurance": rec_drop, "replay_material": mat_drop})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(
            dag=dag_proj, parent_result=parent_res_p, child_results={rev_proj.release_id: bad_proj}, watermark_closure=closure_p,
        )


async def test_phase3_0_17_authoritative_tse_parity_conflicts_budget_sametable_and_hybrid(tmp_path):
    """Regressions for R1 c1ad8664: rule_conflict, real >1000 bind hybrid vs 23KB SQL, same-table 2-fact, malformed inputs & hybrid composite."""
    from types import SimpleNamespace
    from app.tally.tse import assurance as tse_assurance
    from app.tally.tse.executor_v2 import PlanExecutor
    from app.tally.v2_contracts import RuleLayer

    db = tmp_path / "parity.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE f_a (d DATE, eid TEXT, amt INTEGER, wm TEXT)")
    con.execute("INSERT INTO f_a VALUES ('2026-01-01', 'a1', 20, '2026-02-01T00:00:00Z'), ('2026-01-01', 'a2', 40, '2026-02-01T00:00:00Z')")
    con.commit()
    con.close()

    src = SimpleNamespace(
        id="src1", name="s1", kind="sqlite", enabled=True, readonly=True, origin="manual",
        options={}, host=None, port=None, username=None, password=None, database=str(db), schema_cache=None,
    )
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    exe = PlanExecutor({"src1": src}, principal=principal)
    period = Period(start="2026-01-01", end="2026-01-02")
    wm_utc = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)

    # 1. Two facts (fa & fb) sharing the EXACT SAME physical table f_a -> identical daily SQL digest MUST PASS!
    g_same = DefinitionGraph(
        lifecycle="published", object_id="same_tbl", name="同表双事实", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
            "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
        }),
        facts={
            "fa": FactSpec(fact_id="fa", label="事实A", grain_terms=["eid"], day_term="day"),
            "fb": FactSpec(fact_id="fb", label="事实B", grain_terms=["eid"], day_term="day"),
        },
        operands={
            "oa": OperandSpec(operand_id="oa", label="A金额", fact_id="fa", op="sum", measure_term="amt", unit="CNY"),
            "ob": OperandSpec(operand_id="ob", label="B金额", fact_id="fb", op="sum", measure_term="amt", unit="CNY"),
        },
        formulas={"tot": FormulaNode(node_id="tot", label="合计", op="add", inputs=["oa", "ob"], unit="CNY")},
        output="tot",
        assurance=AssurancePolicy(batch_controls=[
            BatchControlRef(source_id="src1", fact_id="fa", table="f_a", watermark_column="wm"),
            BatchControlRef(source_id="src1", fact_id="fb", table="f_a", watermark_column="wm"),
        ]),
        binding=PhysicalBindingV2(facts={
            "fa": FactBindingV2(fact_id="fa", source_id="src1", table="f_a", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"}),
            "fb": FactBindingV2(fact_id="fb", source_id="src1", table="f_a", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"}),
        }),
    )
    rel_same = ReleaseWrapperV2(release_id="rel_same", space_id="workspace", version=1, definition=g_same, fingerprint=digest(g_same.wire()))
    pg_same = DefinitionGraph(
        lifecycle="published", object_id="same_p", name="同表组合", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_same.release_id, object_id="same_tbl", version=1, fingerprint=rel_same.fingerprint))},
        output="c", binding=PhysicalBindingV2(),
    )
    p_same = ReleaseWrapperV2(release_id="rel_same_p", space_id="workspace", version=1, definition=pg_same, fingerprint=digest(pg_same.wire()))
    dag_same = MetricDagBundle(
        parent_release=p_same, resolved_releases={rel_same.release_id: rel_same},
        topological_releases=[rel_same.release_id],
        dependency_digest=_metric_dag_digest(p_same, {rel_same.release_id: rel_same}, [rel_same.release_id]),
    )
    req_same = ExecutionRequestV2(release_id=rel_same.release_id, purpose="explore", period=period, requested_assurance="L2")
    log_same = exe.build_logical_plan(g_same, req_same, release_fingerprint=rel_same.fingerprint)
    for force_ref in (False, True):
        phys_same = exe.compile_physical_plan(g_same, log_same, dialect="sqlite", source_pins=exe.source_pins, actor_domain=exe.actor_domain, force_reference_engine=force_ref)
        res_same = await exe.execute(g_same, phys_same)
        dep_same = MetricDependencyPin(
            release_id=rel_same.release_id, object_id="same_tbl", version=1,
            release_fingerprint=rel_same.fingerprint, graph_fingerprint=digest(g_same.wire()),
            referenced_nodes=[f"{p_same.release_id}:c"], unit="CNY", achieved_level="L2",
            source_pins=res_same.replay_material["source_pins"], latest_closed_watermark=wm_utc, parent_total=res_same.parent_total,
        )
        cl_same = CommonWatermarkClosure(
            parent_release_id=p_same.release_id, parent_fingerprint=p_same.fingerprint, period=period,
            calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_same], common_watermark=wm_utc, minimum_achieved_level="L2",
        )
        pr_same = ExecutionResultV2(
            plan_id="p" * 32, parent_total=res_same.parent_total,
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
            replay_material={
                "release_id": p_same.release_id, "release_fingerprint": p_same.fingerprint,
                "graph_fingerprint": digest(pg_same.wire()), "period": period.wire(),
                "actor_domain": res_same.replay_material["actor_domain"], "groups": [],
                "side": "target", "purpose": "explore", "scope_filters": None,
                "source_pins": res_same.replay_material["source_pins"],
            },
        )
        assert CompositeExecutionResultV3(dag=dag_same, parent_result=pr_same, child_results={rel_same.release_id: res_same}, watermark_closure=cl_same).parent_result.parent_total == "120"

    # 2. Real >1000 bind param _ScheduleBudget -> genuine TSE hybrid_streaming receipt MUST PASS V3!
    g_big = g_same.model_copy(update={
        "operands": {
            "oa": g_same.operands["oa"].model_copy(update={
                "where": PredicateExpr(op="all", children=[
                    PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="eid", op="not_in", values=[f"x_{i}" for i in range(500)])),
                    PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="eid", op="not_in", values=[f"y_{i}" for i in range(500)])),
                ])
            }),
            "ob": g_same.operands["ob"],
        },
        "rule_layers": [RuleLayer(
            layer_id="r_pos", target_scope="oa", provenance_ref="doc_r",
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["0"])),
        )],
    })
    rel_big = ReleaseWrapperV2(release_id="rel_big", space_id="workspace", version=1, definition=g_big, fingerprint=digest(g_big.wire()))
    pg_big = pg_same.model_copy(update={"formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_big.release_id, object_id="same_tbl", version=1, fingerprint=rel_big.fingerprint))}})
    p_big = ReleaseWrapperV2(release_id="rel_big_p", space_id="workspace", version=1, definition=pg_big, fingerprint=digest(pg_big.wire()))
    dag_big = MetricDagBundle(parent_release=p_big, resolved_releases={rel_big.release_id: rel_big}, topological_releases=[rel_big.release_id], dependency_digest=_metric_dag_digest(p_big, {rel_big.release_id: rel_big}, [rel_big.release_id]))
    req_big = ExecutionRequestV2(release_id=rel_big.release_id, purpose="explore", period=period, requested_assurance="L2")
    res_big = await exe.run(g_big, req_big, release_fingerprint=rel_big.fingerprint)
    assert res_big.replay_material["decision"]["engine"] == "hybrid_streaming"
    dep_big = dep_same.model_copy(update={"release_id": rel_big.release_id, "release_fingerprint": rel_big.fingerprint, "graph_fingerprint": digest(g_big.wire()), "referenced_nodes": [f"{p_big.release_id}:c"], "parent_total": res_big.parent_total})
    cl_big = cl_same.model_copy(update={"parent_release_id": p_big.release_id, "parent_fingerprint": p_big.fingerprint, "dependencies": [dep_big]})
    pr_big = pr_same.model_copy(update={"parent_total": res_big.parent_total, "replay_material": {**pr_same.replay_material, "release_id": p_big.release_id, "release_fingerprint": p_big.fingerprint, "graph_fingerprint": digest(pg_big.wire())}})
    assert CompositeExecutionResultV3(dag=dag_big, parent_result=pr_big, child_results={rel_big.release_id: res_big}, watermark_closure=cl_big).parent_result.parent_total == "120"

    # 3. 350 long strings in 1 rule (<65KB, <1000 params) -> relabeling reference to hybrid MUST FAIL!
    g_str = g_same.model_copy(update={
        "rule_layers": [RuleLayer(
            layer_id="r_str", target_scope="oa", provenance_ref="doc_s",
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="eid", op="not_in", values=[f"s{i:03d}_" + ("z" * 45) for i in range(350)])),
        )]
    })
    rel_str = ReleaseWrapperV2(release_id="rel_str", space_id="workspace", version=1, definition=g_str, fingerprint=digest(g_str.wire()))
    pg_str = pg_same.model_copy(update={"formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_str.release_id, object_id="same_tbl", version=1, fingerprint=rel_str.fingerprint))}})
    p_str = ReleaseWrapperV2(release_id="rel_str_p", space_id="workspace", version=1, definition=pg_str, fingerprint=digest(pg_str.wire()))
    dag_str = MetricDagBundle(parent_release=p_str, resolved_releases={rel_str.release_id: rel_str}, topological_releases=[rel_str.release_id], dependency_digest=_metric_dag_digest(p_str, {rel_str.release_id: rel_str}, [rel_str.release_id]))
    res_str_ref = await exe.run(g_str, ExecutionRequestV2(release_id=rel_str.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=rel_str.fingerprint, force_reference_engine=True)
    fake_hyb_mat = {**res_str_ref.replay_material, "decision": {**res_str_ref.replay_material["decision"], "engine": "hybrid_streaming", "fallback_reason": "rule schedule exceeds SQL length or parameter budget"}}
    fake_hyb_mat.pop("proof_digest", None)
    fake_hyb_mat["proof_digest"] = digest([res_str_ref.plan_id, fake_hyb_mat, res_str_ref.assurance.wire()])
    fake_hyb = res_str_ref.model_copy(update={"replay_material": fake_hyb_mat})
    dep_str = dep_same.model_copy(update={"release_id": rel_str.release_id, "release_fingerprint": rel_str.fingerprint, "graph_fingerprint": digest(g_str.wire()), "referenced_nodes": [f"{p_str.release_id}:c"], "parent_total": res_str_ref.parent_total})
    cl_str = cl_same.model_copy(update={"parent_release_id": p_str.release_id, "parent_fingerprint": p_str.fingerprint, "dependencies": [dep_str]})
    pr_str = pr_same.model_copy(update={"parent_total": res_str_ref.parent_total, "replay_material": {**pr_same.replay_material, "release_id": p_str.release_id, "release_fingerprint": p_str.fingerprint, "graph_fingerprint": digest(pg_str.wire())}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag_str, parent_result=pr_str, child_results={rel_str.release_id: fake_hyb}, watermark_closure=cl_str)

    # 4. Conflicting rules (amt>0 and amt>30 with no override) MUST FAIL with rule_conflict!
    g_conf = g_same.model_copy(update={
        "rule_layers": [
            RuleLayer(layer_id="r1", target_scope="oa", provenance_ref="d1", predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["0"]))),
            RuleLayer(layer_id="r2", target_scope="oa", provenance_ref="d2", predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["30"]))),
        ]
    })
    rel_conf = ReleaseWrapperV2(release_id="rel_conf", space_id="workspace", version=1, definition=g_conf, fingerprint=digest(g_conf.wire()))
    pg_conf = pg_same.model_copy(update={"formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_conf.release_id, object_id="same_tbl", version=1, fingerprint=rel_conf.fingerprint))}})
    p_conf = ReleaseWrapperV2(release_id="rel_conf_p", space_id="workspace", version=1, definition=pg_conf, fingerprint=digest(pg_conf.wire()))
    dag_conf = MetricDagBundle(parent_release=p_conf, resolved_releases={rel_conf.release_id: rel_conf}, topological_releases=[rel_conf.release_id], dependency_digest=_metric_dag_digest(p_conf, {rel_conf.release_id: rel_conf}, [rel_conf.release_id]))
    mat_conf = {**res_same.replay_material, "release_id": rel_conf.release_id, "release_fingerprint": rel_conf.fingerprint, "graph_fingerprint": digest(g_conf.wire())}
    mat_conf.pop("proof_digest", None)
    mat_conf["proof_digest"] = digest([res_same.plan_id, mat_conf, res_same.assurance.wire()])
    res_conf = res_same.model_copy(update={"replay_material": mat_conf})
    dep_conf = dep_same.model_copy(update={"release_id": rel_conf.release_id, "release_fingerprint": rel_conf.fingerprint, "graph_fingerprint": digest(g_conf.wire()), "referenced_nodes": [f"{p_conf.release_id}:c"]})
    cl_conf = cl_same.model_copy(update={"parent_release_id": p_conf.release_id, "parent_fingerprint": p_conf.fingerprint, "dependencies": [dep_conf]})
    pr_conf = pr_same.model_copy(update={"replay_material": {**pr_same.replay_material, "release_id": p_conf.release_id, "release_fingerprint": p_conf.fingerprint, "graph_fingerprint": digest(pg_conf.wire())}})
    with pytest.raises(ValidationError, match="rule_conflict"):
        CompositeExecutionResultV3(dag=dag_conf, parent_result=pr_conf, child_results={rel_conf.release_id: res_conf}, watermark_closure=cl_conf)

    # 5. Malformed proof_inputs, unknown groups=['ghost'], omitted mirrors/scope_filters, forged 64-hex digest, extreme 9999 cutoff -> clean ValidationError!
    def _mut(updates: dict, drop_keys: tuple[str, ...] = ()) -> ExecutionResultV2:
        m = {k: v for k, v in res_same.replay_material.items() if k not in drop_keys}
        m.update(updates)
        m.pop("proof_digest", None)
        m["proof_digest"] = digest([res_same.plan_id, m, res_same.assurance.wire()])
        return res_same.model_copy(update={"replay_material": m})

    for bad_child in (
        _mut({"proof_inputs": {"fa": None, "fb": res_same.replay_material["proof_inputs"]["fb"]}}),
        _mut({"proof_inputs": {"fa": [], "fb": res_same.replay_material["proof_inputs"]["fb"]}}),
        _mut({}, drop_keys=("scope_filters",)),
        _mut({}, drop_keys=("fact_proofs",)),
        _mut({}, drop_keys=("statement_digests",)),
        _mut({"queries": [{**res_same.replay_material["queries"][0], "statement_digest": "f" * 64}, *res_same.replay_material["queries"][1:]]}),
        _mut({"proof_inputs": {**res_same.replay_material["proof_inputs"], "fa": {**res_same.replay_material["proof_inputs"]["fa"], "knowledge_cutoff": "9999-12-31T23:59:59Z"}}}),
    ):
        with pytest.raises(ValidationError):
            CompositeExecutionResultV3(dag=dag_same, parent_result=pr_same, child_results={rel_same.release_id: bad_child}, watermark_closure=cl_same)

    # Unknown groups=["ghost"] on both parent & child -> clean ValidationError (never KeyError!)
    with pytest.raises(ValidationError):
        CompositeExecutionResultV3(
            dag=dag_same,
            parent_result=pr_same.model_copy(update={"replay_material": {**pr_same.replay_material, "groups": ["ghost"]}}),
            child_results={rel_same.release_id: _mut({"groups": ["ghost"]})},
            watermark_closure=cl_same,
        )

    # 6. Hybrid composite (local fact + child metric_ref) using local_fact_subgraph + hybrid_local_results!
    hyb_g = DefinitionGraph(
        lifecycle="published", object_id="hyb_comp", name="混合复合", owner="owner", unit="CNY",
        glossary=g_same.glossary,
        facts={"fa": g_same.facts["fa"]},
        operands={"oa": g_same.operands["oa"]},
        formulas={
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_same.release_id, object_id="same_tbl", version=1, fingerprint=rel_same.fingerprint)),
            "sum_all": FormulaNode(node_id="sum_all", label="总计", op="add", inputs=["oa", "c"], unit="CNY"),
        },
        output="sum_all",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fa", table="f_a", watermark_column="wm")]),
        binding=PhysicalBindingV2(facts={"fa": g_same.binding.facts["fa"]}),
    )
    hyb_p = ReleaseWrapperV2(release_id="rel_hyb_p", space_id="workspace", version=1, definition=hyb_g, fingerprint=digest(hyb_g.wire()))
    dag_hyb = MetricDagBundle(parent_release=hyb_p, resolved_releases={rel_same.release_id: rel_same}, topological_releases=[rel_same.release_id], dependency_digest=_metric_dag_digest(hyb_p, {rel_same.release_id: rel_same}, [rel_same.release_id]))
    local_g = local_fact_subgraph(hyb_g)
    local_res = await exe.run(local_g, ExecutionRequestV2(release_id=hyb_p.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=digest(local_g.wire()))
    hyb_parent_res = ExecutionResultV2(
        plan_id=local_res.plan_id, parent_total="180", parent_operands=local_res.parent_operands,
        assurance=local_res.assurance,
        replay_material={
            "release_id": hyb_p.release_id, "release_fingerprint": hyb_p.fingerprint,
            "graph_fingerprint": digest(hyb_g.wire()), "period": period.wire(),
            "actor_domain": local_res.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": local_res.replay_material["source_pins"],
        },
    )
    dep_hyb = dep_same.model_copy(update={"referenced_nodes": [f"{hyb_p.release_id}:c"]})
    cl_hyb = cl_same.model_copy(
        update={
            "parent_release_id": hyb_p.release_id,
            "parent_fingerprint": hyb_p.fingerprint,
            "dependencies": [dep_hyb],
            "parent_has_local_facts": True,
            "parent_local_watermark": wm_utc,
            "parent_local_achieved_level": "L2",
        }
    )
    ok_hyb = CompositeExecutionResultV3(
        dag=dag_hyb, parent_result=hyb_parent_res, child_results={rel_same.release_id: res_same},
        watermark_closure=cl_hyb, hybrid_local_results={hyb_p.release_id: local_res},
    )
    assert ok_hyb.parent_result.parent_total == "180"
    assert "replay_displays" not in ok_hyb.wire()
    with pytest.raises(ValidationError, match="hybrid_local_results"):
        CompositeExecutionResultV3(
            dag=dag_hyb, parent_result=hyb_parent_res, child_results={rel_same.release_id: res_same}, watermark_closure=cl_hyb,
        )

    # 7. R1 5af369f1 P0 #1: mirrored operand tampering (oa=90, total=210) while local_res.parent_total=60 MUST FAIL!
    tampered_local = local_res.model_copy(update={"parent_operands": {"oa": "90"}})
    tampered_hyb_parent = hyb_parent_res.model_copy(update={"parent_operands": {"oa": "90"}, "parent_total": "210"})
    with pytest.raises(ValidationError, match="局部操作数精确汇总不一致"):
        CompositeExecutionResultV3(
            dag=dag_hyb, parent_result=tampered_hyb_parent, child_results={rel_same.release_id: res_same},
            watermark_closure=cl_hyb, hybrid_local_results={hyb_p.release_id: tampered_local},
        )
    # Extra mirrored operand MUST FAIL!
    extra_local = local_res.model_copy(update={"parent_operands": {"oa": "60", "extra": "1"}})
    extra_hyb_parent = hyb_parent_res.model_copy(update={"parent_operands": {"oa": "60", "extra": "1"}})
    with pytest.raises(ValidationError, match="parent_operands 键集"):
        CompositeExecutionResultV3(
            dag=dag_hyb, parent_result=extra_hyb_parent, child_results={rel_same.release_id: res_same},
            watermark_closure=cl_hyb, hybrid_local_results={hyb_p.release_id: extra_local},
        )

    # 8. R1 5af369f1 P0 #2: nested hybrid with dated local count ONLY (no local watermark) MUST NOT inherit child watermark!
    con_c = sqlite3.connect(db)
    con_c.execute("CREATE TABLE ctrl_fa (d DATE, cnt INTEGER)")
    con_c.execute("INSERT INTO ctrl_fa VALUES ('2026-01-01', 2)")
    con_c.commit()
    con_c.close()
    hyb_dated_g = hyb_g.model_copy(update={
        "object_id": "hyb_dated",
        "assurance": AssurancePolicy(batch_controls=[
            BatchControlRef(source_id="src1", fact_id="fa", control_table="ctrl_fa", control_day_column="d", control_count_column="cnt")
        ]),
    })
    hyb_dated = ReleaseWrapperV2(release_id="rel_hyb_dated", space_id="workspace", version=1, definition=hyb_dated_g, fingerprint=digest(hyb_dated_g.wire()))
    top_g = DefinitionGraph(
        lifecycle="published", object_id="top_pure", name="顶层纯组合", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={"h": FormulaNode(node_id="h", label="h", op="metric_ref", metric_ref=MetricRef(release_id=hyb_dated.release_id, object_id="hyb_dated", version=1, fingerprint=hyb_dated.fingerprint))},
        output="h", binding=PhysicalBindingV2(),
    )
    top_p = ReleaseWrapperV2(release_id="rel_top_p", space_id="workspace", version=1, definition=top_g, fingerprint=digest(top_g.wire()))
    dag_top = MetricDagBundle(
        parent_release=top_p,
        resolved_releases={rel_same.release_id: rel_same, hyb_dated.release_id: hyb_dated},
        topological_releases=[rel_same.release_id, hyb_dated.release_id],
        dependency_digest=_metric_dag_digest(top_p, {rel_same.release_id: rel_same, hyb_dated.release_id: hyb_dated}, [rel_same.release_id, hyb_dated.release_id]),
    )
    local_dated_g = local_fact_subgraph(hyb_dated_g)
    local_dated_res = await exe.run(local_dated_g, ExecutionRequestV2(release_id=hyb_dated.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=digest(local_dated_g.wire()))
    hyb_dated_res = ExecutionResultV2(
        plan_id=local_dated_res.plan_id, parent_total="180", parent_operands=local_dated_res.parent_operands,
        assurance=local_dated_res.assurance,
        replay_material={
            "release_id": hyb_dated.release_id, "release_fingerprint": hyb_dated.fingerprint,
            "graph_fingerprint": digest(hyb_dated_g.wire()), "period": period.wire(),
            "actor_domain": local_dated_res.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": local_dated_res.replay_material["source_pins"],
        },
    )
    top_res = ExecutionResultV2(
        plan_id="p" * 32, parent_total="180",
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": top_p.release_id, "release_fingerprint": top_p.fingerprint,
            "graph_fingerprint": digest(top_g.wire()), "period": period.wire(),
            "actor_domain": local_dated_res.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": local_dated_res.replay_material["source_pins"],
        },
    )
    dep_same_t = dep_same.model_copy(update={"referenced_nodes": [f"{hyb_dated.release_id}:c"]})
    dep_hyb_none = MetricDependencyPin(
        release_id=hyb_dated.release_id, object_id="hyb_dated", version=1,
        release_fingerprint=hyb_dated.fingerprint, graph_fingerprint=digest(hyb_dated_g.wire()),
        referenced_nodes=[f"{top_p.release_id}:h"], unit="CNY", achieved_level="L2",
        source_pins=local_dated_res.replay_material["source_pins"], latest_closed_watermark=None, parent_total="180",
    )
    cl_top_ok = CommonWatermarkClosure(
        parent_release_id=top_p.release_id, parent_fingerprint=top_p.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_same_t, dep_hyb_none],
        common_watermark=None, minimum_achieved_level="L2", incomplete_watermarks=[hyb_dated.release_id],
    )
    assert CompositeExecutionResultV3(
        dag=dag_top, parent_result=top_res,
        child_results={rel_same.release_id: res_same, hyb_dated.release_id: hyb_dated_res},
        watermark_closure=cl_top_ok, hybrid_local_results={hyb_dated.release_id: local_dated_res},
    ).watermark_closure.incomplete_watermarks == [hyb_dated.release_id]
    # Falsely inheriting rel_same's Feb 1 watermark onto hyb_dated MUST FAIL!
    cl_top_bad = CommonWatermarkClosure(
        parent_release_id=top_p.release_id, parent_fingerprint=top_p.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"),
        dependencies=[dep_same_t, dep_hyb_none.model_copy(update={"latest_closed_watermark": wm_utc})],
        common_watermark=wm_utc, minimum_achieved_level="L2",
    )
    with pytest.raises(ValidationError, match="缺少完整控制水位证明"):
        CompositeExecutionResultV3(
            dag=dag_top, parent_result=top_res,
            child_results={rel_same.release_id: res_same, hyb_dated.release_id: hyb_dated_res},
            watermark_closure=cl_top_bad, hybrid_local_results={hyb_dated.release_id: local_dated_res},
        )

    # 9. R1 5af369f1 P0 #3: 34 local operands (mixed units + large 10^18 values) build shallow depth<=2 local_fact_subgraph without overflow!
    many_ops = {
        f"op_{i:02d}": OperandSpec(operand_id=f"op_{i:02d}", label=f"量{i}", fact_id="fa", op="sum", measure_term="amt", unit="CNY" if i % 2 == 0 else "kg")
        for i in range(34)
    }
    g_many = hyb_g.model_copy(update={
        "operands": many_ops,
        "formulas": {
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_same.release_id, object_id="same_tbl", version=1, fingerprint=rel_same.fingerprint)),
            "s0": FormulaNode(node_id="s0", label="s0", op="multiply", inputs=["op_00", "op_01"]),
            "out": FormulaNode(node_id="out", label="out", op="multiply", inputs=["s0", "c"]),
        },
        "output": "out",
        "unit": "",
    })
    sub_many = local_fact_subgraph(g_many)
    assert len(sub_many.operands) == 34
    assert len(sub_many.formulas) == 4  # 3 chunks (12+12+10) + 1 root -> depth 2!

    # 10. R1 5af369f1 P1 #4: DisplaySpec(limit=1) preserved via replay_displays on SQL & reference (groups=[] & groups=["eid"])!
    from app.tally.v2_contracts import DisplaySpec
    disp = DisplaySpec(limit=1)
    for grps in ([], ["eid"]):
        for force_ref in (False, True):
            req_d = ExecutionRequestV2(release_id=rel_same.release_id, purpose="explore", period=period, groups=grps, display=disp, requested_assurance="L2")
            res_d = await exe.run(g_same, req_d, release_fingerprint=rel_same.fingerprint, force_reference_engine=force_ref)
            pg_d = pg_same.model_copy(update={"glossary": g_same.glossary if grps else BusinessGlossary(terms={})})
            p_d = ReleaseWrapperV2(release_id="rel_same_pd", space_id="workspace", version=1, definition=pg_d, fingerprint=digest(pg_d.wire()))
            dag_d = MetricDagBundle(parent_release=p_d, resolved_releases={rel_same.release_id: rel_same}, topological_releases=[rel_same.release_id], dependency_digest=_metric_dag_digest(p_d, {rel_same.release_id: rel_same}, [rel_same.release_id]))
            dep_d = dep_same.model_copy(update={"referenced_nodes": [f"{p_d.release_id}:c"]})
            cl_d = cl_same.model_copy(update={"parent_release_id": p_d.release_id, "parent_fingerprint": p_d.fingerprint, "dependencies": [dep_d]})
            pr_d_parts = (
                [
                    {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "40"},
                    {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "80"},
                ]
                if grps
                else []
            )
            pr_d_mat = {
                **pr_same.replay_material,
                "release_id": p_d.release_id, "release_fingerprint": p_d.fingerprint,
                "graph_fingerprint": digest(pg_d.wire()), "groups": grps,
                **({"metric_ref_values": {"c": "120"}} if grps else {}),
            }
            pr_d = pr_same.model_copy(update={"full_partitions": pr_d_parts, "replay_material": pr_d_mat})
            ok_d = CompositeExecutionResultV3(
                dag=dag_d, parent_result=pr_d, child_results={rel_same.release_id: res_d},
                watermark_closure=cl_d, replay_displays={rel_same.release_id: disp},
            )
            assert ok_d.parent_result.parent_total == "120"

    # 11. R1 3ef766c3: grouped hybrid with operand named "total" passes genuinely and rejects mirrored 90 tamper!
    hyb_tot_g = DefinitionGraph(
        lifecycle="published", object_id="hyb_tot", name="分组混合总计", owner="owner", unit="CNY",
        glossary=g_same.glossary,
        facts={"fa": g_same.facts["fa"]},
        operands={"total": OperandSpec(operand_id="total", label="局部总计", fact_id="fa", op="sum", measure_term="amt", unit="CNY")},
        formulas={
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_same.release_id, object_id="same_tbl", version=1, fingerprint=rel_same.fingerprint)),
            "out": FormulaNode(node_id="out", label="合计", op="add", inputs=["total", "c"], unit="CNY"),
        },
        output="out",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fa", table="f_a", watermark_column="wm")]),
        binding=PhysicalBindingV2(facts={"fa": g_same.binding.facts["fa"]}),
    )
    hyb_tot = ReleaseWrapperV2(release_id="rel_hyb_tot", space_id="workspace", version=1, definition=hyb_tot_g, fingerprint=digest(hyb_tot_g.wire()))
    dag_ht = MetricDagBundle(parent_release=hyb_tot, resolved_releases={rel_same.release_id: rel_same}, topological_releases=[rel_same.release_id], dependency_digest=_metric_dag_digest(hyb_tot, {rel_same.release_id: rel_same}, [rel_same.release_id]))
    loc_ht_g = local_fact_subgraph(hyb_tot_g)
    for force_ref in (False, True):
        res_child_g = await exe.run(g_same, ExecutionRequestV2(release_id=rel_same.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"), release_fingerprint=rel_same.fingerprint, force_reference_engine=force_ref)
        loc_ht_res = await exe.run(loc_ht_g, ExecutionRequestV2(release_id=hyb_tot.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"), release_fingerprint=digest(loc_ht_g.wire()), force_reference_engine=force_ref)
        ht_parent_res = ExecutionResultV2(
            plan_id=loc_ht_res.plan_id, parent_total="180", parent_operands=loc_ht_res.parent_operands,
            full_partitions=[
                {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "operands": {"total": "20"}, "value": "60"},
                {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "operands": {"total": "40"}, "value": "120"},
            ],
            assurance=loc_ht_res.assurance,
            replay_material={
                "release_id": hyb_tot.release_id, "release_fingerprint": hyb_tot.fingerprint,
                "graph_fingerprint": digest(hyb_tot_g.wire()), "period": period.wire(),
                "actor_domain": loc_ht_res.replay_material["actor_domain"], "groups": ["eid"],
                "side": "target", "purpose": "explore", "scope_filters": None,
                "source_pins": loc_ht_res.replay_material["source_pins"],
                "metric_ref_values": {"c": "120"},
            },
        )
        dep_ht = dep_same.model_copy(update={"referenced_nodes": [f"{hyb_tot.release_id}:c"]})
        cl_ht = cl_same.model_copy(
            update={
                "parent_release_id": hyb_tot.release_id,
                "parent_fingerprint": hyb_tot.fingerprint,
                "dependencies": [dep_ht],
                "parent_has_local_facts": True,
                "parent_local_watermark": wm_utc,
                "parent_local_achieved_level": "L2",
            }
        )
        assert CompositeExecutionResultV3(
            dag=dag_ht, parent_result=ht_parent_res, child_results={rel_same.release_id: res_child_g},
            watermark_closure=cl_ht, hybrid_local_results={hyb_tot.release_id: loc_ht_res},
        ).parent_result.parent_total == "180"
        if force_ref:
            # Tamper local & parent total=90 while partitions remain 20+40 -> MUST FAIL conservation!
            bad_loc = loc_ht_res.model_copy(update={"parent_total": "90", "parent_operands": {"total": "90"}})
            bad_par = ht_parent_res.model_copy(update={"parent_total": "210", "parent_operands": {"total": "90"}})
            with pytest.raises(ValidationError, match="不守恒"):
                CompositeExecutionResultV3(
                    dag=dag_ht, parent_result=bad_par, child_results={rel_same.release_id: res_child_g},
                    watermark_closure=cl_ht, hybrid_local_results={hyb_tot.release_id: bad_loc},
                )
        # Deleting or renaming one grouped leaf parent_operand MUST raise clean ValidationError (never KeyError)!
        missing_ob = res_child_g.model_copy(update={"parent_operands": {"oa": res_child_g.parent_operands["oa"]}})
        renamed_ob = res_child_g.model_copy(update={"parent_operands": {"oa": res_child_g.parent_operands["oa"], "ob_renamed": res_child_g.parent_operands["ob"]}})
        for bad_leaf in (missing_ob, renamed_ob):
            with pytest.raises(ValidationError, match="parent_operands 键集"):
                CompositeExecutionResultV3(
                    dag=dag_ht, parent_result=ht_parent_res, child_results={rel_same.release_id: bad_leaf},
                    watermark_closure=cl_ht, hybrid_local_results={hyb_tot.release_id: loc_ht_res},
                )

    # 12. R1 3ef766c3: 96-char local_agg... operand name allocates short unused ID cleanly!
    long_oid = "local_agg" + ("x" * 87)
    assert len(long_oid) == 96
    g_long_id = hyb_g.model_copy(update={
        "operands": {
            long_oid: OperandSpec(operand_id=long_oid, label="长名", fact_id="fa", op="sum", measure_term="amt", unit="CNY"),
            "la0": OperandSpec(operand_id="la0", label="冲突名", fact_id="fa", op="sum", measure_term="amt", unit="CNY"),
        },
        "formulas": {
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_same.release_id, object_id="same_tbl", version=1, fingerprint=rel_same.fingerprint)),
            "s1": FormulaNode(node_id="s1", label="s1", op="add", inputs=[long_oid, "la0"], unit="CNY"),
            "out": FormulaNode(node_id="out", label="out", op="add", inputs=["s1", "c"], unit="CNY"),
        },
        "output": "out",
    })
    sub_long = local_fact_subgraph(g_long_id)
    assert sub_long.output == "la1"

    # 13. Grouped pure composite with full_partitions and replay_material["metric_ref_values"] MUST PASS,
    #     while forged metric_ref_values or leaf faking metric_ref_values MUST FAIL!
    res_child_grp = await exe.run(
        g_same,
        ExecutionRequestV2(release_id=rel_same.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"),
        release_fingerprint=rel_same.fingerprint,
    )
    pg_grp = pg_same.model_copy(update={"glossary": g_same.glossary})
    p_grp = ReleaseWrapperV2(release_id="rel_pure_grp", space_id="workspace", version=1, definition=pg_grp, fingerprint=digest(pg_grp.wire()))
    dag_pg = MetricDagBundle(
        parent_release=p_grp, resolved_releases={rel_same.release_id: rel_same},
        topological_releases=[rel_same.release_id],
        dependency_digest=_metric_dag_digest(p_grp, {rel_same.release_id: rel_same}, [rel_same.release_id]),
    )
    dep_pg = dep_same.model_copy(update={"referenced_nodes": [f"{p_grp.release_id}:c"]})
    cl_pg = cl_same.model_copy(update={"parent_release_id": p_grp.release_id, "parent_fingerprint": p_grp.fingerprint, "dependencies": [dep_pg]})
    pr_pg = ExecutionResultV2(
        plan_id="p" * 32, parent_total="120", parent_operands={},
        full_partitions=[
            {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "40"},
            {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "80"},
        ],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": p_grp.release_id, "release_fingerprint": p_grp.fingerprint,
            "graph_fingerprint": digest(pg_grp.wire()), "period": period.wire(),
            "actor_domain": res_child_grp.replay_material["actor_domain"], "groups": ["eid"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_child_grp.replay_material["source_pins"],
            "metric_ref_values": {"c": "120"},
        },
    )
    assert len(CompositeExecutionResultV3(dag=dag_pg, parent_result=pr_pg, child_results={rel_same.release_id: res_child_grp}, watermark_closure=cl_pg).parent_result.full_partitions) == 2
    # Forged metric_ref_values MUST FAIL!
    bad_ref_pg = pr_pg.model_copy(update={"replay_material": {**pr_pg.replay_material, "metric_ref_values": {"c": "999"}}})
    with pytest.raises(ValidationError, match="metric_ref_values"):
        CompositeExecutionResultV3(dag=dag_pg, parent_result=bad_ref_pg, child_results={rel_same.release_id: res_child_grp}, watermark_closure=cl_pg)
    # ExecutionResultV2 without parent_operands and without metric_ref_values STILL FAILS!
    with pytest.raises(ValidationError, match="parent_operands"):
        ExecutionResultV2(
            plan_id="p" * 32, parent_total="120", parent_operands={},
            full_partitions=[{"groups": {"eid": "a1"}, "value": "40"}],
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
            replay_material={},
        )
    # Fact-backed ExecutionResultV2 CANNOT bypass preserve_parents_with_partitions via fabricated metric_ref_values!
    with pytest.raises(ValidationError, match="parent_operands"):
        ExecutionResultV2(
            plan_id=res_child_grp.plan_id, parent_total="120", parent_operands={},
            full_partitions=res_child_grp.full_partitions,
            assurance=res_child_grp.assurance,
            replay_material={**res_child_grp.replay_material, "metric_ref_values": {"c": "120"}},
        )
    # Swapping pure composite partition values 40/80 -> 80/40 MUST FAIL!
    swapped_pg = pr_pg.model_copy(update={"full_partitions": [
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "80"},
        {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "40"},
    ]})
    with pytest.raises(ValidationError, match="精确公式重算结果不一致"):
        CompositeExecutionResultV3(dag=dag_pg, parent_result=swapped_pg, child_results={rel_same.release_id: res_child_grp}, watermark_closure=cl_pg)
    # Duplicate or ghost partition members MUST FAIL!
    dup_pg = pr_pg.model_copy(update={"full_partitions": [
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "40"},
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "40"},
    ]})
    with pytest.raises(ValidationError, match="重复的分组成员键"):
        CompositeExecutionResultV3(dag=dag_pg, parent_result=dup_pg, child_results={rel_same.release_id: res_child_grp}, watermark_closure=cl_pg)
    ghost_pg = pr_pg.model_copy(update={"full_partitions": [
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "40"},
        {"eid": "ghost", "groups": {"eid": "ghost"}, "members": ["ghost"], "value": "80"},
    ]})
    with pytest.raises(ValidationError, match="幽灵成员"):
        CompositeExecutionResultV3(dag=dag_pg, parent_result=ghost_pg, child_results={rel_same.release_id: res_child_grp}, watermark_closure=cl_pg)
    # Non-empty full_partitions when groups=[] MUST FAIL!
    bad_ungrped = pr_same.model_copy(update={
        "full_partitions": [{"groups": {}, "members": [], "value": "120"}],
        "replay_material": {**pr_same.replay_material, "metric_ref_values": {"c": "120"}},
    })
    with pytest.raises(ValidationError, match="未请求分组"):
        CompositeExecutionResultV3(dag=dag_same, parent_result=bad_ungrped, child_results={rel_same.release_id: res_same}, watermark_closure=cl_same)
    # R1 5ab93eaf: empty parent full_partitions despite aligned child groups MUST FAIL!
    empty_pg = pr_pg.model_copy(update={"full_partitions": []})
    with pytest.raises(ValidationError, match="不得遗漏"):
        CompositeExecutionResultV3(dag=dag_pg, parent_result=empty_pg, child_results={rel_same.release_id: res_child_grp}, watermark_closure=cl_pg)
    # R1 5ab93eaf: resealing leaf partition value to 999 with unchanged 20+20 operands MUST FAIL!
    bad_leaf_parts = [{**res_child_grp.full_partitions[0], "value": "999"}, *res_child_grp.full_partitions[1:]]
    bad_leaf_mat = {**res_child_grp.replay_material, "partition_digest": digest(bad_leaf_parts)}
    bad_leaf_mat.pop("proof_digest", None)
    bad_leaf_mat["proof_digest"] = digest([res_child_grp.plan_id, bad_leaf_mat, res_child_grp.assurance.wire()])
    bad_leaf_999 = res_child_grp.model_copy(update={"full_partitions": bad_leaf_parts, "replay_material": bad_leaf_mat})
    bad_pr_999 = pr_pg.model_copy(update={"full_partitions": [
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "999"},
        {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "80"},
    ]})
    with pytest.raises(ValidationError, match="分区操作数精确公式重算结果不一致"):
        CompositeExecutionResultV3(dag=dag_pg, parent_result=bad_pr_999, child_results={rel_same.release_id: bad_leaf_999}, watermark_closure=cl_pg)
    # R1 5ab93eaf: hybrid row operands mismatching local proof MUST FAIL!
    bad_hyb_ops = ht_parent_res.model_copy(update={"full_partitions": [
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "operands": {"total": "99"}, "value": "60"},
        {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "operands": {"total": "40"}, "value": "120"},
    ]})
    with pytest.raises(ValidationError, match="与局部回执分区证明不一致"):
        CompositeExecutionResultV3(
            dag=dag_ht, parent_result=bad_hyb_ops, child_results={rel_same.release_id: res_child_g},
            watermark_closure=cl_ht, hybrid_local_results={hyb_tot.release_id: loc_ht_res},
        )

    # 14. R1 9075c113: filtered positive-domain sum with 0 qualifying rows gives 0+20=20 (not null!),
    #     and zero-denominator ratio rows require explicit "value": None (rejecting omitted "value" key)!
    g_pos0 = g_same.model_copy(update={
        "object_id": "pos_zero_sum",
        "operands": {
            "oa": g_same.operands["oa"].model_copy(update={
                "domain": "positive",
                "where": PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["30"])),
            }),
            "ob": g_same.operands["ob"].model_copy(update={"domain": "positive"}),
        },
    })
    rel_pos0 = ReleaseWrapperV2(release_id="rel_pos0", space_id="workspace", version=1, definition=g_pos0, fingerprint=digest(g_pos0.wire()))
    pg_pos0 = pg_grp.model_copy(update={
        "object_id": "pos0_p",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_pos0.release_id, object_id="pos_zero_sum", version=1, fingerprint=rel_pos0.fingerprint))},
    })
    p_pos0 = ReleaseWrapperV2(release_id="rel_pos0_p", space_id="workspace", version=1, definition=pg_pos0, fingerprint=digest(pg_pos0.wire()))
    dag_pos0 = MetricDagBundle(parent_release=p_pos0, resolved_releases={rel_pos0.release_id: rel_pos0}, topological_releases=[rel_pos0.release_id], dependency_digest=_metric_dag_digest(p_pos0, {rel_pos0.release_id: rel_pos0}, [rel_pos0.release_id]))
    for force_ref in (False, True):
        res_pos0 = await exe.run(
            g_pos0,
            ExecutionRequestV2(release_id=rel_pos0.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"),
            release_fingerprint=rel_pos0.fingerprint, force_reference_engine=force_ref,
        )
        # a1 has oa=0 (filtered positive sum, 0 rows > 30) + ob=20 -> value="20"; a2 has oa=40 + ob=40 -> value="80"
        dep_pos0 = dep_same.model_copy(update={
            "release_id": rel_pos0.release_id, "object_id": "pos_zero_sum",
            "release_fingerprint": rel_pos0.fingerprint, "graph_fingerprint": digest(g_pos0.wire()),
            "referenced_nodes": [f"{p_pos0.release_id}:c"], "parent_total": res_pos0.parent_total,
        })
        cl_pos0 = cl_same.model_copy(update={"parent_release_id": p_pos0.release_id, "parent_fingerprint": p_pos0.fingerprint, "dependencies": [dep_pos0]})
        pr_pos0 = ExecutionResultV2(
            plan_id="p" * 32, parent_total="100", parent_operands={},
            full_partitions=[
                {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": "20"},
                {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "80"},
            ],
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
            replay_material={
                "release_id": p_pos0.release_id, "release_fingerprint": p_pos0.fingerprint,
                "graph_fingerprint": digest(pg_pos0.wire()), "period": period.wire(),
                "actor_domain": res_pos0.replay_material["actor_domain"], "groups": ["eid"],
                "side": "target", "purpose": "explore", "scope_filters": None,
                "source_pins": res_pos0.replay_material["source_pins"],
                "metric_ref_values": {"c": "100"},
            },
        )
        assert CompositeExecutionResultV3(dag=dag_pos0, parent_result=pr_pos0, child_results={rel_pos0.release_id: res_pos0}, watermark_closure=cl_pos0).parent_result.parent_total == "100"

    # Zero-denominator ratio (ob / oa where a1 has oa=0 -> value=None): explicit "value": None passes, omitted "value" key MUST FAIL!
    g_ratio0 = g_pos0.model_copy(update={
        "object_id": "pos_zero_ratio", "unit": "",
        "formulas": {"r": FormulaNode(node_id="r", label="比", op="divide", inputs=["ob", "oa"], unit="")},
        "output": "r",
    })
    rel_r0 = ReleaseWrapperV2(release_id="rel_r0", space_id="workspace", version=1, definition=g_ratio0, fingerprint=digest(g_ratio0.wire()))
    pg_r0 = pg_grp.model_copy(update={
        "object_id": "r0_p", "unit": "",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_r0.release_id, object_id="pos_zero_ratio", version=1, fingerprint=rel_r0.fingerprint))},
    })
    p_r0 = ReleaseWrapperV2(release_id="rel_r0_p", space_id="workspace", version=1, definition=pg_r0, fingerprint=digest(pg_r0.wire()))
    dag_r0 = MetricDagBundle(parent_release=p_r0, resolved_releases={rel_r0.release_id: rel_r0}, topological_releases=[rel_r0.release_id], dependency_digest=_metric_dag_digest(p_r0, {rel_r0.release_id: rel_r0}, [rel_r0.release_id]))
    res_r0 = await exe.run(
        g_ratio0,
        ExecutionRequestV2(release_id=rel_r0.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"),
        release_fingerprint=rel_r0.fingerprint,
    )
    dep_r0 = dep_same.model_copy(update={
        "release_id": rel_r0.release_id, "object_id": "pos_zero_ratio", "unit": "",
        "release_fingerprint": rel_r0.fingerprint, "graph_fingerprint": digest(g_ratio0.wire()),
        "referenced_nodes": [f"{p_r0.release_id}:c"], "parent_total": res_r0.parent_total,
    })
    cl_r0 = cl_same.model_copy(update={"parent_release_id": p_r0.release_id, "parent_fingerprint": p_r0.fingerprint, "dependencies": [dep_r0]})
    pr_r0 = ExecutionResultV2(
        plan_id="p" * 32, parent_total=res_r0.parent_total, parent_operands={},
        full_partitions=[
            {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"], "value": None},
            {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "1"},
        ],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": p_r0.release_id, "release_fingerprint": p_r0.fingerprint,
            "graph_fingerprint": digest(pg_r0.wire()), "period": period.wire(),
            "actor_domain": res_r0.replay_material["actor_domain"], "groups": ["eid"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_r0.replay_material["source_pins"],
            "metric_ref_values": {"c": res_r0.parent_total},
        },
    )
    assert CompositeExecutionResultV3(dag=dag_r0, parent_result=pr_r0, child_results={rel_r0.release_id: res_r0}, watermark_closure=cl_r0).parent_result.full_partitions[0]["value"] is None
    # Omitting "value" key on composite row MUST FAIL!
    bad_no_val = pr_r0.model_copy(update={"full_partitions": [
        {"eid": "a1", "groups": {"eid": "a1"}, "members": ["a1"]},
        {"eid": "a2", "groups": {"eid": "a2"}, "members": ["a2"], "value": "1"},
    ]})
    with pytest.raises(ValidationError, match="显式 value 键"):
        CompositeExecutionResultV3(dag=dag_r0, parent_result=bad_no_val, child_results={rel_r0.release_id: res_r0}, watermark_closure=cl_r0)
    # Omitting "value" key on leaf row (even resealed) MUST FAIL!
    leaf_no_val_parts = [{k: v for k, v in res_r0.full_partitions[0].items() if k != "value"}, *res_r0.full_partitions[1:]]
    leaf_no_val_mat = {**res_r0.replay_material, "partition_digest": digest(leaf_no_val_parts)}
    leaf_no_val_mat.pop("proof_digest", None)
    leaf_no_val_mat["proof_digest"] = digest([res_r0.plan_id, leaf_no_val_mat, res_r0.assurance.wire()])
    bad_leaf_no_val = res_r0.model_copy(update={"full_partitions": leaf_no_val_parts, "replay_material": leaf_no_val_mat})
    with pytest.raises(ValidationError, match="显式 value 键"):
        CompositeExecutionResultV3(dag=dag_r0, parent_result=pr_r0, child_results={rel_r0.release_id: bad_leaf_no_val}, watermark_closure=cl_r0)

    # 15. R1 05dc43c9: expired operand rule MUST NOT permit zero on positive-domain unfiltered sum with positive support!
    g_exp = g_same.model_copy(update={
        "object_id": "exp_rule_pos",
        "operands": {
            "oa": g_same.operands["oa"].model_copy(update={"domain": "positive"}),
            "ob": g_same.operands["ob"].model_copy(update={"domain": "positive"}),
        },
        "rule_layers": [RuleLayer(
            layer_id="r_old", target_scope="oa", provenance_ref="doc_old",
            effective=Period(start="2025-01-01", end="2025-01-02"),
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["30"])),
        )],
    })
    rel_exp = ReleaseWrapperV2(release_id="rel_exp", space_id="workspace", version=1, definition=g_exp, fingerprint=digest(g_exp.wire()))
    pg_exp = pg_same.model_copy(update={
        "object_id": "exp_p",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_exp.release_id, object_id="exp_rule_pos", version=1, fingerprint=rel_exp.fingerprint))},
    })
    p_exp = ReleaseWrapperV2(release_id="rel_exp_p", space_id="workspace", version=1, definition=pg_exp, fingerprint=digest(pg_exp.wire()))
    dag_exp = MetricDagBundle(parent_release=p_exp, resolved_releases={rel_exp.release_id: rel_exp}, topological_releases=[rel_exp.release_id], dependency_digest=_metric_dag_digest(p_exp, {rel_exp.release_id: rel_exp}, [rel_exp.release_id]))
    res_exp = await exe.run(g_exp, ExecutionRequestV2(release_id=rel_exp.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=rel_exp.fingerprint)
    dep_exp = dep_same.model_copy(update={
        "release_id": rel_exp.release_id, "object_id": "exp_rule_pos",
        "release_fingerprint": rel_exp.fingerprint, "graph_fingerprint": digest(g_exp.wire()),
        "referenced_nodes": [f"{p_exp.release_id}:c"], "parent_total": "60",
    })
    cl_exp = cl_same.model_copy(update={"parent_release_id": p_exp.release_id, "parent_fingerprint": p_exp.fingerprint, "dependencies": [dep_exp]})
    bad_exp_child = res_exp.model_copy(update={"parent_total": "60", "parent_operands": {"oa": "0", "ob": "60"}})
    bad_exp_parent = pr_same.model_copy(update={
        "parent_total": "60",
        "replay_material": {**pr_same.replay_material, "release_id": p_exp.release_id, "release_fingerprint": p_exp.fingerprint, "graph_fingerprint": digest(pg_exp.wire())},
    })
    with pytest.raises(ValidationError, match="正值操作数 oa 违反适用域"):
        CompositeExecutionResultV3(dag=dag_exp, parent_result=bad_exp_parent, child_results={rel_exp.release_id: bad_exp_child}, watermark_closure=cl_exp)


def test_multidim_whitespace_truncation_duplicates_and_coverage():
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

    with pytest.raises(ValidationError, match="不得大于已搜索轴组合的桶总数"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[cand], searched_axes=[["region"]], unvisited_axes=[["channel"]],
            marginal_cancellation_reserved=1, visited=1000, eligible=1,
            complete=False, scope_disclosure="已检查范围内", coverage=cov,
        )
    with pytest.raises(ValidationError, match="无返回候选切片时不得伪造 coverage"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[], searched_axes=[["region"]], visited=1, eligible=0,
            complete=True, scope_disclosure="全量已检", coverage=cov,
        )
    with pytest.raises(ValidationError, match="coverage.unit"):
        MultiDimSearchResult(
            groups=["region", "channel"], unit="CNY", certified_cells=cells, total_cells=2,
            candidates=[cand], searched_axes=[["region"]],
            marginal_cancellation_reserved=1, visited=1, eligible=1,
            complete=True, scope_disclosure="全量已检",
            coverage=cov.model_copy(update={"unit": "kg"}),
        )


async def test_phase3_0_15_schedule_authority_node_order_dialect_and_global_read_order(tmp_path):
    """Regressions for R1 49be057d: null schedule, reordered pushed/local nodes, dialects, reversed reads & reused assurance digest."""
    from types import SimpleNamespace
    from app.tally.tse import assurance as tse_assurance
    from app.tally.tse.executor_v2 import PlanExecutor
    from app.tally.v2_contracts import RuleLayer

    db = tmp_path / "two_fact_rules.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE f_a (d DATE, eid TEXT, amt INTEGER, wm TEXT)")
    con.execute("CREATE TABLE f_b (d DATE, eid TEXT, amt INTEGER, wm TEXT)")
    con.execute("INSERT INTO f_a VALUES ('2026-01-01', 'a1', 60, '2026-02-01T00:00:00Z')")
    con.execute("INSERT INTO f_b VALUES ('2026-01-01', 'b1', 40, '2026-02-01T00:00:00Z')")
    con.commit()
    con.close()

    g = DefinitionGraph(
        lifecycle="published", object_id="two_fact", name="双事实", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "eid": GlossaryTerm(term_id="eid", display_name="编号", kind="identity", value_kind="identity"),
            "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number", unit="CNY"),
        }),
        facts={
            "fa": FactSpec(fact_id="fa", label="事实A", grain_terms=["eid"], day_term="day"),
            "fb": FactSpec(fact_id="fb", label="事实B", grain_terms=["eid"], day_term="day"),
        },
        operands={
            "oa": OperandSpec(operand_id="oa", label="A金额", fact_id="fa", op="sum", measure_term="amt", unit="CNY"),
            "ob": OperandSpec(operand_id="ob", label="B金额", fact_id="fb", op="sum", measure_term="amt", unit="CNY"),
        },
        formulas={"tot": FormulaNode(node_id="tot", label="合计", op="add", inputs=["oa", "ob"], unit="CNY")},
        output="tot",
        rule_layers=[RuleLayer(
            layer_id="r_pos", target_scope="oa", provenance_ref="doc_r_pos",
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["0"])),
        )],
        assurance=AssurancePolicy(batch_controls=[
            BatchControlRef(source_id="src1", fact_id="fa", table="f_a", watermark_column="wm"),
            BatchControlRef(source_id="src1", fact_id="fb", table="f_b", watermark_column="wm"),
        ]),
        binding=PhysicalBindingV2(facts={
            "fa": FactBindingV2(fact_id="fa", source_id="src1", table="f_a", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"}),
            "fb": FactBindingV2(fact_id="fb", source_id="src1", table="f_b", day_column="d", term_columns={"day": "d", "eid": "eid", "amt": "amt"}),
        }),
    )
    child = ReleaseWrapperV2(release_id="rel_two", space_id="workspace", version=1, definition=g, fingerprint=digest(g.wire()))
    pg = DefinitionGraph(
        lifecycle="published", object_id="two_p", name="双事实组合", owner="owner", unit="CNY",
        glossary=BusinessGlossary(terms={}), facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=child.release_id, object_id="two_fact", version=1, fingerprint=child.fingerprint))},
        output="c", binding=PhysicalBindingV2(),
    )
    parent = ReleaseWrapperV2(release_id="rel_two_p", space_id="workspace", version=1, definition=pg, fingerprint=digest(pg.wire()))
    dag = MetricDagBundle(
        parent_release=parent, resolved_releases={child.release_id: child},
        topological_releases=[child.release_id],
        dependency_digest=_metric_dag_digest(parent, {child.release_id: child}, [child.release_id]),
    )
    period = Period(start="2026-01-01", end="2026-01-02")
    req = ExecutionRequestV2(release_id=child.release_id, purpose="explore", period=period, requested_assurance="L2")
    src = SimpleNamespace(
        id="src1", name="s1", kind="sqlite", enabled=True, readonly=True, origin="manual",
        options={}, host=None, port=None, username=None, password=None, database=str(db), schema_cache=None,
    )
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    exe = PlanExecutor({"src1": src}, principal=principal)
    logical = exe.build_logical_plan(child.definition, req, release_fingerprint=child.fingerprint)
    physical = exe.compile_physical_plan(
        child.definition, logical, dialect="sqlite", source_pins=exe.source_pins,
        actor_domain=exe.actor_domain, force_reference_engine=True,
    )
    real_child = await exe.execute(child.definition, physical)
    tse_assurance.verify_replay_proofs(child.definition, req, real_child, side="target", release_fingerprint=child.fingerprint)

    wm_utc = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    live_pins = real_child.replay_material["source_pins"]
    dep = MetricDependencyPin(
        release_id=child.release_id, object_id="two_fact", version=1,
        release_fingerprint=child.fingerprint, graph_fingerprint=digest(child.definition.wire()),
        referenced_nodes=[f"{parent.release_id}:c"], unit="CNY", achieved_level="L2",
        source_pins=live_pins, latest_closed_watermark=wm_utc, parent_total=real_child.parent_total,
    )
    closure = CommonWatermarkClosure(
        parent_release_id=parent.release_id, parent_fingerprint=parent.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep],
        common_watermark=wm_utc, minimum_achieved_level="L2",
    )
    parent_res = ExecutionResultV2(
        plan_id="p" * 32, parent_total="100",
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": parent.release_id, "release_fingerprint": parent.fingerprint,
            "graph_fingerprint": digest(parent.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": live_pins,
        },
    )
    # 0. Genuine two-fact rule-scheduled TSE receipt MUST pass!
    ok = CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: real_child}, watermark_closure=closure)
    assert ok.parent_result.parent_total == "100"

    def _reseal(mat_updates: dict, fp_updates: dict | None = None) -> ExecutionResultV2:
        rec = real_child.assurance
        if fp_updates:
            fps = {k: (v.model_copy(update=fp_updates[k]) if k in fp_updates else v) for k, v in rec.fact_proofs.items()}
            rec = rec.model_copy(update={"fact_proofs": fps})
        mat = {**real_child.replay_material, **mat_updates, "fact_proofs": rec.wire()["fact_proofs"]}
        mat.pop("proof_digest", None)
        mat["proof_digest"] = digest([real_child.plan_id, mat, rec.wire()])
        return real_child.model_copy(update={"assurance": rec, "replay_material": mat})

    # 1. Null schedule with recomputed digest MUST fail!
    null_dig = digest(None)
    bad_agg_id = "aggregate_0." + digest([{"oa": null_dig}, None])
    bad_null_sched = _reseal(
        {
            "rule_schedules": {"fa": {"oa": None}, "fb": {}},
            "rule_schedule_digests": {"fa": {"oa": null_dig}, "fb": {}},
            "decision": {
                **real_child.replay_material["decision"],
                "local_node_ids": sorted([bad_agg_id, "aggregate_1", "align", "assurance", "formula"]),
            },
        },
        {"fa": {"rule_schedule_digests": {"oa": null_dig}}},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_null_sched}, watermark_closure=closure)

    # 2. Reordered pushed_node_ids MUST fail!
    bad_pushed = _reseal({"decision": {**real_child.replay_material["decision"], "pushed_node_ids": ["scan_1", "scan_0"]}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_pushed}, watermark_closure=closure)

    # 3. Mutated local_node_ids MUST fail!
    bad_local = _reseal({"decision": {**real_child.replay_material["decision"], "local_node_ids": ["aggregate_99", "align", "assurance", "formula"]}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_local}, watermark_closure=closure)

    # 4. Mismatched source_dialects vs decision.dialect MUST fail!
    bad_dial = _reseal({"decision": {**real_child.replay_material["decision"], "dialect": "postgres"}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_dial}, watermark_closure=closure)

    # 5. Reversed global fact read order (fb before fa) MUST fail!
    qs = list(real_child.replay_material["queries"])
    qs_rev = [q for q in qs if q["fact_id"] == "fb"] + [q for q in qs if q["fact_id"] == "fa"]
    bad_order = _reseal({"queries": qs_rev, "statement_digests": [q["statement_digest"] for q in qs_rev]})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_order}, watermark_closure=closure)

    # 6. Reused assurance statement_digest within one fact MUST fail!
    qs_dup = [dict(q) for q in qs]
    fa_assure_idxs = [i for i, q in enumerate(qs_dup) if q["fact_id"] == "fa" and q["nodes"] == ["assurance"]]
    assert len(fa_assure_idxs) == 2
    qs_dup[fa_assure_idxs[1]]["statement_digest"] = qs_dup[fa_assure_idxs[0]]["statement_digest"]
    bad_reuse = _reseal(
        {"queries": qs_dup, "statement_digests": [q["statement_digest"] for q in qs_dup]},
        {"fa": {"statement_digests": [qs_dup[fa_assure_idxs[0]]["statement_digest"]] * 2}},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_reuse}, watermark_closure=closure)

    # 7. Substituted amt>30 schedule attached to amt>0 receipt MUST fail (R1 395d0c9a P0 #1)!
    from app.tally.tsm.rules import compile_schedule
    g_30 = g.model_copy(update={
        "rule_layers": [RuleLayer(
            layer_id="r_pos", target_scope="oa", provenance_ref="doc_r_pos",
            predicate=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["30"])),
        )]
    })
    sched_30_wire = compile_schedule(g_30, period, fact_id="fa", target_scope="oa").wire()
    dig_30 = digest(sched_30_wire)
    agg_30 = "aggregate_0." + digest([{"oa": dig_30}, None])
    bad_sub = _reseal(
        {
            "rule_schedules": {"fa": {"oa": sched_30_wire}, "fb": {}},
            "rule_schedule_digests": {"fa": {"oa": dig_30}, "fb": {}},
            "decision": {
                **real_child.replay_material["decision"],
                "local_node_ids": sorted([agg_30, "aggregate_1", "align", "assurance", "formula"]),
            },
        },
        {"fa": {"rule_schedule_digests": {"oa": dig_30}}},
    )
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_sub}, watermark_closure=closure)

    # 8. Extra ghost key / missing fb key in rule_schedules MUST fail!
    bad_ghost = _reseal({"rule_schedules": {**real_child.replay_material["rule_schedules"], "ghost": {}}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_ghost}, watermark_closure=closure)

    # 9. Cross-fact scan_1 copying scan_0 or fa assurance digest + 1-char scan digest MUST fail!
    qs_x = [dict(q) for q in qs]
    scan0_sd = next(q["statement_digest"] for q in qs_x if q["nodes"] == ["scan_0"])
    scan1_idx = next(i for i, q in enumerate(qs_x) if q["nodes"] == ["scan_1"])
    qs_x[scan1_idx]["statement_digest"] = scan0_sd
    bad_xscan = _reseal({"queries": qs_x, "statement_digests": [q["statement_digest"] for q in qs_x]})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_xscan}, watermark_closure=closure)

    qs_short = [dict(q) for q in qs]
    qs_short[scan1_idx]["statement_digest"] = "x"
    bad_short = _reseal({"queries": qs_short, "statement_digests": [q["statement_digest"] for q in qs_short]})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_short}, watermark_closure=closure)

    # 10. Noncanonical decision (padded node id, exact_bounded, reference relabeled hybrid) MUST fail!
    bad_pad = _reseal({"decision": {**real_child.replay_material["decision"], "pushed_node_ids": [" scan_0 ", "scan_1"]}})
    with pytest.raises(ValidationError, match="线格式非规范"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_pad}, watermark_closure=closure)
    bad_rlm = _reseal({"decision": {**real_child.replay_material["decision"], "row_limit_mode": "exact_bounded"}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_rlm}, watermark_closure=closure)
    bad_hyb = _reseal({"decision": {**real_child.replay_material["decision"], "engine": "hybrid_streaming"}})
    with pytest.raises(ValidationError, match="replay_proof"):
        CompositeExecutionResultV3(dag=dag, parent_result=parent_res, child_results={child.release_id: bad_hyb}, watermark_closure=closure)

    # 11. Same-column watermark controls with 0m & 5m lags MUST PASS genuinely, while reusing first digest MUST FAIL!
    g_2wm = g.model_copy(update={
        "assurance": AssurancePolicy(batch_controls=[
            BatchControlRef(source_id="src1", fact_id="fa", table="f_a", watermark_column="wm", max_lateness_minutes=0),
            BatchControlRef(source_id="src1", fact_id="fa", table="f_a", watermark_column="wm", max_lateness_minutes=5),
            BatchControlRef(source_id="src1", fact_id="fb", table="f_b", watermark_column="wm", max_lateness_minutes=0),
        ])
    })
    child_2wm = ReleaseWrapperV2(release_id="rel_two_2wm", space_id="workspace", version=1, definition=g_2wm, fingerprint=digest(g_2wm.wire()))
    pg_2wm = pg.model_copy(update={
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=child_2wm.release_id, object_id="two_fact", version=1, fingerprint=child_2wm.fingerprint))}
    })
    parent_2wm = ReleaseWrapperV2(release_id="rel_two_2wm_p", space_id="workspace", version=1, definition=pg_2wm, fingerprint=digest(pg_2wm.wire()))
    dag_2wm = MetricDagBundle(
        parent_release=parent_2wm, resolved_releases={child_2wm.release_id: child_2wm},
        topological_releases=[child_2wm.release_id],
        dependency_digest=_metric_dag_digest(parent_2wm, {child_2wm.release_id: child_2wm}, [child_2wm.release_id]),
    )
    req_2wm = ExecutionRequestV2(release_id=child_2wm.release_id, purpose="explore", period=period, requested_assurance="L2")
    log_2wm = exe.build_logical_plan(child_2wm.definition, req_2wm, release_fingerprint=child_2wm.fingerprint)
    for force_ref in (False, True):
        phys_2wm = exe.compile_physical_plan(
            child_2wm.definition, log_2wm, dialect="sqlite", source_pins=exe.source_pins,
            actor_domain=exe.actor_domain, force_reference_engine=force_ref,
        )
        res_2wm = await exe.execute(child_2wm.definition, phys_2wm)
        tse_assurance.verify_replay_proofs(child_2wm.definition, req_2wm, res_2wm, side="target", release_fingerprint=child_2wm.fingerprint)
        dep_2wm = MetricDependencyPin(
            release_id=child_2wm.release_id, object_id="two_fact", version=1,
            release_fingerprint=child_2wm.fingerprint, graph_fingerprint=digest(child_2wm.definition.wire()),
            referenced_nodes=[f"{parent_2wm.release_id}:c"], unit="CNY", achieved_level="L2",
            source_pins=res_2wm.replay_material["source_pins"], latest_closed_watermark=wm_utc, parent_total=res_2wm.parent_total,
        )
        cl_2wm = CommonWatermarkClosure(
            parent_release_id=parent_2wm.release_id, parent_fingerprint=parent_2wm.fingerprint, period=period,
            calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_2wm],
            common_watermark=wm_utc, minimum_achieved_level="L2",
        )
        pr_2wm = parent_res.model_copy(update={
            "replay_material": {
                **parent_res.replay_material,
                "release_id": parent_2wm.release_id, "release_fingerprint": parent_2wm.fingerprint,
                "graph_fingerprint": digest(parent_2wm.definition.wire()),
            }
        })
        assert CompositeExecutionResultV3(dag=dag_2wm, parent_result=pr_2wm, child_results={child_2wm.release_id: res_2wm}, watermark_closure=cl_2wm).parent_result.parent_total == "100"
        if force_ref:
            qs_wm = [dict(q) for q in res_2wm.replay_material["queries"]]
            fa_a = [i for i, q in enumerate(qs_wm) if q["fact_id"] == "fa" and q["nodes"] == ["assurance"]]
            assert len(fa_a) == 3  # daily + 0m wm + 5m wm
            qs_wm[fa_a[2]]["statement_digest"] = qs_wm[fa_a[1]]["statement_digest"]
            fp_fa = res_2wm.assurance.fact_proofs["fa"].model_copy(update={
                "statement_digests": [qs_wm[i]["statement_digest"] for i in fa_a]
            })
            rec_wm = res_2wm.assurance.model_copy(update={"fact_proofs": {**res_2wm.assurance.fact_proofs, "fa": fp_fa}})
            mat_wm = {**res_2wm.replay_material, "queries": qs_wm, "statement_digests": [q["statement_digest"] for q in qs_wm], "fact_proofs": rec_wm.wire()["fact_proofs"]}
            mat_wm.pop("proof_digest", None)
            mat_wm["proof_digest"] = digest([res_2wm.plan_id, mat_wm, rec_wm.wire()])
            bad_2wm = res_2wm.model_copy(update={"assurance": rec_wm, "replay_material": mat_wm})
            with pytest.raises(ValidationError, match="replay_proof"):
                CompositeExecutionResultV3(dag=dag_2wm, parent_result=pr_2wm, child_results={child_2wm.release_id: bad_2wm}, watermark_closure=cl_2wm)

    # 12. Draft L1 fact-backed child with cleared fact_proofs & dropped proof_digest MUST fail (R1 395d0c9a P1)!
    g_l1 = g.model_copy(update={"lifecycle": "draft_explore"})
    child_l1 = ReleaseWrapperV2(release_id="rel_two_l1", space_id="workspace", version=1, definition=g_l1, fingerprint=digest(g_l1.wire()))
    pg_l1 = pg.model_copy(update={
        "lifecycle": "draft_explore",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=child_l1.release_id, object_id="two_fact", version=1, fingerprint=child_l1.fingerprint))},
    })
    parent_l1 = ReleaseWrapperV2(release_id="rel_two_l1_p", space_id="workspace", version=1, definition=pg_l1, fingerprint=digest(pg_l1.wire()))
    dag_l1 = MetricDagBundle(
        parent_release=parent_l1, resolved_releases={child_l1.release_id: child_l1},
        topological_releases=[child_l1.release_id],
        dependency_digest=_metric_dag_digest(parent_l1, {child_l1.release_id: child_l1}, [child_l1.release_id]),
    )
    dep_l1 = MetricDependencyPin(
        release_id=child_l1.release_id, object_id="two_fact", version=1,
        release_fingerprint=child_l1.fingerprint, graph_fingerprint=digest(child_l1.definition.wire()),
        referenced_nodes=[f"{parent_l1.release_id}:c"], unit="CNY", achieved_level="L1",
        source_pins=live_pins, latest_closed_watermark=None, parent_total="100",
    )
    cl_l1 = CommonWatermarkClosure(
        parent_release_id=parent_l1.release_id, parent_fingerprint=parent_l1.fingerprint, period=period,
        calendar=Calendar(zone="Asia/Shanghai"), dependencies=[dep_l1],
        common_watermark=None, minimum_achieved_level="L1", incomplete_watermarks=[child_l1.release_id],
    )
    stripped_l1 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="100", parent_operands={"oa": "60", "ob": "40"},
        assurance=AssuranceReceipt(requested_level="L1", achieved_level="L1", trust_label="L1 ok"),
        replay_material={
            "release_id": child_l1.release_id, "release_fingerprint": child_l1.fingerprint,
            "graph_fingerprint": digest(child_l1.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None, "source_pins": live_pins,
        },
    )
    pr_l1 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="100",
        assurance=AssuranceReceipt(requested_level="L1", achieved_level="L1", trust_label="L1 ok"),
        replay_material={
            "release_id": parent_l1.release_id, "release_fingerprint": parent_l1.fingerprint,
            "graph_fingerprint": digest(parent_l1.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None, "source_pins": live_pins,
        },
    )
    with pytest.raises(ValidationError, match="逐事实 fact_proofs"):
        CompositeExecutionResultV3(dag=dag_l1, parent_result=pr_l1, child_results={child_l1.release_id: stripped_l1}, watermark_closure=cl_l1)

    # Genuine TSE L1 draft_explore execution WITH complete proofs MUST PASS!
    req_l1 = ExecutionRequestV2(release_id=child_l1.release_id, purpose="explore", period=period, requested_assurance="L1")
    log_l1 = exe.build_logical_plan(child_l1.definition, req_l1, release_fingerprint=child_l1.fingerprint)
    phys_l1 = exe.compile_physical_plan(
        child_l1.definition, log_l1, dialect="sqlite", source_pins=exe.source_pins, actor_domain=exe.actor_domain,
    )
    real_l1 = await exe.execute(child_l1.definition, phys_l1)
    tse_assurance.verify_replay_proofs(child_l1.definition, req_l1, real_l1, side="target", release_fingerprint=child_l1.fingerprint)
    assert CompositeExecutionResultV3(dag=dag_l1, parent_result=pr_l1, child_results={child_l1.release_id: real_l1}, watermark_closure=cl_l1).parent_result.assurance.achieved_level == "L1"


async def test_phase3_hybrid_root_closure_and_complex_grouped_reconciliation(tmp_path):
    """Phase 3.0.26: whole-DAG hybrid root watermarks/assurance and grouped min/max/avg/latest/distinct reconciliation."""
    from types import SimpleNamespace
    from app.tally.tse import executor_v2

    db = tmp_path / "p3_026.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE f_child (d DATE, eid TEXT, val NUMERIC, wm TEXT)")
    con.execute("CREATE TABLE f_local (d DATE, eid TEXT, val NUMERIC, wm TEXT)")
    con.execute("CREATE TABLE ctrl_local (d DATE, cnt INTEGER)")
    con.executemany(
        "INSERT INTO f_child VALUES (?,?,?,?)",
        [
            ("2026-01-01", "a1", 10, "2026-01-03 09:00:00"),
            ("2026-01-02", "a1", 20, "2026-01-03 09:00:00"),
            ("2026-01-01", "a2", 30, "2026-01-03 09:00:00"),
            ("2026-01-02", "a2", 40, "2026-01-03 09:00:00"),
        ],
    )
    # Local watermark is 2026-01-02 22:30:00 UTC (2026-01-03 06:30:00+08) — strictly earlier than child 2026-01-03 01:00:00 UTC!
    con.executemany(
        "INSERT INTO f_local VALUES (?,?,?,?)",
        [
            ("2026-01-01", "a1", 5, "2026-01-03 06:30:00"),
            ("2026-01-02", "a1", 15, "2026-01-03 06:30:00"),
            ("2026-01-01", "a2", 25, "2026-01-03 06:30:00"),
            ("2026-01-02", "a2", 35, "2026-01-03 06:30:00"),
        ],
    )
    con.executemany("INSERT INTO ctrl_local VALUES (?,?)", [("2026-01-01", 2), ("2026-01-02", 2)])
    con.commit()
    con.close()

    src = SimpleNamespace(
        id="src1", name="s1", kind="sqlite", enabled=True, readonly=True, origin="manual",
        options={}, host=None, port=None, username=None, password=None, database=str(db), schema_cache=None,
    )
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    exe = executor_v2.PlanExecutor({"src1": src}, principal=principal)
    cal = Calendar(zone="Asia/Shanghai")
    period = Period(start="2026-01-01", end="2026-01-03")
    wm_child = datetime(2026, 1, 3, 1, 0, 0, tzinfo=UTC)
    wm_local = datetime(2026, 1, 2, 22, 30, 0, tzinfo=UTC)

    glossary = BusinessGlossary(terms={
        "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
        "eid": GlossaryTerm(term_id="eid", display_name="主体", kind="dimension", value_kind="code"),
        "val": GlossaryTerm(term_id="val", display_name="值", kind="measure", value_kind="number", unit="CNY"),
    })
    g_child = DefinitionGraph(
        lifecycle="published", object_id="c_sum", name="子指标", owner="o", unit="CNY",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={"oc": OperandSpec(operand_id="oc", label="子值", fact_id="fc", op="sum", measure_term="val", unit="CNY")},
        formulas={},
        output="oc",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_child", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_child", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_child = ReleaseWrapperV2(release_id="rel_c", space_id="workspace", version=1, definition=g_child, fingerprint=digest(g_child.wire()))
    res_child = await exe.run(g_child, ExecutionRequestV2(release_id=rel_child.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=rel_child.fingerprint)

    # 1. Hybrid root with EARLIER local watermark (22:30Z vs child 01:00Z): common_watermark MUST be 22:30Z!
    g_hyb_early = DefinitionGraph(
        lifecycle="published", object_id="hyb_early", name="早水位混合", owner="o", unit="CNY",
        glossary=glossary,
        facts={"fl": FactSpec(fact_id="fl", label="局部事实", day_term="day", grain_terms=["eid"])},
        operands={"ol": OperandSpec(operand_id="ol", label="局部值", fact_id="fl", op="sum", measure_term="val", unit="CNY")},
        formulas={
            "c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_child.release_id, object_id="c_sum", version=1, fingerprint=rel_child.fingerprint)),
            "out": FormulaNode(node_id="out", label="总计", op="add", inputs=["ol", "c"], unit="CNY"),
        },
        output="out",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fl", table="f_local", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fl": FactBindingV2(fact_id="fl", source_id="src1", table="f_local", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_hyb_early = ReleaseWrapperV2(release_id="rel_hyb_early", space_id="workspace", version=1, definition=g_hyb_early, fingerprint=digest(g_hyb_early.wire()))
    dag_early = MetricDagBundle(parent_release=rel_hyb_early, resolved_releases={rel_child.release_id: rel_child}, topological_releases=[rel_child.release_id], dependency_digest=_metric_dag_digest(rel_hyb_early, {rel_child.release_id: rel_child}, [rel_child.release_id]))
    loc_early_g = local_fact_subgraph(g_hyb_early)
    loc_early_res = await exe.run(loc_early_g, ExecutionRequestV2(release_id=rel_hyb_early.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=digest(loc_early_g.wire()))
    pr_early = ExecutionResultV2(
        plan_id=loc_early_res.plan_id, parent_total="180", parent_operands=loc_early_res.parent_operands,
        assurance=loc_early_res.assurance,
        replay_material={
            "release_id": rel_hyb_early.release_id, "release_fingerprint": rel_hyb_early.fingerprint,
            "graph_fingerprint": digest(g_hyb_early.wire()), "period": period.wire(),
            "actor_domain": loc_early_res.replay_material["actor_domain"], "groups": [],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": loc_early_res.replay_material["source_pins"],
        },
    )
    dep_c = MetricDependencyPin(
        release_id=rel_child.release_id, object_id="c_sum", version=1,
        release_fingerprint=rel_child.fingerprint, graph_fingerprint=digest(g_child.wire()),
        referenced_nodes=[f"{rel_hyb_early.release_id}:c"], unit="CNY", achieved_level="L2",
        source_pins=res_child.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="100",
    )
    cl_early = CommonWatermarkClosure(
        parent_release_id=rel_hyb_early.release_id, parent_fingerprint=rel_hyb_early.fingerprint, period=period, calendar=cal,
        dependencies=[dep_c], parent_has_local_facts=True, parent_local_watermark=wm_local,
        parent_local_achieved_level="L2", common_watermark=wm_local, minimum_achieved_level="L2",
    )
    assert CompositeExecutionResultV3(
        dag=dag_early, parent_result=pr_early, child_results={rel_child.release_id: res_child},
        watermark_closure=cl_early, hybrid_local_results={rel_hyb_early.release_id: loc_early_res},
    ).watermark_closure.common_watermark == wm_local
    # Omitting parent_has_local_facts (claiming child 01:00Z) MUST FAIL!
    cl_omit_local = CommonWatermarkClosure(
        parent_release_id=rel_hyb_early.release_id, parent_fingerprint=rel_hyb_early.fingerprint, period=period, calendar=cal,
        dependencies=[dep_c], common_watermark=wm_child, minimum_achieved_level="L2",
    )
    with pytest.raises(ValidationError, match="parent_has_local_facts"):
        CompositeExecutionResultV3(
            dag=dag_early, parent_result=pr_early, child_results={rel_child.release_id: res_child},
            watermark_closure=cl_omit_local, hybrid_local_results={rel_hyb_early.release_id: loc_early_res},
        )
    # Claiming child 01:00Z as parent_local_watermark MUST FAIL!
    cl_bad_local = cl_early.model_copy(update={"parent_local_watermark": wm_child, "common_watermark": wm_child})
    with pytest.raises(ValidationError, match="闭合水位"):
        CompositeExecutionResultV3(
            dag=dag_early, parent_result=pr_early, child_results={rel_child.release_id: res_child},
            watermark_closure=cl_bad_local, hybrid_local_results={rel_hyb_early.release_id: loc_early_res},
        )

    # 2. Hybrid root with ABSENT local watermark (dated count only) + closed child: common_watermark MUST be None and incomplete_watermarks=[parent]!
    g_hyb_nowm = g_hyb_early.model_copy(update={
        "object_id": "hyb_nowm",
        "assurance": AssurancePolicy(batch_controls=[
            BatchControlRef(source_id="src1", fact_id="fl", control_table="ctrl_local", control_day_column="d", control_count_column="cnt")
        ]),
    })
    rel_hyb_nowm = ReleaseWrapperV2(release_id="rel_hyb_nowm", space_id="workspace", version=1, definition=g_hyb_nowm, fingerprint=digest(g_hyb_nowm.wire()))
    dag_nowm = MetricDagBundle(parent_release=rel_hyb_nowm, resolved_releases={rel_child.release_id: rel_child}, topological_releases=[rel_child.release_id], dependency_digest=_metric_dag_digest(rel_hyb_nowm, {rel_child.release_id: rel_child}, [rel_child.release_id]))
    loc_nowm_g = local_fact_subgraph(g_hyb_nowm)
    loc_nowm_res = await exe.run(loc_nowm_g, ExecutionRequestV2(release_id=rel_hyb_nowm.release_id, purpose="explore", period=period, requested_assurance="L2"), release_fingerprint=digest(loc_nowm_g.wire()))
    pr_nowm = pr_early.model_copy(update={
        "plan_id": loc_nowm_res.plan_id, "assurance": loc_nowm_res.assurance,
        "replay_material": {**pr_early.replay_material, "release_id": rel_hyb_nowm.release_id, "release_fingerprint": rel_hyb_nowm.fingerprint, "graph_fingerprint": digest(g_hyb_nowm.wire())},
    })
    dep_c_nowm = dep_c.model_copy(update={"referenced_nodes": [f"{rel_hyb_nowm.release_id}:c"]})
    cl_nowm = CommonWatermarkClosure(
        parent_release_id=rel_hyb_nowm.release_id, parent_fingerprint=rel_hyb_nowm.fingerprint, period=period, calendar=cal,
        dependencies=[dep_c_nowm], parent_has_local_facts=True, parent_local_watermark=None,
        parent_local_achieved_level="L2", common_watermark=None, minimum_achieved_level="L2",
        incomplete_watermarks=[rel_hyb_nowm.release_id],
    )
    ok_nowm = CompositeExecutionResultV3(
        dag=dag_nowm, parent_result=pr_nowm, child_results={rel_child.release_id: res_child},
        watermark_closure=cl_nowm, hybrid_local_results={rel_hyb_nowm.release_id: loc_nowm_res},
    )
    assert ok_nowm.watermark_closure.common_watermark is None
    assert ok_nowm.watermark_closure.incomplete_watermarks == [rel_hyb_nowm.release_id]

    # 3. Grouped complex aggregates (min, max, avg, latest, distinct): genuine passes, forged 999 parent MUST FAIL!
    for op_kind, unit_lbl, expected_val in (
        ("min", "CNY", "10"),
        ("max", "CNY", "40"),
        ("avg", "CNY", "25"),
        ("latest", "CNY", "40"),  # Wait: two rows on 2026-01-02 have distinct vals 20 & 40 -> use single-row-on-latest-day below!
        ("distinct", "", "4"),
    ):
        if op_kind == "latest":
            continue
        g_op = DefinitionGraph(
            lifecycle="published", object_id=f"c_{op_kind}", name=f"子{op_kind}", owner="o", unit=unit_lbl,
            glossary=glossary,
            facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
            operands={"oc": OperandSpec(operand_id="oc", label="量", fact_id="fc", op=op_kind, measure_term="val", unit=unit_lbl)},
            formulas={},
            output="oc",
            assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_child", watermark_column="wm")]),
            binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_child", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
        )
        rel_op = ReleaseWrapperV2(release_id=f"rel_{op_kind}", space_id="workspace", version=1, definition=g_op, fingerprint=digest(g_op.wire()))
        pg_op = DefinitionGraph(
            lifecycle="published", object_id=f"p_{op_kind}", name=f"父{op_kind}", owner="o", unit=unit_lbl,
            glossary=glossary, facts={}, operands={},
            formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_op.release_id, object_id=g_op.object_id, version=1, fingerprint=rel_op.fingerprint))},
            output="c", binding=PhysicalBindingV2(calendar=cal),
        )
        rel_p_op = ReleaseWrapperV2(release_id=f"rel_p_{op_kind}", space_id="workspace", version=1, definition=pg_op, fingerprint=digest(pg_op.wire()))
        dag_op = MetricDagBundle(parent_release=rel_p_op, resolved_releases={rel_op.release_id: rel_op}, topological_releases=[rel_op.release_id], dependency_digest=_metric_dag_digest(rel_p_op, {rel_op.release_id: rel_op}, [rel_op.release_id]))
        res_op = await exe.run(g_op, ExecutionRequestV2(release_id=rel_op.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"), release_fingerprint=rel_op.fingerprint)
        assert res_op.parent_total == expected_val
        p_parts = [{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_op.full_partitions]
        pr_op = ExecutionResultV2(
            plan_id="p" * 32, parent_total=expected_val, full_partitions=p_parts,
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
            replay_material={
                "release_id": rel_p_op.release_id, "release_fingerprint": rel_p_op.fingerprint,
                "graph_fingerprint": digest(pg_op.wire()), "period": period.wire(),
                "actor_domain": res_op.replay_material["actor_domain"], "groups": ["eid"],
                "side": "target", "purpose": "explore", "scope_filters": None,
                "source_pins": res_op.replay_material["source_pins"], "metric_ref_values": {"c": expected_val},
            },
        )
        dep_op = MetricDependencyPin(
            release_id=rel_op.release_id, object_id=g_op.object_id, version=1,
            release_fingerprint=rel_op.fingerprint, graph_fingerprint=digest(g_op.wire()),
            referenced_nodes=[f"{rel_p_op.release_id}:c"], unit=unit_lbl, achieved_level="L2",
            source_pins=res_op.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total=expected_val,
        )
        cl_op = CommonWatermarkClosure(
            parent_release_id=rel_p_op.release_id, parent_fingerprint=rel_p_op.fingerprint, period=period, calendar=cal,
            dependencies=[dep_op], common_watermark=wm_child, minimum_achieved_level="L2",
        )
        assert CompositeExecutionResultV3(dag=dag_op, parent_result=pr_op, child_results={rel_op.release_id: res_op}, watermark_closure=cl_op).parent_result.parent_total == expected_val
        # Forging child parent_operands/parent_total=999 with unchanged proof & partitions MUST FAIL!
        bad_child = res_op.model_copy(update={"parent_total": "999", "parent_operands": {"oc": "999"}})
        bad_pr = pr_op.model_copy(update={"parent_total": "999", "replay_material": {**pr_op.replay_material, "metric_ref_values": {"c": "999"}}})
        bad_cl = cl_op.model_copy(update={"dependencies": [dep_op.model_copy(update={"parent_total": "999"})]})
        with pytest.raises(ValidationError):
            CompositeExecutionResultV3(dag=dag_op, parent_result=bad_pr, child_results={rel_op.release_id: bad_child}, watermark_closure=bad_cl)

    # 4. Exact reduction_states verification for avg (weighted sum) and latest (max timestamp):
    #    a1 avg=15 (q=2,v=2), a2 avg=35 (q=2,v=2) -> weighted parent MUST be 25 (tampering to 20 inside [15,35] fails with reduction_states)!
    g_avg = DefinitionGraph(
        lifecycle="published", object_id="c_avg_rs", name="子均值", owner="o", unit="CNY",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={"oc": OperandSpec(operand_id="oc", label="量", fact_id="fc", op="avg", measure_term="val", unit="CNY")},
        formulas={},
        output="oc",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_child", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_child", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_avg = ReleaseWrapperV2(release_id="rel_avg_rs", space_id="workspace", version=1, definition=g_avg, fingerprint=digest(g_avg.wire()))
    pg_avg = DefinitionGraph(
        lifecycle="published", object_id="p_avg_rs", name="父均值", owner="o", unit="CNY",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_avg.release_id, object_id="c_avg_rs", version=1, fingerprint=rel_avg.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_avg = ReleaseWrapperV2(release_id="rel_p_avg_rs", space_id="workspace", version=1, definition=pg_avg, fingerprint=digest(pg_avg.wire()))
    dag_avg = MetricDagBundle(parent_release=rel_p_avg, resolved_releases={rel_avg.release_id: rel_avg}, topological_releases=[rel_avg.release_id], dependency_digest=_metric_dag_digest(rel_p_avg, {rel_avg.release_id: rel_avg}, [rel_avg.release_id]))
    res_avg = await exe.run(g_avg, ExecutionRequestV2(release_id=rel_avg.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"), release_fingerprint=rel_avg.fingerprint)
    mat_rs = {
        **res_avg.replay_material,
        "reduction_states": {"oc": {"parent": {"qualified": 4, "valid": 4}, "groups": [{"qualified": 2, "valid": 2}, {"qualified": 2, "valid": 2}]}},
    }
    mat_rs.pop("proof_digest", None)
    mat_rs["proof_digest"] = digest([res_avg.plan_id, mat_rs, res_avg.assurance.wire()])
    res_avg_rs = res_avg.model_copy(update={"replay_material": mat_rs})
    p_parts_avg = [{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_avg.full_partitions]
    pr_avg_20 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="20", full_partitions=p_parts_avg,
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_avg.release_id, "release_fingerprint": rel_p_avg.fingerprint,
            "graph_fingerprint": digest(pg_avg.wire()), "period": period.wire(),
            "actor_domain": res_avg.replay_material["actor_domain"], "groups": ["eid"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_avg.replay_material["source_pins"], "metric_ref_values": {"c": "20"},
        },
    )
    dep_avg_20 = MetricDependencyPin(
        release_id=rel_avg.release_id, object_id="c_avg_rs", version=1,
        release_fingerprint=rel_avg.fingerprint, graph_fingerprint=digest(g_avg.wire()),
        referenced_nodes=[f"{rel_p_avg.release_id}:c"], unit="CNY", achieved_level="L2",
        source_pins=res_avg.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="20",
    )
    cl_avg_20 = CommonWatermarkClosure(
        parent_release_id=rel_p_avg.release_id, parent_fingerprint=rel_p_avg.fingerprint, period=period, calendar=cal,
        dependencies=[dep_avg_20], common_watermark=wm_child, minimum_achieved_level="L2",
    )
    bad_avg_20 = res_avg_rs.model_copy(update={"parent_total": "20", "parent_operands": {"oc": "20"}})
    with pytest.raises(ValidationError, match="加权汇总"):
        CompositeExecutionResultV3(dag=dag_avg, parent_result=pr_avg_20, child_results={rel_avg.release_id: bad_avg_20}, watermark_closure=cl_avg_20)

    # 5. Latest with reduction_states: unambiguous max-date value (a2 on 2026-01-03 = 50 vs a1 on 2026-01-02 = 20)!
    con2 = sqlite3.connect(db)
    con2.execute("CREATE TABLE f_latest (d DATE, eid TEXT, val NUMERIC, wm TEXT)")
    con2.executemany(
        "INSERT INTO f_latest VALUES (?,?,?,?)",
        [
            ("2026-01-01", "a1", 10, "2026-01-04 09:00:00"),
            ("2026-01-02", "a1", 20, "2026-01-04 09:00:00"),
            ("2026-01-01", "a2", 30, "2026-01-04 09:00:00"),
            ("2026-01-03", "a2", 50, "2026-01-04 09:00:00"),
        ],
    )
    con2.commit()
    con2.close()
    period_l = Period(start="2026-01-01", end="2026-01-04")
    wm_l = datetime(2026, 1, 4, 1, 0, 0, tzinfo=UTC)
    g_lat = DefinitionGraph(
        lifecycle="published", object_id="c_lat", name="子最新", owner="o", unit="CNY",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={"oc": OperandSpec(operand_id="oc", label="量", fact_id="fc", op="latest", measure_term="val", unit="CNY")},
        formulas={},
        output="oc",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_latest", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_latest", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_lat = ReleaseWrapperV2(release_id="rel_lat", space_id="workspace", version=1, definition=g_lat, fingerprint=digest(g_lat.wire()))
    pg_lat = DefinitionGraph(
        lifecycle="published", object_id="p_lat", name="父最新", owner="o", unit="CNY",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_lat.release_id, object_id="c_lat", version=1, fingerprint=rel_lat.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_lat = ReleaseWrapperV2(release_id="rel_p_lat", space_id="workspace", version=1, definition=pg_lat, fingerprint=digest(pg_lat.wire()))
    dag_lat = MetricDagBundle(parent_release=rel_p_lat, resolved_releases={rel_lat.release_id: rel_lat}, topological_releases=[rel_lat.release_id], dependency_digest=_metric_dag_digest(rel_p_lat, {rel_lat.release_id: rel_lat}, [rel_lat.release_id]))
    res_lat = await exe.run(g_lat, ExecutionRequestV2(release_id=rel_lat.release_id, purpose="explore", period=period_l, groups=["eid"], requested_assurance="L2"), release_fingerprint=rel_lat.fingerprint)
    assert res_lat.parent_total == "50"
    mat_lat_rs = {
        **res_lat.replay_material,
        "reduction_states": {
            "oc": {
                "parent": {"qualified": 4, "valid": 4, "at": "2026-01-03"},
                "groups": [
                    {"qualified": 2, "valid": 2, "at": "2026-01-02"},
                    {"qualified": 2, "valid": 2, "at": "2026-01-03"},
                ],
            }
        },
    }
    mat_lat_rs.pop("proof_digest", None)
    mat_lat_rs["proof_digest"] = digest([res_lat.plan_id, mat_lat_rs, res_lat.assurance.wire()])
    res_lat_rs = res_lat.model_copy(update={"replay_material": mat_lat_rs})
    p_parts_lat = [{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_lat.full_partitions]
    dep_lat = MetricDependencyPin(
        release_id=rel_lat.release_id, object_id="c_lat", version=1,
        release_fingerprint=rel_lat.fingerprint, graph_fingerprint=digest(g_lat.wire()),
        referenced_nodes=[f"{rel_p_lat.release_id}:c"], unit="CNY", achieved_level="L2",
        source_pins=res_lat.replay_material["source_pins"], latest_closed_watermark=wm_l, parent_total="50",
    )
    cl_lat = CommonWatermarkClosure(
        parent_release_id=rel_p_lat.release_id, parent_fingerprint=rel_p_lat.fingerprint, period=period_l, calendar=cal,
        dependencies=[dep_lat], common_watermark=wm_l, minimum_achieved_level="L2",
    )
    pr_lat = ExecutionResultV2(
        plan_id="p" * 32, parent_total="50", full_partitions=p_parts_lat,
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_lat.release_id, "release_fingerprint": rel_p_lat.fingerprint,
            "graph_fingerprint": digest(pg_lat.wire()), "period": period_l.wire(),
            "actor_domain": res_lat.replay_material["actor_domain"], "groups": ["eid"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_lat.replay_material["source_pins"], "metric_ref_values": {"c": "50"},
        },
    )
    assert CompositeExecutionResultV3(dag=dag_lat, parent_result=pr_lat, child_results={rel_lat.release_id: res_lat_rs}, watermark_closure=cl_lat).parent_result.parent_total == "50"
    # Swapping latest parent to older a1=20 MUST FAIL with reduction_states!
    bad_lat_20 = res_lat_rs.model_copy(update={"parent_total": "20", "parent_operands": {"oc": "20"}})
    pr_lat_20 = pr_lat.model_copy(update={"parent_total": "20", "replay_material": {**pr_lat.replay_material, "metric_ref_values": {"c": "20"}}})
    cl_lat_20 = cl_lat.model_copy(update={"dependencies": [dep_lat.model_copy(update={"parent_total": "20"})]})
    with pytest.raises(ValidationError, match="最新时点"):
        CompositeExecutionResultV3(dag=dag_lat, parent_result=pr_lat_20, child_results={rel_lat.release_id: bad_lat_20}, watermark_closure=cl_lat_20)
    # Tampering parent_total/parent_operands when parent_digest is sealed MUST FAIL!
    pd_val = digest([res_lat.parent_total, res_lat.parent_operands, res_lat.displayed_rows, res_lat.hidden_net])
    mat_pd = {**res_lat.replay_material, "parent_digest": pd_val}
    mat_pd.pop("proof_digest", None)
    mat_pd["proof_digest"] = digest([res_lat.plan_id, mat_pd, res_lat.assurance.wire()])
    res_lat_pd = res_lat.model_copy(update={"replay_material": mat_pd})
    assert CompositeExecutionResultV3(dag=dag_lat, parent_result=pr_lat, child_results={rel_lat.release_id: res_lat_pd}, watermark_closure=cl_lat).parent_result.parent_total == "50"
    bad_lat_pd = res_lat_pd.model_copy(update={"parent_total": "20", "parent_operands": {"oc": "20"}})
    with pytest.raises(ValidationError, match="parent_digest"):
        CompositeExecutionResultV3(dag=dag_lat, parent_result=pr_lat_20, child_results={rel_lat.release_id: bad_lat_pd}, watermark_closure=cl_lat_20)

    # 6. R1b Phase 3.0.27 regressions:
    # (a) latest grouped by day: swapping Jan 2 & Jan 3 latest.at (50 -> 20) MUST FAIL!
    con3 = sqlite3.connect(db)
    con3.execute("CREATE TABLE f_day_lat (d DATE, eid TEXT, val NUMERIC, wm TEXT)")
    con3.executemany(
        "INSERT INTO f_day_lat VALUES (?,?,?,?)",
        [
            ("2026-01-02", "a1", 20, "2026-01-04 09:00:00"),
            ("2026-01-03", "a2", 30, "2026-01-04 09:00:00"),
        ],
    )
    con3.execute("CREATE TABLE f_avg_cross (d DATE, eid TEXT, val NUMERIC, wm TEXT)")
    con3.executemany(
        "INSERT INTO f_avg_cross VALUES (?,?,?,?)",
        [
            ("2026-01-01", "a1", 10, "2026-01-03 09:00:00"),
            ("2026-01-02", "a1", 20, "2026-01-03 09:00:00"),
            ("2026-01-01", "a2", 40, "2026-01-03 09:00:00"),
            ("2026-01-02", "a2", None, "2026-01-03 09:00:00"),
        ],
    )
    con3.commit()
    con3.close()
    period_dl = Period(start="2026-01-02", end="2026-01-04")
    g_dl = DefinitionGraph(
        lifecycle="published", object_id="c_dl", name="日最新", owner="o", unit="CNY",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={"oc": OperandSpec(operand_id="oc", label="量", fact_id="fc", op="latest", measure_term="val", unit="CNY")},
        formulas={}, output="oc",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_day_lat", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_day_lat", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_dl = ReleaseWrapperV2(release_id="rel_dl", space_id="workspace", version=1, definition=g_dl, fingerprint=digest(g_dl.wire()))
    pg_dl = DefinitionGraph(
        lifecycle="published", object_id="p_dl", name="父日最新", owner="o", unit="CNY",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_dl.release_id, object_id="c_dl", version=1, fingerprint=rel_dl.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_dl = ReleaseWrapperV2(release_id="rel_p_dl", space_id="workspace", version=1, definition=pg_dl, fingerprint=digest(pg_dl.wire()))
    dag_dl = MetricDagBundle(parent_release=rel_p_dl, resolved_releases={rel_dl.release_id: rel_dl}, topological_releases=[rel_dl.release_id], dependency_digest=_metric_dag_digest(rel_p_dl, {rel_dl.release_id: rel_dl}, [rel_dl.release_id]))
    res_dl = await exe.run(g_dl, ExecutionRequestV2(release_id=rel_dl.release_id, purpose="explore", period=period_dl, groups=["day"], requested_assurance="L2"), release_fingerprint=rel_dl.fingerprint)
    mat_dl_swap = {
        **res_dl.replay_material,
        "reduction_states": {
            "oc": {
                "parent": {"qualified": 2, "valid": 2, "at": "2026-01-03"},
                "groups": [
                    {"qualified": 1, "valid": 1, "at": "2026-01-03"},
                    {"qualified": 1, "valid": 1, "at": "2026-01-02"},
                ],
            }
        },
    }
    mat_dl_swap.pop("proof_digest", None)
    mat_dl_swap["proof_digest"] = digest([res_dl.plan_id, mat_dl_swap, res_dl.assurance.wire()])
    bad_dl = res_dl.model_copy(update={"parent_total": "20", "parent_operands": {"oc": "20"}, "replay_material": mat_dl_swap})
    dep_dl = MetricDependencyPin(
        release_id=rel_dl.release_id, object_id="c_dl", version=1,
        release_fingerprint=rel_dl.fingerprint, graph_fingerprint=digest(g_dl.wire()),
        referenced_nodes=[f"{rel_p_dl.release_id}:c"], unit="CNY", achieved_level="L2",
        source_pins=res_dl.replay_material["source_pins"], latest_closed_watermark=wm_l, parent_total="20",
    )
    cl_dl = CommonWatermarkClosure(
        parent_release_id=rel_p_dl.release_id, parent_fingerprint=rel_p_dl.fingerprint, period=period_dl, calendar=cal,
        dependencies=[dep_dl], common_watermark=wm_l, minimum_achieved_level="L2",
    )
    pr_dl = ExecutionResultV2(
        plan_id="p" * 32, parent_total="20",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_dl.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_dl.release_id, "release_fingerprint": rel_p_dl.fingerprint,
            "graph_fingerprint": digest(pg_dl.wire()), "period": period_dl.wire(),
            "actor_domain": res_dl.replay_material["actor_domain"], "groups": ["day"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_dl.replay_material["source_pins"], "metric_ref_values": {"c": "20"},
        },
    )
    with pytest.raises(ValidationError, match="最新业务日|终态日期"):
        CompositeExecutionResultV3(dag=dag_dl, parent_result=pr_dl, child_results={rel_dl.release_id: bad_dl}, watermark_closure=cl_dl)

    # (b) distinct(eid) grouped by eid (a1, a2): changing parent distinct from 2 -> 1 MUST FAIL!
    g_de = DefinitionGraph(
        lifecycle="published", object_id="c_de", name="主体去重", owner="o", unit="",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={"oc": OperandSpec(operand_id="oc", label="去重", fact_id="fc", op="distinct", measure_term="eid")},
        formulas={}, output="oc",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_child", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_child", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_de = ReleaseWrapperV2(release_id="rel_de", space_id="workspace", version=1, definition=g_de, fingerprint=digest(g_de.wire()))
    pg_de = DefinitionGraph(
        lifecycle="published", object_id="p_de", name="父去重", owner="o", unit="",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_de.release_id, object_id="c_de", version=1, fingerprint=rel_de.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_de = ReleaseWrapperV2(release_id="rel_p_de", space_id="workspace", version=1, definition=pg_de, fingerprint=digest(pg_de.wire()))
    dag_de = MetricDagBundle(parent_release=rel_p_de, resolved_releases={rel_de.release_id: rel_de}, topological_releases=[rel_de.release_id], dependency_digest=_metric_dag_digest(rel_p_de, {rel_de.release_id: rel_de}, [rel_de.release_id]))
    res_de = await exe.run(g_de, ExecutionRequestV2(release_id=rel_de.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"), release_fingerprint=rel_de.fingerprint)
    assert res_de.parent_total == "2"
    bad_de = res_de.model_copy(update={"parent_total": "1", "parent_operands": {"oc": "1"}})
    dep_de = MetricDependencyPin(
        release_id=rel_de.release_id, object_id="c_de", version=1,
        release_fingerprint=rel_de.fingerprint, graph_fingerprint=digest(g_de.wire()),
        referenced_nodes=[f"{rel_p_de.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_de.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="1",
    )
    cl_de = CommonWatermarkClosure(
        parent_release_id=rel_p_de.release_id, parent_fingerprint=rel_p_de.fingerprint, period=period, calendar=cal,
        dependencies=[dep_de], common_watermark=wm_child, minimum_achieved_level="L2",
    )
    pr_de = ExecutionResultV2(
        plan_id="p" * 32, parent_total="1",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_de.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_de.release_id, "release_fingerprint": rel_p_de.fingerprint,
            "graph_fingerprint": digest(pg_de.wire()), "period": period.wire(),
            "actor_domain": res_de.replay_material["actor_domain"], "groups": ["eid"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_de.replay_material["source_pins"], "metric_ref_values": {"c": "1"},
        },
    )
    with pytest.raises(ValidationError, match="可见有效分组成员去重数"):
        CompositeExecutionResultV3(dag=dag_de, parent_result=pr_de, child_results={rel_de.release_id: bad_de}, watermark_closure=cl_de)

    # (c) skip AVG alongside identical SUM=70 and COUNT=3: lowering valid 2->1 in a1 and 3->2 overall for 45/2 MUST FAIL!
    g_ac = DefinitionGraph(
        lifecycle="published", object_id="c_ac", name="交叉对账", owner="o", unit="",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={
            "oa": OperandSpec(operand_id="oa", label="均值", fact_id="fc", op="avg", measure_term="val", missing="skip", unit="CNY"),
            "os": OperandSpec(operand_id="os", label="求和", fact_id="fc", op="sum", measure_term="val", missing="skip", unit="CNY"),
            "oc": OperandSpec(operand_id="oc", label="有效数", fact_id="fc", op="count", measure_term="val", missing="skip"),
        },
        formulas={
            "s1": FormulaNode(node_id="s1", label="s1", op="add", inputs=["oa", "os"], unit="CNY"),
            "out": FormulaNode(node_id="out", label="out", op="divide", inputs=["s1", "oc"]),
        },
        output="out",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_avg_cross", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_avg_cross", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_ac = ReleaseWrapperV2(release_id="rel_ac", space_id="workspace", version=1, definition=g_ac, fingerprint=digest(g_ac.wire()))
    pg_ac = DefinitionGraph(
        lifecycle="published", object_id="p_ac", name="父交叉", owner="o", unit="",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_ac.release_id, object_id="c_ac", version=1, fingerprint=rel_ac.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_ac = ReleaseWrapperV2(release_id="rel_p_ac", space_id="workspace", version=1, definition=pg_ac, fingerprint=digest(pg_ac.wire()))
    dag_ac = MetricDagBundle(parent_release=rel_p_ac, resolved_releases={rel_ac.release_id: rel_ac}, topological_releases=[rel_ac.release_id], dependency_digest=_metric_dag_digest(rel_p_ac, {rel_ac.release_id: rel_ac}, [rel_ac.release_id]))
    res_ac = await exe.run(g_ac, ExecutionRequestV2(release_id=rel_ac.release_id, purpose="explore", period=period, groups=["eid"], requested_assurance="L2"), release_fingerprint=rel_ac.fingerprint)
    # Tamper oa to 45/2 (so s1=185/2, out=185/6) with lowered valid 2->1 in a1 and 3->2 overall!
    mat_ac_bad = {
        **res_ac.replay_material,
        "reduction_states": {
            "oa": {
                "parent": {"qualified": 4, "valid": 2},
                "groups": [{"qualified": 2, "valid": 1}, {"qualified": 2, "valid": 1}],
            }
        },
    }
    mat_ac_bad.pop("proof_digest", None)
    mat_ac_bad["proof_digest"] = digest([res_ac.plan_id, mat_ac_bad, res_ac.assurance.wire()])
    bad_ac = res_ac.model_copy(update={"parent_total": "185/6", "parent_operands": {"oa": "45/2", "os": "70", "oc": "3"}, "replay_material": mat_ac_bad})
    dep_ac = MetricDependencyPin(
        release_id=rel_ac.release_id, object_id="c_ac", version=1,
        release_fingerprint=rel_ac.fingerprint, graph_fingerprint=digest(g_ac.wire()),
        referenced_nodes=[f"{rel_p_ac.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_ac.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="185/6",
    )
    cl_ac = CommonWatermarkClosure(
        parent_release_id=rel_p_ac.release_id, parent_fingerprint=rel_p_ac.fingerprint, period=period, calendar=cal,
        dependencies=[dep_ac], common_watermark=wm_child, minimum_achieved_level="L2",
    )
    pr_ac = ExecutionResultV2(
        plan_id="p" * 32, parent_total="185/6",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_ac.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_ac.release_id, "release_fingerprint": rel_p_ac.fingerprint,
            "graph_fingerprint": digest(pg_ac.wire()), "period": period.wire(),
            "actor_domain": res_ac.replay_material["actor_domain"], "groups": ["eid"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_ac.replay_material["source_pins"], "metric_ref_values": {"c": "185/6"},
        },
    )
    with pytest.raises(ValidationError, match="valid|SUM"):
        CompositeExecutionResultV3(dag=dag_ac, parent_result=pr_ac, child_results={rel_ac.release_id: bad_ac}, watermark_closure=cl_ac)

    # 7. R1b Phase 3.0.28 regression: DISTINCT(dept) grouped by dept with missing=zero on allow_null static lookup
    #    where matched row has 0 (number) or False (boolean) and unmatched row emits __unknown__ -> parent=1 MUST PASS,
    #    while direct literal "__unknown__" on number/boolean STILL FAILS!
    from app.tally.v2_contracts import EntityRelation
    con4 = sqlite3.connect(db)
    con4.execute("CREATE TABLE f_staff (d DATE, sid TEXT, wm TEXT)")
    con4.execute("CREATE TABLE dim_staff (sid TEXT, rank_n INTEGER, flag_b INTEGER)")
    con4.executemany(
        "INSERT INTO f_staff VALUES (?,?,?)",
        [
            ("2026-01-01", "s11", "2026-01-03 09:00:00"),
            ("2026-01-02", "s12", "2026-01-03 09:00:00"),
        ],
    )
    con4.execute("INSERT INTO dim_staff VALUES ('s11', 0, 0)")
    con4.commit()
    con4.close()
    for lkind, lcol in (("number", "rank_n"), ("boolean", "flag_b")):
        l_gloss = BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "sid": GlossaryTerm(term_id="sid", display_name="员工", kind="identity", value_kind="code"),
            "dept": GlossaryTerm(term_id="dept", display_name="级别", kind="dimension", value_kind=lkind),
        })
        g_lk = DefinitionGraph(
            lifecycle="published", object_id=f"c_lk_{lkind}", name=f"查找{lkind}", owner="o", unit="",
            glossary=l_gloss,
            facts={"fc": FactSpec(fact_id="fc", label="员工事实", day_term="day", grain_terms=["sid"])},
            operands={"oc": OperandSpec(operand_id="oc", label="去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero")},
            formulas={}, output="oc",
            assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_staff", watermark_column="wm")]),
            binding=PhysicalBindingV2(
                calendar=cal,
                facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_staff", day_column="d", term_columns={"day": "d", "sid": "sid"})},
                relations={
                    "e_staff": EntityRelation(
                        edge_id="e_staff", from_fact="fc", role="staff", to_source_id="src1", to_table="dim_staff",
                        join_keys=[("sid", "sid")], cardinality="N:1", temporal_mode="static",
                        unmatched_policy="allow_null", exposed_terms={"dept": lcol},
                    )
                },
            ),
        )
        rel_lk = ReleaseWrapperV2(release_id=f"rel_lk_{lkind}", space_id="workspace", version=1, definition=g_lk, fingerprint=digest(g_lk.wire()))
        pg_lk = DefinitionGraph(
            lifecycle="published", object_id=f"p_lk_{lkind}", name=f"父查找{lkind}", owner="o", unit="",
            glossary=l_gloss, facts={}, operands={},
            formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_lk.release_id, object_id=g_lk.object_id, version=1, fingerprint=rel_lk.fingerprint))},
            output="c", binding=PhysicalBindingV2(calendar=cal),
        )
        rel_p_lk = ReleaseWrapperV2(release_id=f"rel_p_lk_{lkind}", space_id="workspace", version=1, definition=pg_lk, fingerprint=digest(pg_lk.wire()))
        dag_lk = MetricDagBundle(parent_release=rel_p_lk, resolved_releases={rel_lk.release_id: rel_lk}, topological_releases=[rel_lk.release_id], dependency_digest=_metric_dag_digest(rel_p_lk, {rel_lk.release_id: rel_lk}, [rel_lk.release_id]))
        for force_ref in (False, True):
            res_lk = await exe.run(
                g_lk,
                ExecutionRequestV2(release_id=rel_lk.release_id, purpose="explore", period=period, groups=["dept"], requested_assurance="L2"),
                release_fingerprint=rel_lk.fingerprint,
                force_reference_engine=force_ref,
            )
            assert res_lk.parent_total == "1"
            assert len(res_lk.full_partitions) == 2
            dep_lk = MetricDependencyPin(
                release_id=rel_lk.release_id, object_id=g_lk.object_id, version=1,
                release_fingerprint=rel_lk.fingerprint, graph_fingerprint=digest(g_lk.wire()),
                referenced_nodes=[f"{rel_p_lk.release_id}:c"], unit="", achieved_level="L2",
                source_pins=res_lk.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="1",
            )
            cl_lk = CommonWatermarkClosure(
                parent_release_id=rel_p_lk.release_id, parent_fingerprint=rel_p_lk.fingerprint, period=period, calendar=cal,
                dependencies=[dep_lk], common_watermark=wm_child, minimum_achieved_level="L2",
            )
            pr_lk = ExecutionResultV2(
                plan_id="p" * 32, parent_total="1",
                full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_lk.full_partitions],
                assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
                replay_material={
                    "release_id": rel_p_lk.release_id, "release_fingerprint": rel_p_lk.fingerprint,
                    "graph_fingerprint": digest(pg_lk.wire()), "period": period.wire(),
                    "actor_domain": res_lk.replay_material["actor_domain"], "groups": ["dept"],
                    "side": "target", "purpose": "explore", "scope_filters": None,
                    "source_pins": res_lk.replay_material["source_pins"], "metric_ref_values": {"c": "1"},
                },
            )
            assert CompositeExecutionResultV3(dag=dag_lk, parent_result=pr_lk, child_results={rel_lk.release_id: res_lk}, watermark_closure=cl_lk).parent_result.parent_total == "1"
    # Direct fact column literal "__unknown__" on number/boolean MUST STILL FAIL!
    bad_dir_parts = [
        {"groups": {"val": "10"}, "members": ["10"], "operands": {"oc": "1"}, "support": {"fc": 1}, "value": "1"},
        {"groups": {"val": "__unknown__"}, "members": ["__unknown__"], "operands": {"oc": "1"}, "support": {"fc": 1}, "value": "1"},
    ]
    g_dir_num = DefinitionGraph(
        lifecycle="published", object_id="c_dir_num", name="直连去重", owner="o", unit="",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={"oc": OperandSpec(operand_id="oc", label="去重", fact_id="fc", op="distinct", measure_term="val", missing="zero")},
        formulas={}, output="oc",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_child", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_child", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_dir_num = ReleaseWrapperV2(release_id="rel_dir_num", space_id="workspace", version=1, definition=g_dir_num, fingerprint=digest(g_dir_num.wire()))
    res_dir_ok = await exe.run(g_dir_num, ExecutionRequestV2(release_id=rel_dir_num.release_id, purpose="explore", period=period, groups=["val"], requested_assurance="L2"), release_fingerprint=rel_dir_num.fingerprint)
    bad_dir_mat = {**res_dir_ok.replay_material, "partition_digest": digest(bad_dir_parts)}
    bad_dir_mat.pop("proof_digest", None)
    bad_dir_mat["proof_digest"] = digest([res_dir_ok.plan_id, bad_dir_mat, res_dir_ok.assurance.wire()])
    bad_dir_child = res_dir_ok.model_copy(update={"parent_total": "2", "parent_operands": {"oc": "2"}, "full_partitions": bad_dir_parts, "replay_material": bad_dir_mat})
    pg_dir = DefinitionGraph(
        lifecycle="published", object_id="p_dir_num", name="父直连", owner="o", unit="",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_dir_num.release_id, object_id="c_dir_num", version=1, fingerprint=rel_dir_num.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_dir = ReleaseWrapperV2(release_id="rel_p_dir", space_id="workspace", version=1, definition=pg_dir, fingerprint=digest(pg_dir.wire()))
    dag_dir = MetricDagBundle(parent_release=rel_p_dir, resolved_releases={rel_dir_num.release_id: rel_dir_num}, topological_releases=[rel_dir_num.release_id], dependency_digest=_metric_dag_digest(rel_p_dir, {rel_dir_num.release_id: rel_dir_num}, [rel_dir_num.release_id]))
    dep_dir = MetricDependencyPin(
        release_id=rel_dir_num.release_id, object_id="c_dir_num", version=1,
        release_fingerprint=rel_dir_num.fingerprint, graph_fingerprint=digest(g_dir_num.wire()),
        referenced_nodes=[f"{rel_p_dir.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_dir_ok.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="2",
    )
    cl_dir = CommonWatermarkClosure(
        parent_release_id=rel_p_dir.release_id, parent_fingerprint=rel_p_dir.fingerprint, period=period, calendar=cal,
        dependencies=[dep_dir], common_watermark=wm_child, minimum_achieved_level="L2",
    )
    pr_dir = ExecutionResultV2(
        plan_id="p" * 32, parent_total="2",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in bad_dir_parts],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_dir.release_id, "release_fingerprint": rel_p_dir.fingerprint,
            "graph_fingerprint": digest(pg_dir.wire()), "period": period.wire(),
            "actor_domain": res_dir_ok.replay_material["actor_domain"], "groups": ["val"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_dir_ok.replay_material["source_pins"], "metric_ref_values": {"c": "2"},
        },
    )
    with pytest.raises(ValidationError):
        CompositeExecutionResultV3(dag=dag_dir, parent_result=pr_dir, child_results={rel_dir_num.release_id: bad_dir_child}, watermark_closure=cl_dir)

    # 8. R1b Phase 3.0.29 regressions:
    # (a) Fully matched lookup (0/1 or false/true) with valid=1 relabeled to "__unknown__" (DISTINCT 2->1) MUST FAIL!
    con5 = sqlite3.connect(db)
    con5.execute("INSERT INTO dim_staff VALUES ('s12', 1, 1)")
    con5.commit()
    con5.close()
    res_lk_full = await exe.run(
        g_lk,  # boolean flag_b (0 -> False, 1 -> True)
        ExecutionRequestV2(release_id=rel_lk.release_id, purpose="explore", period=period, groups=["dept"], requested_assurance="L2"),
        release_fingerprint=rel_lk.fingerprint,
    )
    assert res_lk_full.parent_total == "2"
    relabeled_parts = [
        res_lk_full.full_partitions[0],
        {**res_lk_full.full_partitions[1], "groups": {"dept": "__unknown__"}, "members": ["__unknown__"]},
    ]
    mat_relabel = {
        **res_lk_full.replay_material,
        "partition_digest": digest(relabeled_parts),
        "reduction_states": {
            "oc": {
                "parent": {"qualified": 2, "valid": 2},
                "groups": [{"qualified": 1, "valid": 1}, {"qualified": 1, "valid": 1}],
            }
        },
    }
    mat_relabel.pop("proof_digest", None)
    mat_relabel["proof_digest"] = digest([res_lk_full.plan_id, mat_relabel, res_lk_full.assurance.wire()])
    bad_lk_relabel = res_lk_full.model_copy(update={"parent_total": "1", "parent_operands": {"oc": "1"}, "full_partitions": relabeled_parts, "replay_material": mat_relabel})
    pr_lk_relabel = ExecutionResultV2(
        plan_id="p" * 32, parent_total="1",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in relabeled_parts],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_lk.release_id, "release_fingerprint": rel_p_lk.fingerprint,
            "graph_fingerprint": digest(pg_lk.wire()), "period": period.wire(),
            "actor_domain": res_lk_full.replay_material["actor_domain"], "groups": ["dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_lk_full.replay_material["source_pins"], "metric_ref_values": {"c": "1"},
        },
    )
    dep_lk_relabel = dep_lk.model_copy(update={"parent_total": "1", "source_pins": res_lk_full.replay_material["source_pins"]})
    cl_lk_relabel = cl_lk.model_copy(update={"dependencies": [dep_lk_relabel]})
    with pytest.raises(ValidationError, match="valid 计数必须为 0"):
        CompositeExecutionResultV3(dag=dag_lk, parent_result=pr_lk_relabel, child_results={rel_lk.release_id: bad_lk_relabel}, watermark_closure=cl_lk_relabel)

    # (b) Direct numeric column with filtered zero-DISTINCT group plus unfiltered SUM relabeled as "__unknown__" MUST FAIL!
    g_dir_mix = DefinitionGraph(
        lifecycle="published", object_id="c_dir_mix", name="直连过滤去重", owner="o", unit="",
        glossary=glossary,
        facts={"fc": FactSpec(fact_id="fc", label="子事实", day_term="day", grain_terms=["eid"])},
        operands={
            "od": OperandSpec(
                operand_id="od", label="过滤去重", fact_id="fc", op="distinct", measure_term="val", missing="zero",
                where=PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="eid", op="eq", values=["a1"])),
            ),
            "os": OperandSpec(operand_id="os", label="总和", fact_id="fc", op="sum", measure_term="val", unit="CNY"),
        },
        formulas={"out": FormulaNode(node_id="out", label="积", op="multiply", inputs=["od", "os"])},
        output="out",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_child", watermark_column="wm")]),
        binding=PhysicalBindingV2(calendar=cal, facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_child", day_column="d", term_columns={"day": "d", "eid": "eid", "val": "val"})}),
    )
    rel_dm = ReleaseWrapperV2(release_id="rel_dm", space_id="workspace", version=1, definition=g_dir_mix, fingerprint=digest(g_dir_mix.wire()))
    pg_dm = DefinitionGraph(
        lifecycle="published", object_id="p_dm", name="父直连过滤", owner="o", unit="",
        glossary=glossary, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_dm.release_id, object_id="c_dir_mix", version=1, fingerprint=rel_dm.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_dm = ReleaseWrapperV2(release_id="rel_p_dm", space_id="workspace", version=1, definition=pg_dm, fingerprint=digest(pg_dm.wire()))
    dag_dm = MetricDagBundle(parent_release=rel_p_dm, resolved_releases={rel_dm.release_id: rel_dm}, topological_releases=[rel_dm.release_id], dependency_digest=_metric_dag_digest(rel_p_dm, {rel_dm.release_id: rel_dm}, [rel_dm.release_id]))
    res_dm = await exe.run(g_dir_mix, ExecutionRequestV2(release_id=rel_dm.release_id, purpose="explore", period=period, groups=["val"], requested_assurance="L2"), release_fingerprint=rel_dm.fingerprint)
    # Relabel one zero-DISTINCT positive-support group (val=30, od=0, os=30) to "__unknown__" -> MUST FAIL!
    bad_dm_parts = [
        ({**r, "groups": {"val": "__unknown__"}, "members": ["__unknown__"]} if r["operands"]["od"] == "0" and r["groups"]["val"] == "30" else r)
        for r in res_dm.full_partitions
    ]
    mat_dm = {**res_dm.replay_material, "partition_digest": digest(bad_dm_parts)}
    mat_dm.pop("proof_digest", None)
    mat_dm["proof_digest"] = digest([res_dm.plan_id, mat_dm, res_dm.assurance.wire()])
    bad_dm_child = res_dm.model_copy(update={"full_partitions": bad_dm_parts, "replay_material": mat_dm})
    dep_dm = MetricDependencyPin(
        release_id=rel_dm.release_id, object_id="c_dir_mix", version=1,
        release_fingerprint=rel_dm.fingerprint, graph_fingerprint=digest(g_dir_mix.wire()),
        referenced_nodes=[f"{rel_p_dm.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_dm.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total=res_dm.parent_total,
    )
    cl_dm = CommonWatermarkClosure(
        parent_release_id=rel_p_dm.release_id, parent_fingerprint=rel_p_dm.fingerprint, period=period, calendar=cal,
        dependencies=[dep_dm], common_watermark=wm_child, minimum_achieved_level="L2",
    )
    pr_dm = ExecutionResultV2(
        plan_id="p" * 32, parent_total=res_dm.parent_total,
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in bad_dm_parts],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_dm.release_id, "release_fingerprint": rel_p_dm.fingerprint,
            "graph_fingerprint": digest(pg_dm.wire()), "period": period.wire(),
            "actor_domain": res_dm.replay_material["actor_domain"], "groups": ["val"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_dm.replay_material["source_pins"], "metric_ref_values": {"c": res_dm.parent_total},
        },
    )
    with pytest.raises(ValidationError, match="保留缺失标记"):
        CompositeExecutionResultV3(dag=dag_dm, parent_result=pr_dm, child_results={rel_dm.release_id: bad_dm_child}, watermark_closure=cl_dm)

    # 9. R1b Phase 3.0.30 regression: matched SQL NULL attribute under unmatched_policy="unknown_member"
    #    (staff 11 -> 'HQ', staff 12 -> SQL NULL, text/code/identity) yields __unknown__ group with qualified=1, valid=0 -> MUST PASS!
    con6 = sqlite3.connect(db)
    con6.execute("CREATE TABLE dim_dept_null (sid TEXT, dept_txt TEXT)")
    con6.executemany("INSERT INTO dim_dept_null VALUES (?,?)", [("s11", "HQ"), ("s12", None)])
    con6.commit()
    con6.close()
    for tkind in ("text", "code", "identity"):
        u_gloss = BusinessGlossary(terms={
            "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
            "sid": GlossaryTerm(term_id="sid", display_name="员工", kind="identity", value_kind="code"),
            "dept": GlossaryTerm(term_id="dept", display_name="部门", kind="dimension", value_kind=tkind),
        })
        g_un = DefinitionGraph(
            lifecycle="published", object_id=f"c_un_{tkind}", name=f"空属性{tkind}", owner="o", unit="",
            glossary=u_gloss,
            facts={"fc": FactSpec(fact_id="fc", label="员工事实", day_term="day", grain_terms=["sid"])},
            operands={"oc": OperandSpec(operand_id="oc", label="去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero")},
            formulas={}, output="oc",
            assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_staff", watermark_column="wm")]),
            binding=PhysicalBindingV2(
                calendar=cal,
                facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_staff", day_column="d", term_columns={"day": "d", "sid": "sid"})},
                relations={
                    "e_dept": EntityRelation(
                        edge_id="e_dept", from_fact="fc", role="dept", to_source_id="src1", to_table="dim_dept_null",
                        join_keys=[("sid", "sid")], cardinality="N:1", temporal_mode="static",
                        unmatched_policy="unknown_member", exposed_terms={"dept": "dept_txt"},
                    )
                },
            ),
        )
        rel_un = ReleaseWrapperV2(release_id=f"rel_un_{tkind}", space_id="workspace", version=1, definition=g_un, fingerprint=digest(g_un.wire()))
        pg_un = DefinitionGraph(
            lifecycle="published", object_id=f"p_un_{tkind}", name=f"父空属性{tkind}", owner="o", unit="",
            glossary=u_gloss, facts={}, operands={},
            formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_un.release_id, object_id=g_un.object_id, version=1, fingerprint=rel_un.fingerprint))},
            output="c", binding=PhysicalBindingV2(calendar=cal),
        )
        rel_p_un = ReleaseWrapperV2(release_id=f"rel_p_un_{tkind}", space_id="workspace", version=1, definition=pg_un, fingerprint=digest(pg_un.wire()))
        dag_un = MetricDagBundle(parent_release=rel_p_un, resolved_releases={rel_un.release_id: rel_un}, topological_releases=[rel_un.release_id], dependency_digest=_metric_dag_digest(rel_p_un, {rel_un.release_id: rel_un}, [rel_un.release_id]))
        for force_ref in (False, True):
            res_un = await exe.run(
                g_un,
                ExecutionRequestV2(release_id=rel_un.release_id, purpose="explore", period=period, groups=["dept"], requested_assurance="L2"),
                release_fingerprint=rel_un.fingerprint,
                force_reference_engine=force_ref,
            )
            assert res_un.parent_total == "2"
            # Attach exact reduction_states (HQ: q=1,v=1; __unknown__: q=1,v=0) and verify!
            g_rs = [
                {"qualified": 1, "valid": 0 if r["groups"]["dept"] == "__unknown__" else 1}
                for r in res_un.full_partitions
            ]
            mat_un = {
                **res_un.replay_material,
                "reduction_states": {"oc": {"parent": {"qualified": 2, "valid": 1}, "groups": g_rs}},
            }
            mat_un.pop("proof_digest", None)
            mat_un["proof_digest"] = digest([res_un.plan_id, mat_un, res_un.assurance.wire()])
            res_un_rs = res_un.model_copy(update={"replay_material": mat_un})
            dep_un = MetricDependencyPin(
                release_id=rel_un.release_id, object_id=g_un.object_id, version=1,
                release_fingerprint=rel_un.fingerprint, graph_fingerprint=digest(g_un.wire()),
                referenced_nodes=[f"{rel_p_un.release_id}:c"], unit="", achieved_level="L2",
                source_pins=res_un.replay_material["source_pins"], latest_closed_watermark=wm_child, parent_total="2",
            )
            cl_un = CommonWatermarkClosure(
                parent_release_id=rel_p_un.release_id, parent_fingerprint=rel_p_un.fingerprint, period=period, calendar=cal,
                dependencies=[dep_un], common_watermark=wm_child, minimum_achieved_level="L2",
            )
            pr_un = ExecutionResultV2(
                plan_id="p" * 32, parent_total="2",
                full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_un.full_partitions],
                assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
                replay_material={
                    "release_id": rel_p_un.release_id, "release_fingerprint": rel_p_un.fingerprint,
                    "graph_fingerprint": digest(pg_un.wire()), "period": period.wire(),
                    "actor_domain": res_un.replay_material["actor_domain"], "groups": ["dept"],
                    "side": "target", "purpose": "explore", "scope_filters": None,
                    "source_pins": res_un.replay_material["source_pins"], "metric_ref_values": {"c": "2"},
                },
            )
            assert CompositeExecutionResultV3(dag=dag_un, parent_result=pr_un, child_results={rel_un.release_id: res_un_rs}, watermark_closure=cl_un).parent_result.parent_total == "2"
            # Forging valid=1 on __unknown__ when join proof has unmatched_rows==0 MUST FAIL!
            bad_rs = [{"qualified": 1, "valid": 1} for _ in res_un.full_partitions]
            bad_mat_un = {**res_un.replay_material, "reduction_states": {"oc": {"parent": {"qualified": 2, "valid": 2}, "groups": bad_rs}}}
            bad_mat_un.pop("proof_digest", None)
            bad_mat_un["proof_digest"] = digest([res_un.plan_id, bad_mat_un, res_un.assurance.wire()])
            with pytest.raises(ValidationError, match="关联证明可行区间"):
                CompositeExecutionResultV3(
                    dag=dag_un, parent_result=pr_un,
                    child_results={rel_un.release_id: res_un.model_copy(update={"replay_material": bad_mat_un})},
                    watermark_closure=cl_un,
                )

    # 10. R1b Phase 3.0.31 regression: 3-row mixed (staff 11->HQ, staff 12->SQL NULL, staff 13 unmatched)
    #     grouped by ["day", "dept"] under unknown_member + missing=zero -> genuine DISTINCT=3 (both with & without reduction_states)
    #     MUST PASS, while forging L=0 or L=2 (DISTINCT=2) MUST FAIL!
    con7 = sqlite3.connect(db)
    con7.execute("CREATE TABLE f_staff3 (d DATE, sid TEXT, wm TEXT)")
    con7.executemany(
        "INSERT INTO f_staff3 VALUES (?,?,?)",
        [
            ("2026-01-01", "s11", "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", "2026-01-04 09:00:00"),
            ("2026-01-03", "s13", "2026-01-04 09:00:00"),
        ],
    )
    con7.commit()
    con7.close()
    period_m3 = Period(start="2026-01-01", end="2026-01-04")
    wm_m3 = datetime(2026, 1, 4, 1, 0, 0, tzinfo=UTC)
    g_m3 = g_un.model_copy(update={
        "object_id": "c_m3_mix",
        "assurance": AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_staff3", watermark_column="wm")]),
        "binding": PhysicalBindingV2(
            calendar=cal,
            facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_staff3", day_column="d", term_columns={"day": "d", "sid": "sid"})},
            relations={
                "e_dept": EntityRelation(
                    edge_id="e_dept", from_fact="fc", role="dept", to_source_id="src1", to_table="dim_dept_null",
                    join_keys=[("sid", "sid")], cardinality="N:1", temporal_mode="static",
                    unmatched_policy="unknown_member", exposed_terms={"dept": "dept_txt"},
                )
            },
        ),
    })
    rel_m3 = ReleaseWrapperV2(release_id="rel_m3", space_id="workspace", version=1, definition=g_m3, fingerprint=digest(g_m3.wire()))
    pg_m3 = pg_un.model_copy(update={
        "object_id": "p_m3_mix",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_m3.release_id, object_id="c_m3_mix", version=1, fingerprint=rel_m3.fingerprint))},
    })
    rel_p_m3 = ReleaseWrapperV2(release_id="rel_p_m3", space_id="workspace", version=1, definition=pg_m3, fingerprint=digest(pg_m3.wire()))
    dag_m3 = MetricDagBundle(parent_release=rel_p_m3, resolved_releases={rel_m3.release_id: rel_m3}, topological_releases=[rel_m3.release_id], dependency_digest=_metric_dag_digest(rel_p_m3, {rel_m3.release_id: rel_m3}, [rel_m3.release_id]))
    res_m3 = await exe.run(
        g_m3,
        ExecutionRequestV2(release_id=rel_m3.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"),
        release_fingerprint=rel_m3.fingerprint,
    )
    assert res_m3.parent_total == "3"
    dep_m3 = MetricDependencyPin(
        release_id=rel_m3.release_id, object_id="c_m3_mix", version=1,
        release_fingerprint=rel_m3.fingerprint, graph_fingerprint=digest(g_m3.wire()),
        referenced_nodes=[f"{rel_p_m3.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_m3.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="3",
    )
    cl_m3 = CommonWatermarkClosure(
        parent_release_id=rel_p_m3.release_id, parent_fingerprint=rel_p_m3.fingerprint, period=period_m3, calendar=cal,
        dependencies=[dep_m3], common_watermark=wm_m3, minimum_achieved_level="L2",
    )
    pr_m3 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="3",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_m3.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_m3.release_id, "release_fingerprint": rel_p_m3.fingerprint,
            "graph_fingerprint": digest(pg_m3.wire()), "period": period_m3.wire(),
            "actor_domain": res_m3.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_m3.replay_material["source_pins"], "metric_ref_values": {"c": "3"},
        },
    )
    # (a) Legacy receipt (without reduction_states) with genuine DISTINCT=3 MUST PASS!
    assert CompositeExecutionResultV3(dag=dag_m3, parent_result=pr_m3, child_results={rel_m3.release_id: res_m3}, watermark_closure=cl_m3).parent_result.parent_total == "3"
    # (b) Legacy receipt forging DISTINCT=2 MUST FAIL!
    dep_m3_2 = dep_m3.model_copy(update={"parent_total": "2"})
    cl_m3_2 = cl_m3.model_copy(update={"dependencies": [dep_m3_2]})
    pr_m3_2 = pr_m3.model_copy(update={"parent_total": "2", "replay_material": {**pr_m3.replay_material, "metric_ref_values": {"c": "2"}}})
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(
            dag=dag_m3, parent_result=pr_m3_2,
            child_results={rel_m3.release_id: res_m3.model_copy(update={"parent_total": "2", "parent_operands": {"oc": "2"}})},
            watermark_closure=cl_m3_2,
        )
    # (c) With reduction_states: genuine L=1 (valid=[1, 0, 1]) PASSES, while forging L=0 or L=2 (DISTINCT=2) MUST FAIL!
    rs_ok = [
        {"qualified": 1, "valid": 0 if r["groups"]["day"] == "2026-01-02" else 1}
        for r in res_m3.full_partitions
    ]
    mat_m3_ok = {**res_m3.replay_material, "reduction_states": {"oc": {"parent": {"qualified": 3, "valid": 2}, "groups": rs_ok}}}
    mat_m3_ok.pop("proof_digest", None)
    mat_m3_ok["proof_digest"] = digest([res_m3.plan_id, mat_m3_ok, res_m3.assurance.wire()])
    assert CompositeExecutionResultV3(
        dag=dag_m3, parent_result=pr_m3,
        child_results={rel_m3.release_id: res_m3.model_copy(update={"replay_material": mat_m3_ok})},
        watermark_closure=cl_m3,
    ).parent_result.parent_total == "3"
    for forged_v, parent_v in ((0, 1), (1, 3)):
        rs_bad = [
            {"qualified": 1, "valid": (forged_v if r["groups"]["dept"] == "__unknown__" else 1)}
            for r in res_m3.full_partitions
        ]
        mat_bad = {**res_m3.replay_material, "reduction_states": {"oc": {"parent": {"qualified": 3, "valid": parent_v}, "groups": rs_bad}}}
        mat_bad.pop("proof_digest", None)
        mat_bad["proof_digest"] = digest([res_m3.plan_id, mat_bad, res_m3.assurance.wire()])
        with pytest.raises(ValidationError, match="关联证明可行区间"):
            CompositeExecutionResultV3(
                dag=dag_m3, parent_result=pr_m3_2,
                child_results={rel_m3.release_id: res_m3.model_copy(update={"parent_total": "2", "parent_operands": {"oc": "2"}, "replay_material": mat_bad})},
                watermark_closure=cl_m3_2,
            )

    # 11. R1b Phase 3.0.32 regression: filtered legacy DISTINCT(dept) + identically-filtered COUNT(*)
    #     (2 HQ rows on day 1, 1 matched NULL on day 2, 1 unmatched on day 3; N=Q=4, U=1) ->
    #     proven COUNT=4 & groups [2,1,1] force L=1 so legacy DISTINCT 3->2 (total 7->6) MUST FAIL!
    con8 = sqlite3.connect(db)
    con8.execute("CREATE TABLE f_staff4 (d DATE, sid TEXT, reg TEXT, wm TEXT)")
    con8.executemany(
        "INSERT INTO f_staff4 VALUES (?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", "2026-01-04 09:00:00"),
            ("2026-01-01", "s14", "east", "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", "east", "2026-01-04 09:00:00"),
            ("2026-01-03", "s13", "east", "2026-01-04 09:00:00"),
        ],
    )
    con8.execute("INSERT INTO dim_dept_null VALUES ('s14', 'HQ')")
    con8.commit()
    con8.close()
    gloss_f4 = BusinessGlossary(terms={
        **u_gloss.terms,
        "reg": GlossaryTerm(term_id="reg", display_name="区域", kind="dimension", value_kind="code"),
    })
    flt_reg = PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id="reg", op="eq", values=["east"]))
    g_f4 = DefinitionGraph(
        lifecycle="published", object_id="c_f4_cnt", name="过滤去重加计数", owner="o", unit="",
        glossary=gloss_f4,
        facts={"fc": FactSpec(fact_id="fc", label="员工事实", day_term="day", grain_terms=["sid"])},
        operands={
            "od": OperandSpec(operand_id="od", label="去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
            "oc": OperandSpec(operand_id="oc", label="计数", fact_id="fc", op="count", where=flt_reg),
        },
        formulas={"out": FormulaNode(node_id="out", label="合计", op="add", inputs=["od", "oc"])},
        output="out",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_staff4", watermark_column="wm")]),
        binding=PhysicalBindingV2(
            calendar=cal,
            facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_staff4", day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg"})},
            relations={
                "e_dept": EntityRelation(
                    edge_id="e_dept", from_fact="fc", role="dept", to_source_id="src1", to_table="dim_dept_null",
                    join_keys=[("sid", "sid")], cardinality="N:1", temporal_mode="static",
                    unmatched_policy="unknown_member", exposed_terms={"dept": "dept_txt"},
                )
            },
        ),
    )
    rel_f4 = ReleaseWrapperV2(release_id="rel_f4", space_id="workspace", version=1, definition=g_f4, fingerprint=digest(g_f4.wire()))
    pg_f4 = DefinitionGraph(
        lifecycle="published", object_id="p_f4_cnt", name="父过滤", owner="o", unit="",
        glossary=gloss_f4, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_f4.release_id, object_id="c_f4_cnt", version=1, fingerprint=rel_f4.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_f4 = ReleaseWrapperV2(release_id="rel_p_f4", space_id="workspace", version=1, definition=pg_f4, fingerprint=digest(pg_f4.wire()))
    dag_f4 = MetricDagBundle(parent_release=rel_p_f4, resolved_releases={rel_f4.release_id: rel_f4}, topological_releases=[rel_f4.release_id], dependency_digest=_metric_dag_digest(rel_p_f4, {rel_f4.release_id: rel_f4}, [rel_f4.release_id]))
    res_f4 = await exe.run(
        g_f4,
        ExecutionRequestV2(release_id=rel_f4.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"),
        release_fingerprint=rel_f4.fingerprint,
    )
    assert res_f4.parent_total == "7"
    dep_f4 = MetricDependencyPin(
        release_id=rel_f4.release_id, object_id="c_f4_cnt", version=1,
        release_fingerprint=rel_f4.fingerprint, graph_fingerprint=digest(g_f4.wire()),
        referenced_nodes=[f"{rel_p_f4.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_f4.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="7",
    )
    cl_f4 = CommonWatermarkClosure(
        parent_release_id=rel_p_f4.release_id, parent_fingerprint=rel_p_f4.fingerprint, period=period_m3, calendar=cal,
        dependencies=[dep_f4], common_watermark=wm_m3, minimum_achieved_level="L2",
    )
    pr_f4 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="7",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_f4.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_f4.release_id, "release_fingerprint": rel_p_f4.fingerprint,
            "graph_fingerprint": digest(pg_f4.wire()), "period": period_m3.wire(),
            "actor_domain": res_f4.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_f4.replay_material["source_pins"], "metric_ref_values": {"c": "7"},
        },
    )
    assert CompositeExecutionResultV3(dag=dag_f4, parent_result=pr_f4, child_results={rel_f4.release_id: res_f4}, watermark_closure=cl_f4).parent_result.parent_total == "7"
    # Forging DISTINCT 3->2 (total 7->6) with unchanged COUNT=4 (2/1/1) MUST FAIL!
    pr_f4_6 = pr_f4.model_copy(update={"parent_total": "6", "replay_material": {**pr_f4.replay_material, "metric_ref_values": {"c": "6"}}})
    cl_f4_6 = cl_f4.model_copy(update={"dependencies": [dep_f4.model_copy(update={"parent_total": "6"})]})
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(
            dag=dag_f4, parent_result=pr_f4_6,
            child_results={rel_f4.release_id: res_f4.model_copy(update={"parent_total": "6", "parent_operands": {"od": "2", "oc": "4"}})},
            watermark_closure=cl_f4_6,
        )

    # 12. R1b Phase 3.0.33 regressions:
    # (a) Filtered COUNT(amount, missing=skip) sibling valid lower bounds (supports 2/2/2, valid 2/2/1, U=2 -> 8->7 MUST FAIL!)
    # (b) Identical operand-specific RuleLayers on DISTINCT(dept) and COUNT(*) match by effective predicate window!
    from app.tally.v2_contracts import RuleLayer
    con9 = sqlite3.connect(db)
    con9.execute("CREATE TABLE f_staff6 (d DATE, sid TEXT, reg TEXT, amt NUMERIC, wm TEXT)")
    con9.executemany(
        "INSERT INTO f_staff6 VALUES (?,?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", 10, "2026-01-04 09:00:00"),
            ("2026-01-01", "s14", "east", 20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-02", "s15", "east", 40, "2026-01-04 09:00:00"),
            ("2026-01-03", "s13", "east", 50, "2026-01-04 09:00:00"),
            ("2026-01-03", "s16", "east", None, "2026-01-04 09:00:00"),
        ],
    )
    con9.execute("INSERT INTO dim_dept_null VALUES ('s15', NULL)")
    con9.commit()
    con9.close()
    gloss_f6 = BusinessGlossary(terms={
        **gloss_f4.terms,
        "amt": GlossaryTerm(term_id="amt", display_name="数值", kind="measure", value_kind="number", unit=""),
    })
    g_f6 = DefinitionGraph(
        lifecycle="published", object_id="c_f6_skip", name="过滤去重加跳过计数", owner="o", unit="",
        glossary=gloss_f6,
        facts={"fc": FactSpec(fact_id="fc", label="员工事实", day_term="day", grain_terms=["sid"])},
        operands={
            "od": OperandSpec(operand_id="od", label="去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
            "oc": OperandSpec(operand_id="oc", label="有效计数", fact_id="fc", op="count", measure_term="amt", missing="skip", where=flt_reg),
        },
        formulas={"out": FormulaNode(node_id="out", label="合计", op="add", inputs=["od", "oc"])},
        output="out",
        assurance=AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_staff6", watermark_column="wm")]),
        binding=PhysicalBindingV2(
            calendar=cal,
            facts={"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_staff6", day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg", "amt": "amt"})},
            relations={
                "e_dept": EntityRelation(
                    edge_id="e_dept", from_fact="fc", role="dept", to_source_id="src1", to_table="dim_dept_null",
                    join_keys=[("sid", "sid")], cardinality="N:1", temporal_mode="static",
                    unmatched_policy="unknown_member", exposed_terms={"dept": "dept_txt"},
                )
            },
        ),
    )
    rel_f6 = ReleaseWrapperV2(release_id="rel_f6", space_id="workspace", version=1, definition=g_f6, fingerprint=digest(g_f6.wire()))
    pg_f6 = DefinitionGraph(
        lifecycle="published", object_id="p_f6_skip", name="父过滤跳过", owner="o", unit="",
        glossary=gloss_f6, facts={}, operands={},
        formulas={"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_f6.release_id, object_id="c_f6_skip", version=1, fingerprint=rel_f6.fingerprint))},
        output="c", binding=PhysicalBindingV2(calendar=cal),
    )
    rel_p_f6 = ReleaseWrapperV2(release_id="rel_p_f6", space_id="workspace", version=1, definition=pg_f6, fingerprint=digest(pg_f6.wire()))
    dag_f6 = MetricDagBundle(parent_release=rel_p_f6, resolved_releases={rel_f6.release_id: rel_f6}, topological_releases=[rel_f6.release_id], dependency_digest=_metric_dag_digest(rel_p_f6, {rel_f6.release_id: rel_f6}, [rel_f6.release_id]))
    res_f6 = await exe.run(
        g_f6,
        ExecutionRequestV2(release_id=rel_f6.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"),
        release_fingerprint=rel_f6.fingerprint,
    )
    assert res_f6.parent_total == "8"
    dep_f6 = MetricDependencyPin(
        release_id=rel_f6.release_id, object_id="c_f6_skip", version=1,
        release_fingerprint=rel_f6.fingerprint, graph_fingerprint=digest(g_f6.wire()),
        referenced_nodes=[f"{rel_p_f6.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_f6.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="8",
    )
    cl_f6 = CommonWatermarkClosure(
        parent_release_id=rel_p_f6.release_id, parent_fingerprint=rel_p_f6.fingerprint, period=period_m3, calendar=cal,
        dependencies=[dep_f6], common_watermark=wm_m3, minimum_achieved_level="L2",
    )
    pr_f6 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="8",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_f6.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_f6.release_id, "release_fingerprint": rel_p_f6.fingerprint,
            "graph_fingerprint": digest(pg_f6.wire()), "period": period_m3.wire(),
            "actor_domain": res_f6.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_f6.replay_material["source_pins"], "metric_ref_values": {"c": "8"},
        },
    )
    assert CompositeExecutionResultV3(dag=dag_f6, parent_result=pr_f6, child_results={rel_f6.release_id: res_f6}, watermark_closure=cl_f6).parent_result.parent_total == "8"
    pr_f6_7 = pr_f6.model_copy(update={"parent_total": "7", "replay_material": {**pr_f6.replay_material, "metric_ref_values": {"c": "7"}}})
    cl_f6_7 = cl_f6.model_copy(update={"dependencies": [dep_f6.model_copy(update={"parent_total": "7"})]})
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(
            dag=dag_f6, parent_result=pr_f6_7,
            child_results={rel_f6.release_id: res_f6.model_copy(update={"parent_total": "7", "parent_operands": {"od": "2", "oc": "5"}})},
            watermark_closure=cl_f6_7,
        )

    # (b) Moving the identical filter into separate operand-specific RuleLayers MUST still match and reject 7->6!
    g_f4_rl = g_f4.model_copy(update={
        "object_id": "c_f4_rl",
        "operands": {
            "od": g_f4.operands["od"].model_copy(update={"where": None}),
            "oc": g_f4.operands["oc"].model_copy(update={"where": None}),
        },
        "rule_layers": [
            RuleLayer(layer_id="rl_od", target_scope="od", provenance_ref="doc_od", predicate=flt_reg),
            RuleLayer(layer_id="rl_oc", target_scope="oc", provenance_ref="doc_oc", predicate=flt_reg),
        ],
    })
    rel_f4_rl = ReleaseWrapperV2(release_id="rel_f4_rl", space_id="workspace", version=1, definition=g_f4_rl, fingerprint=digest(g_f4_rl.wire()))
    pg_f4_rl = pg_f4.model_copy(update={
        "object_id": "p_f4_rl",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_f4_rl.release_id, object_id="c_f4_rl", version=1, fingerprint=rel_f4_rl.fingerprint))},
    })
    rel_p_f4_rl = ReleaseWrapperV2(release_id="rel_p_f4_rl", space_id="workspace", version=1, definition=pg_f4_rl, fingerprint=digest(pg_f4_rl.wire()))
    dag_f4_rl = MetricDagBundle(parent_release=rel_p_f4_rl, resolved_releases={rel_f4_rl.release_id: rel_f4_rl}, topological_releases=[rel_f4_rl.release_id], dependency_digest=_metric_dag_digest(rel_p_f4_rl, {rel_f4_rl.release_id: rel_f4_rl}, [rel_f4_rl.release_id]))
    res_f4_rl = await exe.run(
        g_f4_rl,
        ExecutionRequestV2(release_id=rel_f4_rl.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"),
        release_fingerprint=rel_f4_rl.fingerprint,
    )
    dep_f4_rl = MetricDependencyPin(
        release_id=rel_f4_rl.release_id, object_id="c_f4_rl", version=1,
        release_fingerprint=rel_f4_rl.fingerprint, graph_fingerprint=digest(g_f4_rl.wire()),
        referenced_nodes=[f"{rel_p_f4_rl.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_f4_rl.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="6",
    )
    cl_f4_rl = CommonWatermarkClosure(
        parent_release_id=rel_p_f4_rl.release_id, parent_fingerprint=rel_p_f4_rl.fingerprint, period=period_m3, calendar=cal,
        dependencies=[dep_f4_rl], common_watermark=wm_m3, minimum_achieved_level="L2",
    )
    pr_f4_rl = ExecutionResultV2(
        plan_id="p" * 32, parent_total="6",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_f4_rl.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_f4_rl.release_id, "release_fingerprint": rel_p_f4_rl.fingerprint,
            "graph_fingerprint": digest(pg_f4_rl.wire()), "period": period_m3.wire(),
            "actor_domain": res_f4_rl.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_f4_rl.replay_material["source_pins"], "metric_ref_values": {"c": "6"},
        },
    )
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(
            dag=dag_f4_rl, parent_result=pr_f4_rl,
            child_results={rel_f4_rl.release_id: res_f4_rl.model_copy(update={"parent_total": "6", "parent_operands": {"od": "2", "oc": "4"}})},
            watermark_closure=cl_f4_rl,
        )

    # 13. R1b Phase 3.0.34 regressions: ALL THREE legacy sibling evidence channels!
    # (a) COUNT(dept, skip)=[1,1,1] with 2 day-1 HQ (1 NULL region) + 2 unmatched singletons -> forging DISTINCT 2->3 (5->6) MUST FAIL!
    con10 = sqlite3.connect(db)
    con10.execute("CREATE TABLE f_c1 (d DATE, sid TEXT, reg TEXT, wm TEXT)")
    con10.executemany(
        "INSERT INTO f_c1 VALUES (?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", "2026-01-04 09:00:00"),
            ("2026-01-01", "s14", None, "2026-01-04 09:00:00"),
            ("2026-01-02", "s13", "east", "2026-01-04 09:00:00"),
            ("2026-01-03", "s16", "east", "2026-01-04 09:00:00"),
        ],
    )
    con10.execute("CREATE TABLE f_c23 (d DATE, sid TEXT, reg TEXT, amt NUMERIC, wm TEXT)")
    con10.executemany(
        "INSERT INTO f_c23 VALUES (?,?,?,? ,?)",
        [
            ("2026-01-01", "s11", "east", 10, "2026-01-04 09:00:00"),
            ("2026-01-01", "s14", "east", 20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-03", "s13", "east", 40, "2026-01-04 09:00:00"),
        ],
    )
    con10.commit()
    con10.close()
    g_c1 = g_f4.model_copy(update={
        "object_id": "c_c1_cnt_dept",
        "operands": {
            "od": OperandSpec(operand_id="od", label="去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
            "oc": OperandSpec(operand_id="oc", label="部门计数", fact_id="fc", op="count", measure_term="dept", missing="skip", where=flt_reg),
        },
        "assurance": AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_c1", watermark_column="wm")]),
        "binding": g_f4.binding.model_copy(update={
            "facts": {"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_c1", day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg"})}
        }),
    })
    rel_c1 = ReleaseWrapperV2(release_id="rel_c1", space_id="workspace", version=1, definition=g_c1, fingerprint=digest(g_c1.wire()))
    pg_c1 = pg_f4.model_copy(update={
        "object_id": "p_c1",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_c1.release_id, object_id="c_c1_cnt_dept", version=1, fingerprint=rel_c1.fingerprint))},
    })
    rel_p_c1 = ReleaseWrapperV2(release_id="rel_p_c1", space_id="workspace", version=1, definition=pg_c1, fingerprint=digest(pg_c1.wire()))
    dag_c1 = MetricDagBundle(parent_release=rel_p_c1, resolved_releases={rel_c1.release_id: rel_c1}, topological_releases=[rel_c1.release_id], dependency_digest=_metric_dag_digest(rel_p_c1, {rel_c1.release_id: rel_c1}, [rel_c1.release_id]))
    res_c1 = await exe.run(g_c1, ExecutionRequestV2(release_id=rel_c1.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_c1.fingerprint)
    assert res_c1.parent_total == "5"
    dep_c1 = MetricDependencyPin(
        release_id=rel_c1.release_id, object_id="c_c1_cnt_dept", version=1,
        release_fingerprint=rel_c1.fingerprint, graph_fingerprint=digest(g_c1.wire()),
        referenced_nodes=[f"{rel_p_c1.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_c1.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="6",
    )
    cl_c1 = CommonWatermarkClosure(parent_release_id=rel_p_c1.release_id, parent_fingerprint=rel_p_c1.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_c1], common_watermark=wm_m3, minimum_achieved_level="L2")
    pr_c1 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="6",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_c1.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_c1.release_id, "release_fingerprint": rel_p_c1.fingerprint,
            "graph_fingerprint": digest(pg_c1.wire()), "period": period_m3.wire(),
            "actor_domain": res_c1.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_c1.replay_material["source_pins"], "metric_ref_values": {"c": "6"},
        },
    )
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(dag=dag_c1, parent_result=pr_c1, child_results={rel_c1.release_id: res_c1.model_copy(update={"parent_total": "6", "parent_operands": {"od": "3", "oc": "3"}})}, watermark_closure=cl_c1)

    # (b) Sibling DISTINCT(amount, skip)=[2,1,1] -> forging DISTINCT(dept) 3->2 (7->6) MUST FAIL!
    g_c2 = g_f6.model_copy(update={
        "object_id": "c_c2_sib_dist",
        "operands": {
            "od": OperandSpec(operand_id="od", label="部门去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
            "oc": OperandSpec(operand_id="oc", label="金额去重", fact_id="fc", op="distinct", measure_term="amt", missing="skip", where=flt_reg),
        },
        "assurance": AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_c23", watermark_column="wm")]),
        "binding": g_f6.binding.model_copy(update={
            "facts": {"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_c23", day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg", "amt": "amt"})}
        }),
    })
    rel_c2 = ReleaseWrapperV2(release_id="rel_c2", space_id="workspace", version=1, definition=g_c2, fingerprint=digest(g_c2.wire()))
    pg_c2 = pg_f6.model_copy(update={
        "object_id": "p_c2",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_c2.release_id, object_id="c_c2_sib_dist", version=1, fingerprint=rel_c2.fingerprint))},
    })
    rel_p_c2 = ReleaseWrapperV2(release_id="rel_p_c2", space_id="workspace", version=1, definition=pg_c2, fingerprint=digest(pg_c2.wire()))
    dag_c2 = MetricDagBundle(parent_release=rel_p_c2, resolved_releases={rel_c2.release_id: rel_c2}, topological_releases=[rel_c2.release_id], dependency_digest=_metric_dag_digest(rel_p_c2, {rel_c2.release_id: rel_c2}, [rel_c2.release_id]))
    res_c2 = await exe.run(g_c2, ExecutionRequestV2(release_id=rel_c2.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_c2.fingerprint)
    assert res_c2.parent_total == "7"
    dep_c2 = MetricDependencyPin(
        release_id=rel_c2.release_id, object_id="c_c2_sib_dist", version=1,
        release_fingerprint=rel_c2.fingerprint, graph_fingerprint=digest(g_c2.wire()),
        referenced_nodes=[f"{rel_p_c2.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_c2.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="6",
    )
    cl_c2 = CommonWatermarkClosure(parent_release_id=rel_p_c2.release_id, parent_fingerprint=rel_p_c2.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_c2], common_watermark=wm_m3, minimum_achieved_level="L2")
    pr_c2 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="6",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_c2.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_c2.release_id, "release_fingerprint": rel_p_c2.fingerprint,
            "graph_fingerprint": digest(pg_c2.wire()), "period": period_m3.wire(),
            "actor_domain": res_c2.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_c2.replay_material["source_pins"], "metric_ref_values": {"c": "6"},
        },
    )
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(dag=dag_c2, parent_result=pr_c2, child_results={rel_c2.release_id: res_c2.model_copy(update={"parent_total": "6", "parent_operands": {"od": "2", "oc": "4"}})}, watermark_closure=cl_c2)

    # (c) Sibling SUM(amount, zero)=100 + AVG(amount, zero)=25 -> Q=4 forces L=1 so forging DISTINCT 3->2 (128->127) MUST FAIL!
    g_c3 = g_c2.model_copy(update={
        "object_id": "c_c3_sum_avg",
        "operands": {
            "od": OperandSpec(operand_id="od", label="部门去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
            "os": OperandSpec(operand_id="os", label="求和", fact_id="fc", op="sum", measure_term="amt", missing="zero", where=flt_reg),
            "oa": OperandSpec(operand_id="oa", label="均值", fact_id="fc", op="avg", measure_term="amt", missing="zero", where=flt_reg),
        },
        "formulas": {
            "s1": FormulaNode(node_id="s1", label="s1", op="add", inputs=["od", "os"]),
            "out": FormulaNode(node_id="out", label="out", op="add", inputs=["s1", "oa"]),
        },
        "output": "out",
    })
    rel_c3 = ReleaseWrapperV2(release_id="rel_c3", space_id="workspace", version=1, definition=g_c3, fingerprint=digest(g_c3.wire()))
    pg_c3 = pg_f6.model_copy(update={
        "object_id": "p_c3",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_c3.release_id, object_id="c_c3_sum_avg", version=1, fingerprint=rel_c3.fingerprint))},
    })
    rel_p_c3 = ReleaseWrapperV2(release_id="rel_p_c3", space_id="workspace", version=1, definition=pg_c3, fingerprint=digest(pg_c3.wire()))
    dag_c3 = MetricDagBundle(parent_release=rel_p_c3, resolved_releases={rel_c3.release_id: rel_c3}, topological_releases=[rel_c3.release_id], dependency_digest=_metric_dag_digest(rel_p_c3, {rel_c3.release_id: rel_c3}, [rel_c3.release_id]))
    res_c3 = await exe.run(g_c3, ExecutionRequestV2(release_id=rel_c3.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_c3.fingerprint)
    assert res_c3.parent_total == "128"
    dep_c3 = MetricDependencyPin(
        release_id=rel_c3.release_id, object_id="c_c3_sum_avg", version=1,
        release_fingerprint=rel_c3.fingerprint, graph_fingerprint=digest(g_c3.wire()),
        referenced_nodes=[f"{rel_p_c3.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_c3.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="127",
    )
    cl_c3 = CommonWatermarkClosure(parent_release_id=rel_p_c3.release_id, parent_fingerprint=rel_p_c3.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_c3], common_watermark=wm_m3, minimum_achieved_level="L2")
    pr_c3 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="127",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_c3.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_c3.release_id, "release_fingerprint": rel_p_c3.fingerprint,
            "graph_fingerprint": digest(pg_c3.wire()), "period": period_m3.wire(),
            "actor_domain": res_c3.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_c3.replay_material["source_pins"], "metric_ref_values": {"c": "127"},
        },
    )
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(dag=dag_c3, parent_result=pr_c3, child_results={rel_c3.release_id: res_c3.model_copy(update={"parent_total": "127", "parent_operands": {"od": "2", "os": "100", "oa": "25"}})}, watermark_closure=cl_c3)

    # 14. R1b Phase 3.0.35 regressions:
    # (a) Duplicate DISTINCT(dept,zero) & DISTINCT(dept,skip) reconciliation (2->3, 4->5 MUST FAIL!)
    for sib_miss in ("zero", "skip"):
        g_d2 = g_c1.model_copy(update={
            "object_id": f"c_d2_{sib_miss}",
            "operands": {
                "od": OperandSpec(operand_id="od", label="去重1", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
                "oc": OperandSpec(operand_id="oc", label="去重2", fact_id="fc", op="distinct", measure_term="dept", missing=sib_miss, where=flt_reg),
            },
        })
        rel_d2 = ReleaseWrapperV2(release_id=f"rel_d2_{sib_miss}", space_id="workspace", version=1, definition=g_d2, fingerprint=digest(g_d2.wire()))
        pg_d2 = pg_c1.model_copy(update={
            "object_id": f"p_d2_{sib_miss}",
            "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_d2.release_id, object_id=g_d2.object_id, version=1, fingerprint=rel_d2.fingerprint))},
        })
        rel_p_d2 = ReleaseWrapperV2(release_id=f"rel_p_d2_{sib_miss}", space_id="workspace", version=1, definition=pg_d2, fingerprint=digest(pg_d2.wire()))
        dag_d2 = MetricDagBundle(parent_release=rel_p_d2, resolved_releases={rel_d2.release_id: rel_d2}, topological_releases=[rel_d2.release_id], dependency_digest=_metric_dag_digest(rel_p_d2, {rel_d2.release_id: rel_d2}, [rel_d2.release_id]))
        res_d2 = await exe.run(g_d2, ExecutionRequestV2(release_id=rel_d2.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_d2.fingerprint)
        assert res_d2.parent_total == "4"
        dep_d2 = MetricDependencyPin(
            release_id=rel_d2.release_id, object_id=g_d2.object_id, version=1,
            release_fingerprint=rel_d2.fingerprint, graph_fingerprint=digest(g_d2.wire()),
            referenced_nodes=[f"{rel_p_d2.release_id}:c"], unit="", achieved_level="L2",
            source_pins=res_d2.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="5",
        )
        cl_d2 = CommonWatermarkClosure(parent_release_id=rel_p_d2.release_id, parent_fingerprint=rel_p_d2.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_d2], common_watermark=wm_m3, minimum_achieved_level="L2")
        pr_d2 = ExecutionResultV2(
            plan_id="p" * 32, parent_total="5",
            full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_d2.full_partitions],
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
            replay_material={
                "release_id": rel_p_d2.release_id, "release_fingerprint": rel_p_d2.fingerprint,
                "graph_fingerprint": digest(pg_d2.wire()), "period": period_m3.wire(),
                "actor_domain": res_d2.replay_material["actor_domain"], "groups": ["day", "dept"],
                "side": "target", "purpose": "explore", "scope_filters": None,
                "source_pins": res_d2.replay_material["source_pins"], "metric_ref_values": {"c": "5"},
            },
        )
        with pytest.raises(ValidationError):
            CompositeExecutionResultV3(dag=dag_d2, parent_result=pr_d2, child_results={rel_d2.release_id: res_d2.model_copy(update={"parent_total": "5", "parent_operands": {"od": "3", "oc": "2"}})}, watermark_closure=cl_d2)

    # (b) Unequal MIN/MAX extrema on day-1 HQ (10 and 20) prove >=2 rows qualified -> forging 3->2 (53->52) MUST FAIL!
    g_mm = g_c3.model_copy(update={
        "object_id": "c_mm_ext",
        "operands": {
            "od": OperandSpec(operand_id="od", label="部门去重", fact_id="fc", op="distinct", measure_term="dept", missing="zero", where=flt_reg),
            "os": OperandSpec(operand_id="os", label="最小", fact_id="fc", op="min", measure_term="amt", missing="zero", where=flt_reg),
            "oa": OperandSpec(operand_id="oa", label="最大", fact_id="fc", op="max", measure_term="amt", missing="zero", where=flt_reg),
        },
    })
    rel_mm = ReleaseWrapperV2(release_id="rel_mm", space_id="workspace", version=1, definition=g_mm, fingerprint=digest(g_mm.wire()))
    pg_mm = pg_c3.model_copy(update={
        "object_id": "p_mm",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_mm.release_id, object_id="c_mm_ext", version=1, fingerprint=rel_mm.fingerprint))},
    })
    rel_p_mm = ReleaseWrapperV2(release_id="rel_p_mm", space_id="workspace", version=1, definition=pg_mm, fingerprint=digest(pg_mm.wire()))
    dag_mm = MetricDagBundle(parent_release=rel_p_mm, resolved_releases={rel_mm.release_id: rel_mm}, topological_releases=[rel_mm.release_id], dependency_digest=_metric_dag_digest(rel_p_mm, {rel_mm.release_id: rel_mm}, [rel_mm.release_id]))
    res_mm = await exe.run(g_mm, ExecutionRequestV2(release_id=rel_mm.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_mm.fingerprint)
    assert res_mm.parent_total == "53"
    dep_mm = MetricDependencyPin(
        release_id=rel_mm.release_id, object_id="c_mm_ext", version=1,
        release_fingerprint=rel_mm.fingerprint, graph_fingerprint=digest(g_mm.wire()),
        referenced_nodes=[f"{rel_p_mm.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_mm.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="52",
    )
    cl_mm = CommonWatermarkClosure(parent_release_id=rel_p_mm.release_id, parent_fingerprint=rel_p_mm.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_mm], common_watermark=wm_m3, minimum_achieved_level="L2")
    pr_mm = ExecutionResultV2(
        plan_id="p" * 32, parent_total="52",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_mm.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_mm.release_id, "release_fingerprint": rel_p_mm.fingerprint,
            "graph_fingerprint": digest(pg_mm.wire()), "period": period_m3.wire(),
            "actor_domain": res_mm.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_mm.replay_material["source_pins"], "metric_ref_values": {"c": "52"},
        },
    )
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(dag=dag_mm, parent_result=pr_mm, child_results={rel_mm.release_id: res_mm.model_copy(update={"parent_total": "52", "parent_operands": {"od": "2", "os": "10", "oa": "40"}})}, watermark_closure=cl_mm)

    # (c) Per-group subset-sum: supports 1/3/2, COUNT(*) qualified 1/2/2, U=1 (filtered unmatched on day 2):
    #     both unknown groups have Q=2 & pv=1 so neither can consume U=1 literal -> forging 2->3 (7->8) MUST FAIL!
    con11 = sqlite3.connect(db)
    con11.execute("CREATE TABLE f_dp (d DATE, sid TEXT, reg TEXT, wm TEXT)")
    con11.executemany(
        "INSERT INTO f_dp VALUES (?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", "east", "2026-01-04 09:00:00"),
            ("2026-01-02", "s15", "east", "2026-01-04 09:00:00"),
            ("2026-01-02", "s13", None, "2026-01-04 09:00:00"),
            ("2026-01-03", "s12", "east", "2026-01-04 09:00:00"),
            ("2026-01-03", "s15", "east", "2026-01-04 09:00:00"),
        ],
    )
    con11.commit()
    con11.close()
    g_dp = g_f4.model_copy(update={
        "object_id": "c_dp_q2",
        "assurance": AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_dp", watermark_column="wm")]),
        "binding": g_f4.binding.model_copy(update={
            "facts": {"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_dp", day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg"})}
        }),
    })
    rel_dp = ReleaseWrapperV2(release_id="rel_dp", space_id="workspace", version=1, definition=g_dp, fingerprint=digest(g_dp.wire()))
    pg_dp = pg_f4.model_copy(update={
        "object_id": "p_dp",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_dp.release_id, object_id="c_dp_q2", version=1, fingerprint=rel_dp.fingerprint))},
    })
    rel_p_dp = ReleaseWrapperV2(release_id="rel_p_dp", space_id="workspace", version=1, definition=pg_dp, fingerprint=digest(pg_dp.wire()))
    dag_dp = MetricDagBundle(parent_release=rel_p_dp, resolved_releases={rel_dp.release_id: rel_dp}, topological_releases=[rel_dp.release_id], dependency_digest=_metric_dag_digest(rel_p_dp, {rel_dp.release_id: rel_dp}, [rel_dp.release_id]))
    res_dp = await exe.run(g_dp, ExecutionRequestV2(release_id=rel_dp.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_dp.fingerprint)
    assert res_dp.parent_total == "7"
    dep_dp = MetricDependencyPin(
        release_id=rel_dp.release_id, object_id="c_dp_q2", version=1,
        release_fingerprint=rel_dp.fingerprint, graph_fingerprint=digest(g_dp.wire()),
        referenced_nodes=[f"{rel_p_dp.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_dp.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="8",
    )
    cl_dp = CommonWatermarkClosure(parent_release_id=rel_p_dp.release_id, parent_fingerprint=rel_p_dp.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_dp], common_watermark=wm_m3, minimum_achieved_level="L2")
    pr_dp = ExecutionResultV2(
        plan_id="p" * 32, parent_total="8",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_dp.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_dp.release_id, "release_fingerprint": rel_p_dp.fingerprint,
            "graph_fingerprint": digest(pg_dp.wire()), "period": period_m3.wire(),
            "actor_domain": res_dp.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_dp.replay_material["source_pins"], "metric_ref_values": {"c": "8"},
        },
    )
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(dag=dag_dp, parent_result=pr_dp, child_results={rel_dp.release_id: res_dp.model_copy(update={"parent_total": "8", "parent_operands": {"od": "3", "oc": "5"}})}, watermark_closure=cl_dp)

    # 15. R1b Phase 3.0.36 regressions: parent Q=SUM/AVG=30/5=6 box-tightening & reverse case!
    # (a) Forward: day1 HQ 30 (Q=1), day2 matched NULL 20,-20 + filtered unmatched (sup=3, U=1), day3 matched NULL 30,-30,0 (sup=3)
    #     -> parent Q=6 tightens day2 & day3 lo=2 > U=1 so DISTINCT 2->3 (37->38) MUST FAIL!
    # (b) Reverse: day2 qualifying 20,-20 are unmatched (U=2) + filtered matched row -> matched cap=4 < q_u_req=5 so 38->37 MUST FAIL!
    con12 = sqlite3.connect(db)
    con12.execute("CREATE TABLE f_box_fwd (d DATE, sid TEXT, reg TEXT, amt NUMERIC, wm TEXT)")
    con12.executemany(
        "INSERT INTO f_box_fwd VALUES (?,?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", "east", 20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s15", "east", -20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s13", None, 99, "2026-01-04 09:00:00"),
            ("2026-01-03", "s12", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-03", "s15", "east", -30, "2026-01-04 09:00:00"),
            ("2026-01-03", "s17", "east", 0, "2026-01-04 09:00:00"),
        ],
    )
    con12.execute("CREATE TABLE f_box_rev (d DATE, sid TEXT, reg TEXT, amt NUMERIC, wm TEXT)")
    con12.executemany(
        "INSERT INTO f_box_rev VALUES (?,?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-02", "s13", "east", 20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s16", "east", -20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", None, 99, "2026-01-04 09:00:00"),
            ("2026-01-03", "s12", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-03", "s15", "east", -30, "2026-01-04 09:00:00"),
            ("2026-01-03", "s17", "east", 0, "2026-01-04 09:00:00"),
        ],
    )
    con12.execute("INSERT INTO dim_dept_null VALUES ('s17', NULL)")
    con12.commit()
    con12.close()
    for tag_b, tbl_b, ok_tot, bad_tot, bad_od in (
        ("fwd", "f_box_fwd", "37", "38", "3"),
        ("rev", "f_box_rev", "38", "37", "2"),
    ):
        g_b = g_c3.model_copy(update={
            "object_id": f"c_box_{tag_b}",
            "operands": {
                "od": g_c3.operands["od"],
                "os": g_c3.operands["os"].model_copy(update={"domain": "signed"}),
                "oa": g_c3.operands["oa"].model_copy(update={"domain": "signed"}),
            },
            "assurance": AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table=tbl_b, watermark_column="wm")]),
            "binding": g_c3.binding.model_copy(update={
                "facts": {"fc": FactBindingV2(fact_id="fc", source_id="src1", table=tbl_b, day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg", "amt": "amt"})}
            }),
        })
        rel_b = ReleaseWrapperV2(release_id=f"rel_box_{tag_b}", space_id="workspace", version=1, definition=g_b, fingerprint=digest(g_b.wire()))
        pg_b = pg_c3.model_copy(update={
            "object_id": f"p_box_{tag_b}",
            "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_b.release_id, object_id=g_b.object_id, version=1, fingerprint=rel_b.fingerprint))},
        })
        rel_p_b = ReleaseWrapperV2(release_id=f"rel_p_box_{tag_b}", space_id="workspace", version=1, definition=pg_b, fingerprint=digest(pg_b.wire()))
        dag_b = MetricDagBundle(parent_release=rel_p_b, resolved_releases={rel_b.release_id: rel_b}, topological_releases=[rel_b.release_id], dependency_digest=_metric_dag_digest(rel_p_b, {rel_b.release_id: rel_b}, [rel_b.release_id]))
        res_b = await exe.run(g_b, ExecutionRequestV2(release_id=rel_b.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_b.fingerprint)
        assert res_b.parent_total == ok_tot
        dep_b_ok = MetricDependencyPin(
            release_id=rel_b.release_id, object_id=g_b.object_id, version=1,
            release_fingerprint=rel_b.fingerprint, graph_fingerprint=digest(g_b.wire()),
            referenced_nodes=[f"{rel_p_b.release_id}:c"], unit="", achieved_level="L2",
            source_pins=res_b.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total=ok_tot,
        )
        cl_b_ok = CommonWatermarkClosure(parent_release_id=rel_p_b.release_id, parent_fingerprint=rel_p_b.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_b_ok], common_watermark=wm_m3, minimum_achieved_level="L2")
        pr_b_ok = ExecutionResultV2(
            plan_id="p" * 32, parent_total=ok_tot,
            full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_b.full_partitions],
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
            replay_material={
                "release_id": rel_p_b.release_id, "release_fingerprint": rel_p_b.fingerprint,
                "graph_fingerprint": digest(pg_b.wire()), "period": period_m3.wire(),
                "actor_domain": res_b.replay_material["actor_domain"], "groups": ["day", "dept"],
                "side": "target", "purpose": "explore", "scope_filters": None,
                "source_pins": res_b.replay_material["source_pins"], "metric_ref_values": {"c": ok_tot},
            },
        )
        assert CompositeExecutionResultV3(dag=dag_b, parent_result=pr_b_ok, child_results={rel_b.release_id: res_b}, watermark_closure=cl_b_ok).parent_result.parent_total == ok_tot
        pr_b_bad = pr_b_ok.model_copy(update={"parent_total": bad_tot, "replay_material": {**pr_b_ok.replay_material, "metric_ref_values": {"c": bad_tot}}})
        cl_b_bad = cl_b_ok.model_copy(update={"dependencies": [dep_b_ok.model_copy(update={"parent_total": bad_tot})]})
        with pytest.raises(ValidationError, match="关联证明可行范围"):
            CompositeExecutionResultV3(
                dag=dag_b, parent_result=pr_b_bad,
                child_results={rel_b.release_id: res_b.model_copy(update={"parent_total": bad_tot, "parent_operands": {"od": bad_od, "os": "30", "oa": "5"}})},
                watermark_closure=cl_b_bad,
            )

    # 16. R1b Phase 3.0.37 standalone contract regression: day1 HQ 10,-10 (zero avg, sup=2), day2 unmatched 20,-20 + filtered matched NULL (sup=3, U=2),
    #     day3 matched NULL 30,0 (sup=2), SUM=30, AVG=5 (Q=6), N-U=5 => min_l_req=1 forces has_lit=True so DISTINCT 3->2 (38->37) MUST FAIL!
    con13 = sqlite3.connect(db)
    con13.execute("CREATE TABLE f_box_hq0 (d DATE, sid TEXT, reg TEXT, amt NUMERIC, wm TEXT)")
    con13.executemany(
        "INSERT INTO f_box_hq0 VALUES (?,?,?,?,?)",
        [
            ("2026-01-01", "s11", "east", 10, "2026-01-04 09:00:00"),
            ("2026-01-01", "s14", "east", -10, "2026-01-04 09:00:00"),
            ("2026-01-02", "s13", "east", 20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s16", "east", -20, "2026-01-04 09:00:00"),
            ("2026-01-02", "s12", None, 99, "2026-01-04 09:00:00"),
            ("2026-01-03", "s12", "east", 30, "2026-01-04 09:00:00"),
            ("2026-01-03", "s15", "east", 0, "2026-01-04 09:00:00"),
        ],
    )
    con13.commit()
    con13.close()
    g_hq0 = g_c3.model_copy(update={
        "object_id": "c_box_hq0",
        "operands": {
            "od": g_c3.operands["od"],
            "os": g_c3.operands["os"].model_copy(update={"domain": "signed"}),
            "oa": g_c3.operands["oa"].model_copy(update={"domain": "signed"}),
        },
        "assurance": AssurancePolicy(batch_controls=[BatchControlRef(source_id="src1", fact_id="fc", table="f_box_hq0", watermark_column="wm")]),
        "binding": g_c3.binding.model_copy(update={
            "facts": {"fc": FactBindingV2(fact_id="fc", source_id="src1", table="f_box_hq0", day_column="d", term_columns={"day": "d", "sid": "sid", "reg": "reg", "amt": "amt"})}
        }),
    })
    rel_hq0 = ReleaseWrapperV2(release_id="rel_box_hq0", space_id="workspace", version=1, definition=g_hq0, fingerprint=digest(g_hq0.wire()))
    pg_hq0 = pg_c3.model_copy(update={
        "object_id": "p_box_hq0",
        "formulas": {"c": FormulaNode(node_id="c", label="c", op="metric_ref", metric_ref=MetricRef(release_id=rel_hq0.release_id, object_id="c_box_hq0", version=1, fingerprint=rel_hq0.fingerprint))},
    })
    rel_p_hq0 = ReleaseWrapperV2(release_id="rel_p_box_hq0", space_id="workspace", version=1, definition=pg_hq0, fingerprint=digest(pg_hq0.wire()))
    dag_hq0 = MetricDagBundle(parent_release=rel_p_hq0, resolved_releases={rel_hq0.release_id: rel_hq0}, topological_releases=[rel_hq0.release_id], dependency_digest=_metric_dag_digest(rel_p_hq0, {rel_hq0.release_id: rel_hq0}, [rel_hq0.release_id]))
    res_hq0 = await exe.run(g_hq0, ExecutionRequestV2(release_id=rel_hq0.release_id, purpose="explore", period=period_m3, groups=["day", "dept"], requested_assurance="L2"), release_fingerprint=rel_hq0.fingerprint)
    assert res_hq0.parent_total == "38"
    dep_hq0 = MetricDependencyPin(
        release_id=rel_hq0.release_id, object_id="c_box_hq0", version=1,
        release_fingerprint=rel_hq0.fingerprint, graph_fingerprint=digest(g_hq0.wire()),
        referenced_nodes=[f"{rel_p_hq0.release_id}:c"], unit="", achieved_level="L2",
        source_pins=res_hq0.replay_material["source_pins"], latest_closed_watermark=wm_m3, parent_total="38",
    )
    cl_hq0 = CommonWatermarkClosure(parent_release_id=rel_p_hq0.release_id, parent_fingerprint=rel_p_hq0.fingerprint, period=period_m3, calendar=cal, dependencies=[dep_hq0], common_watermark=wm_m3, minimum_achieved_level="L2")
    pr_hq0 = ExecutionResultV2(
        plan_id="p" * 32, parent_total="38",
        full_partitions=[{"groups": r["groups"], "members": r["members"], "value": r["value"]} for r in res_hq0.full_partitions],
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": rel_p_hq0.release_id, "release_fingerprint": rel_p_hq0.fingerprint,
            "graph_fingerprint": digest(pg_hq0.wire()), "period": period_m3.wire(),
            "actor_domain": res_hq0.replay_material["actor_domain"], "groups": ["day", "dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": res_hq0.replay_material["source_pins"], "metric_ref_values": {"c": "38"},
        },
    )
    assert CompositeExecutionResultV3(dag=dag_hq0, parent_result=pr_hq0, child_results={rel_hq0.release_id: res_hq0}, watermark_closure=cl_hq0).parent_result.parent_total == "38"
    pr_hq0_37 = pr_hq0.model_copy(update={"parent_total": "37", "replay_material": {**pr_hq0.replay_material, "metric_ref_values": {"c": "37"}}})
    cl_hq0_37 = cl_hq0.model_copy(update={"dependencies": [dep_hq0.model_copy(update={"parent_total": "37"})]})
    with pytest.raises(ValidationError, match="关联证明可行范围"):
        CompositeExecutionResultV3(
            dag=dag_hq0, parent_result=pr_hq0_37,
            child_results={rel_hq0.release_id: res_hq0.model_copy(update={"parent_total": "37", "parent_operands": {"od": "2", "os": "30", "oa": "5"}})},
            watermark_closure=cl_hq0_37,
        )
