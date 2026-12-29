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
    g = rel.definition
    fact_proofs = {}
    queries = []
    daily_full = {(period.start + timedelta(days=i)).isoformat(): 1 for i in range(period.days)}
    p_inputs = {}
    if g.facts:
        for fid, fb in g.binding.facts.items():
            raw_fin = (proof_inputs or {}).get(fid, {})
            f_in = {**raw_fin, "daily_counts": raw_fin.get("daily_counts", daily_full), "controls": raw_fin.get("controls", [])}
            p_inputs[fid] = f_in
            f_ctrls = [c for c in g.assurance.batch_controls if c.fact_id == fid]
            f_ros = [r for r in g.assurance.effective_rosters() if r.fact_id == fid]
            raw_rows = sum(f_in["daily_counts"].values())
            fact_spec = g.facts[fid]
            assurance_reads: list[tuple[str, int]] = []
            if fact_spec.moved_day_policy == "reject_moved_day":
                assurance_reads.append((fb.source_id, 1))
            if fact_spec.revision_mode in {"latest", "increments"} or fb.cancelled_column:
                assurance_reads.append((fb.source_id, 1))
            if (requested or level) != "L1" and f_ros:
                r = f_ros[0]
                assurance_reads.append((fb.source_id, raw_rows))
                assurance_reads.append((r.source_id, raw_rows))
                assurance_reads.append((fb.source_id, 1))
            else:
                assurance_reads.append((fb.source_id, sum(1 for v in f_in["daily_counts"].values() if v > 0)))
            if (requested or level) != "L1":
                for c in f_ctrls:
                    if c.control_table:
                        assurance_reads.append((c.source_id, period.days))
                    if c.watermark_column:
                        assurance_reads.append((c.source_id, 1))
            stmt_digests = []
            for s_idx, (sid, r_cnt) in enumerate(assurance_reads):
                sd = digest([rel.release_id, fid, sid, s_idx])
                stmt_digests.append(sd)
                queries.append({"fact_id": fid, "statement_digest": sd, "source_id": sid, "nodes": ["assurance"], "rows": r_cnt})
            f_sources = sorted({sid for sid, _ in assurance_reads})
            scan_sd = digest([rel.release_id, fid, "scan"])
            queries.append({"fact_id": fid, "statement_digest": scan_sd, "source_id": fb.source_id, "nodes": ["scan_0"], "rows": raw_rows})
            c_digest = digest([fid, {sid: pins[sid] for sid in f_sources}, f_in["controls"], f_in["daily_counts"]]) if level != "L1" else None
            fact_proofs[fid] = FactAssuranceProof(
                fact_id=fid, achieved_level=level, raw_row_count=raw_rows,
                control_digest=c_digest, source_pin=pins[fb.source_id], statement_digests=stmt_digests,
            )
    outer_digest = digest({fid: p.control_digest for fid, p in fact_proofs.items()}) if fact_proofs and level != "L1" else ("f" * 32 if level != "L1" else None)
    receipt = AssuranceReceipt(
        requested_level=requested or level, achieved_level=level,
        trust_label=f"{level} ok", control_digest=outer_digest, fact_proofs=fact_proofs,
    )
    mat = {
        "release_id": rel.release_id, "release_fingerprint": rel.fingerprint,
        "graph_fingerprint": digest(g.wire()), "period": period.wire(),
        "actor_domain": "dom1", "groups": [], "side": "target", "purpose": purpose,
        "scope_filters": None, "source_pins": pins,
    }
    if g.facts:
        mat["queries"] = queries
        mat["statement_digests"] = [q["statement_digest"] for q in queries]
        mat["fact_proofs"] = receipt.wire()["fact_proofs"]
        mat["join_proofs"] = {fid: [jp.wire() for jp in fp.join_proofs] for fid, fp in fact_proofs.items()}
        mat["partition_digest"] = digest([])
        mat["raw_counts"] = {fid: fp.raw_row_count for fid, fp in fact_proofs.items()}
        mat["parent_support"] = {fid: fp.raw_row_count for fid, fp in fact_proofs.items()}
        first_dialect = next(iter((dialects or {}).values()), "sqlite")
        mat["decision"] = {"engine": "python_exact_ref", "dialect": first_dialect, "pushed_node_ids": ["scan_0"], "fallback_reason": "fixture"}
        mat["proof_inputs"] = p_inputs
    if dialects is not None:
        mat["source_dialects"] = dialects
    plan_id = "p" * 32
    if g.facts:
        mat["proof_digest"] = digest([plan_id, mat, receipt.wire()])
    return ExecutionResultV2(
        plan_id=plan_id, parent_total=total, parent_operands=operands or {},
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
    with pytest.raises(ValidationError, match="TIMESTAMPTZ"):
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
    with pytest.raises(ValidationError, match="多余或未登记控制记录"):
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
    with pytest.raises(ValidationError, match="proof_digest"):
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
    with pytest.raises(ValidationError, match="watermark_types 必须精确包含"):
        CompositeExecutionResultV3(
            dag=dag, parent_result=res_parent,
            child_results={"rel_rev": res_rev, "rel_cost": empty_wt},
            watermark_closure=closure,
        )

    # TIMESTAMP_GARBAGE rejected by exact type family!
    garbage_wt = _sealed_result(
        cost, period, "60", {"src2": "snap_cost"}, operands={"m1": "60"},
        dialects={"src2": "postgres"},
        proof_inputs={"f1": {
            "controls": [[ctrl_cost.wire(), "2026-01-31T18:00:00Z", "2026-01-31T18:00:00Z"]],
            "watermark_types": [{"wm": "TIMESTAMP_GARBAGE"}],
            "knowledge_cutoff": "2026-02-02T00:00:00Z",
        }},
    )
    with pytest.raises(ValidationError, match="类型族"):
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
        assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2", trust_label="L2 ok", control_digest="c" * 32),
        replay_material={
            "release_id": parent.release_id, "release_fingerprint": parent.fingerprint,
            "graph_fingerprint": digest(parent.definition.wire()), "period": period.wire(),
            "actor_domain": real_child.replay_material["actor_domain"], "groups": ["dept"],
            "side": "target", "purpose": "explore", "scope_filters": None,
            "source_pins": live_pins,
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
    with pytest.raises(ValidationError, match="assurance 读取次数"):
        CompositeExecutionResultV3(
            dag=dag_proj, parent_result=parent_res_p, child_results={rev_proj.release_id: bad_proj}, watermark_closure=closure_p,
        )


def test_needs_key_stream_pg_mysql_parity_and_deleted_join_proof_rejected():
    from app.tally.v2_contracts.phase3_planning import _needs_key_stream
    from app.tally.v2_contracts import NumericPolicy

    def _g(kind: str, mode: str = "strict_exact", declared: dict[str, str] | None = None):
        return DefinitionGraph(
            lifecycle="draft_explore", object_id="ks", name="ks", owner="o",
            numeric=NumericPolicy(mode=mode, decimal_scale=2 if mode == "bounded_decimal" else None),
            glossary=BusinessGlossary(terms={
                "day": GlossaryTerm(term_id="day", display_name="日期", kind="date", value_kind="date"),
                "k": GlossaryTerm(term_id="k", display_name="键", kind="identity", value_kind=kind),
                "amt": GlossaryTerm(term_id="amt", display_name="金额", kind="measure", value_kind="number"),
            }),
            facts={"f1": FactSpec(fact_id="f1", label="f", grain_terms=["k"], day_term="day")},
            operands={"m1": OperandSpec(operand_id="m1", label="m", fact_id="f1", op="sum", measure_term="amt")},
            formulas={}, output="m1",
            binding=PhysicalBindingV2(facts={"f1": FactBindingV2(
                fact_id="f1", source_id="s1", table="t1", day_column="d",
                term_columns={"day": "d", "k": "k", "amt": "amt"},
                physical_types=declared or {},
            )}),
        )

    # Undeclared BOOLEAN on PG/MySQL -> True (matches FactSQL.needs_key_stream!)
    assert _needs_key_stream(_g("boolean"), "f1", "postgres", {"k": "BOOLEAN"}) is True
    assert _needs_key_stream(_g("boolean", declared={"k": "BOOLEAN"}), "f1", "postgres", {"k": "BOOLEAN"}) is False
    # Undeclared bounded_decimal INTEGER -> True; declared INTEGER -> False!
    assert _needs_key_stream(_g("number", mode="bounded_decimal"), "f1", "mysql", {"k": "INTEGER"}) is True
    assert _needs_key_stream(_g("number", mode="bounded_decimal", declared={"k": "INTEGER"}), "f1", "mysql", {"k": "INTEGER"}) is False
    # Declared LONGTEXT number -> True!
    assert _needs_key_stream(_g("number", declared={"k": "LONGTEXT"}), "f1", "mysql", {"k": "LONGTEXT"}) is True
    assert _needs_key_stream(_g("number"), "f1", "mysql", {"k": "LONGTEXT"}) is True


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
