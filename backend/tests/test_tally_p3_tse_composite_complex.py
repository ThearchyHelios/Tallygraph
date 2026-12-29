"""Phase 3 TSE matrix. Reuse the isolated Phase 2 SQLite / optional PG and MySQL fixture."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from fractions import Fraction

import pytest
from app.data import engine, table_versions
from app.data import tally_readonly as ro
from app.tally.contracts import Refusal, digest
from app.tally.tse.assurance import verify_replay_proofs
from app.tally.tse.composite import (
    execute_composite,
    execute_composite_request,
    preview_composite,
    verify_composite_replay,
)
from app.tally.tse.executor_v2 import PlanExecutor
from app.tally.tse.planning import composite_source_requirements, v2_source_requirements
from app.tally.tse.rollup import rollup_composite
from app.tally.v2_contracts import (
    CompositeExecutionResultV3,
    DefinitionGraph,
    MetricDagBundle,
    ReleaseWrapperV2,
)
from app.tally.v2_contracts.phase3_planning import _metric_dag_digest
from test_tally_p2_tse_temporal_multifact import (
    ACTOR,
    FACT_COLUMNS,
    PERIOD,
    graph,
    leaf,
    request,
)
from test_tally_p2_tse_temporal_multifact import db as db  # noqa: PLC0414 - re-export the shared pytest fixture

AS_OF = "2026-01-04T02:00:00+00:00"


def _op(name, term="amount", **changes):
    return {"operand_id": name, "op": name, "measure_term": term, "label": name, "fact_id": "orders"} | changes


def _definition(db, *operands, numeric=None, terms=None, types=None, missing="structural_zero", **options):
    data = graph(db, missing=missing, **options).wire()
    data["binding"]["facts"]["orders"]["cancelled_column"] = None
    if numeric:
        data["numeric"] = numeric
    for name, kind in (terms or {}).items():
        data["glossary"]["terms"][name] = {
            "term_id": name,
            "display_name": name,
            "kind": "attribute",
            "value_kind": kind,
        }
        data["binding"]["facts"]["orders"]["term_columns"][name] = name
    data["binding"]["facts"]["orders"]["physical_types"] = types or {}
    if operands:
        data["operands"] = {op["operand_id"]: op for op in operands}
        data["output"] = operands[0]["operand_id"]
        if len(operands) > 1:
            data.update(
                formulas={
                    "total": {"node_id": "total", "op": "add", "label": "Total", "inputs": list(data["operands"])}
                },
                output="total",
            )
    return DefinitionGraph.model_validate(data)


def _release(name, graph):
    graph = DefinitionGraph.model_validate(graph.wire() | {"object_id": name})
    return ReleaseWrapperV2(
        release_id=name, definition=graph, space_id=graph.space_id, version=1, fingerprint=digest(graph.wire())
    )


def _formula(name, op, *inputs):
    return {"node_id": name, "op": op, "label": name, "inputs": list(inputs)}


def _parent(name, refs, *nodes, local=None):
    first = next(iter(refs.values())).definition
    data = (
        local.wire()
        if local
        else {
            "object_id": name,
            "name": name,
            "owner": "finance",
            "glossary": {"terms": {}},
            "binding": {"calendar": first.binding.calendar.wire()},
        }
    )
    formulas = {}
    for node, child in refs.items():
        pin = {
            "object_id": child.definition.object_id,
            "release_id": child.release_id,
            "version": child.version,
            "fingerprint": child.fingerprint,
        }
        formulas[node] = _formula(node, "metric_ref") | {"metric_ref": pin}
    formulas.update({n["node_id"]: n for n in nodes})
    data.update(object_id=name, formulas=formulas, output=next(reversed(formulas)))
    return _release(name, DefinitionGraph.model_validate(data))


def _bundle(root, *children):
    releases = {c.release_id: c for c in children}
    order = list(releases)
    return MetricDagBundle(
        parent_release=root,
        resolved_releases=releases,
        topological_releases=order,
        dependency_digest=_metric_dag_digest(root, releases, order),
    )


async def _settlements(db):
    mark = db.stamp("2026-01-03 22:00:00")
    early, late = db.stamp("2026-01-03 22:30:00"), db.stamp("2026-01-04 01:00:00")
    await db.execute(
        "CREATE TABLE {returns_n} (wm {clock}, closed_at {clock}, later {clock})",
        f"INSERT INTO {{returns_n}} VALUES ({mark}, {early}, {late})",
    )


def _closed(db, graph, *, later=False, source="sales"):
    data = graph.wire()
    data["assurance"]["batch_controls"] = [
        {
            "source_id": source,
            "fact_id": "orders",
            "table": db.tables["returns_n"],
            "watermark_column": "wm",
            "watermark_closed_at_col": "later" if later else "closed_at",
            "max_lateness_minutes": 30,
        }
    ]
    return DefinitionGraph.model_validate(data)


def _ratio(db):
    rev = _release("rev", _closed(db, _definition(db, _op("sum")), later=True))
    cost = _release(
        "cost", _closed(db, _definition(db, _op("count", None, where=leaf("channel", "eq", "online"))), source="people")
    )
    root = _parent(
        "margin",
        {"sales": rev, "costs": cost, "again": rev},
        _formula("net", "subtract", "sales", "costs"),
        _formula("rate", "divide", "net", "again"),
    )
    return _bundle(root, cost, rev)


def _offline(monkeypatch):
    def no_db(*a, **kw):
        pytest.fail("offline replay attempted a business read")

    monkeypatch.setattr(ro, "batch", no_db)
    monkeypatch.setattr(engine, "stream_tally_query", no_db)


@pytest.mark.parametrize("side", ["target", "reference", "trial"])
async def test_shared_release_two_controls_exact_formula_display_and_offline_replay(db, side, monkeypatch):
    await _settlements(db)
    dag = _ratio(db)
    q = request(
        release_id="margin",
        as_of=AS_OF,
        purpose="report",
        query_budget=6,
        reference_period=PERIOD,
        period=PERIOD if side != "reference" else {"start": "2026-02-01", "end": "2026-02-02"},
        scope_filters=leaf("amount", "gt", 0),
        display={"limit": 1, "order_by": "value_asc"},
    )
    ex = await db.executor(cross=True)
    assert v2_source_requirements(dag) == {"sales": None, "people": None}
    assert list(preview_composite(dag, q, executor=ex, side=side)) == ["cost", "rev"]
    seen = []
    original = PlanExecutor.run

    async def count(self, graph, req, **kw):
        seen.append((req.release_id, self.actor_domain))
        return await original(self, graph, req, **kw)

    monkeypatch.setattr(PlanExecutor, "run", count)
    result = await execute_composite(dag, q, executor=ex, side=side)
    assert seen == [("cost", ex.actor_domain), ("rev", ex.actor_domain)]
    assert result.reused_child_aliases == {"margin:sales": "rev"}
    assert list(result.child_results) == ["cost", "rev"]
    parent, closure = result.parent_result, result.watermark_closure
    assert parent.parent_total == "59/60" and not parent.parent_operands
    assert parent.replay_material["metric_ref_values"] == {"sales": "60", "again": "60", "costs": "1"}
    assert parent.replay_material["source_pins"] == ex.source_pins
    assert parent.replay_material["retain_parent_total"] and len(parent.replay_material["dependency_queries"]) == 6
    assert [(row["region"], row["value"]) for row in parent.full_partitions] == [("A", "1"), ("B", "19/20")]
    assert parent.displayed_rows == [parent.full_partitions[1]]
    assert parent.hidden_net == {"masked_members": 1, "operands": {}}
    assert closure.minimum_achieved_level == "L2" and not closure.incomplete_watermarks
    assert closure.common_watermark == datetime(2026, 1, 3, 22, 30, tzinfo=UTC)
    assert closure.dependencies[1].latest_closed_watermark == datetime(2026, 1, 4, 1, tzinfo=UTC)
    with pytest.raises(Refusal) as exc:
        rollup_composite(result)
    assert exc.value.code == "non_additive"
    _offline(monkeypatch)
    wire = CompositeExecutionResultV3.model_validate_json(result.model_dump_json())
    verify_composite_replay(wire, q, side=side)


async def test_nested_hybrids_shared_leaf_aliases_incomplete_marks_and_conservation(db, monkeypatch):
    await _settlements(db)
    base = _definition(db, _op("sum"))
    rev = _release("rev", _closed(db, base))
    hybrid = _parent("hyb", {"r": rev}, _formula("out", "add", "sum", "r"), local=base)
    middle = _parent("mid", {"h": hybrid, "r": rev}, _formula("out", "subtract", "h", "r"))
    root = _parent(
        "root", {"h": hybrid, "m": middle}, _formula("out", "add", "sum", "h", "m"), local=_closed(db, base, later=True)
    )
    dag = _bundle(root, rev, hybrid, middle)
    ex = await db.executor()
    q = request(release_id="root", as_of=AS_OF, display={"order_by": "contribution_abs_desc", "limit": 1})
    result = await execute_composite(dag, q, executor=ex)
    parent = result.parent_result
    assert set(result.hybrid_local_results) == {"hyb", "root"}
    assert result.reused_child_aliases == {"mid:r": "rev", "root:h": "hyb"}
    assert result.hybrid_local_results["root"].assurance.fact_proofs == parent.assurance.fact_proofs
    assert result.child_results["hyb"].parent_total == "120"
    assert rollup_composite(result) == parent.parent_total == "240"
    assert parent.displayed_rows[0]["value"] == "160" and parent.hidden_net["contribution"] == "80"
    assert result.watermark_closure.incomplete_watermarks == ["hyb", "mid"]
    assert result.watermark_closure.common_watermark is None
    assert len(parent.replay_material["dependency_queries"]) == 9
    assert set(result.replay_displays) == {"rev", "hyb", "root"}
    _offline(monkeypatch)
    verify_composite_replay(result, q)
    result.hybrid_local_results["root"].parent_operands["sum"] = "45"
    with pytest.raises(Refusal, match="核验"):
        verify_composite_replay(result, q)


async def test_offline_tampering_and_request_rebinding(db, monkeypatch):
    await _settlements(db)
    q = request(release_id="margin", as_of=AS_OF)
    result = await execute_composite(_ratio(db), q, executor=await db.executor(cross=True))
    _offline(monkeypatch)
    verify_composite_replay(result, q)
    for change in (
        lambda c: c.reused_child_aliases.clear(),
        lambda c: setattr(c.child_results["cost"], "parent_total", "5"),
        lambda c: c.child_results["rev"].replay_material["source_pins"].update(sales="new"),
        lambda c: c.child_results["rev"].replay_material["proof_inputs"]["orders"]["controls"].clear(),
        lambda c: c.child_results["rev"].full_partitions[0].update(value="0"),
        lambda c: c.parent_result.replay_material["metric_ref_values"].update(sales="100"),
        lambda c: c.parent_result.full_partitions.clear(),
        lambda c: c.parent_result.displayed_rows.clear(),
        lambda c: setattr(c.watermark_closure.dependencies[0], "latest_closed_watermark", None),
        lambda c: setattr(c.watermark_closure, "common_watermark", None),
        lambda c: c.child_results["rev"].replay_material.update(proof_digest="1" * 64),
        lambda c: c.parent_result.replay_material.update(actor_domain="other"),
        lambda c: c.parent_result.replay_material["dependency_queries"].pop(),
        lambda c: c.dag.topological_releases.reverse(),
    ):
        copy = result.model_copy(deep=True)
        change(copy)
        with pytest.raises(Refusal) as error:
            verify_composite_replay(copy, q)
        assert error.value.code == "replay_proof"
    for changes in (
        {"release_id": "other"},
        {"as_of": None},
        {"groups": []},
        {"purpose": "report"},
        {"display": {"limit": 1}},
        {"requested_assurance": "L1"},
        {"requested_assurance": "L3"},
        {"query_budget": 5},
    ):
        with pytest.raises(Refusal):
            verify_composite_replay(result, request(**(q.wire() | changes)))
    with pytest.raises(Refusal):
        verify_composite_replay(result, q, side="trial")


async def _parity(db, definition, q=None, *, decision="sql_pushdown", error=None):
    q = q or request()
    ex = await db.executor()
    results = []
    for reference in (False, True):
        if error:
            with pytest.raises(Refusal) as refusal:
                await ex.run(definition, q, force_reference_engine=reference)
            assert refusal.value.code == error
            continue
        result = await ex.run(definition, q, force_reference_engine=reference)
        assert result.replay_material["decision"]["engine"] == ("python_exact_ref" if reference else decision)
        verify_replay_proofs(definition, q, result)
        results.append(result)
    if results:
        left, right = results
        assert left.model_dump(exclude={"plan_id", "replay_material"}) == right.model_dump(
            exclude={"plan_id", "replay_material"}
        )
        return left


async def _measures(db):
    # Both a literal "0" and SQL NULL occur. Native text equality would merge
    # A/a, accents or padding on at least one of the live engines.
    collation = {"sqlite": " COLLATE NOCASE", "mysql": " COLLATE utf8mb4_general_ci", "postgres": ""}[db.dialect]
    decimal = "TEXT" if db.dialect == "sqlite" else "DECIMAL(20,4)"
    await db.execute(
        "INSERT INTO {orders} (d,k,region,amount,channel) VALUES "
        "('2026-01-01',4,'A',40,'other'),('2026-01-02',5,'B',NULL,'store'),"
        "('2026-01-03',6,'A',NULL,'store'),('2026-01-01',7,'A',-10,'online'),"
        "('2026-01-02',8,'B',70,'other'),('2026-01-03',9,'A',30,'online')",
        "UPDATE {orders_n} SET n=3",
        "ALTER TABLE {orders} ADD tag VARCHAR(16)" + collation,
        "ALTER TABLE {orders} ADD padded CHAR(5)",
        "ALTER TABLE {orders} ADD flag BOOLEAN",
        "ALTER TABLE {orders} ADD spelling VARCHAR(20)",
        "ALTER TABLE {orders} ADD measured " + decimal,
        "UPDATE {orders} SET tag=CASE k WHEN 1 THEN 'A' WHEN 2 THEN 'a' WHEN 3 THEN 'A ' WHEN 4 THEN '0' "
        "WHEN 7 THEN 'á' WHEN 8 THEN 'a' WHEN 9 THEN '0' END, "
        "flag=CASE WHEN k IN (5,6) THEN NULL WHEN region='A' THEN TRUE ELSE FALSE END,"
        "spelling=CASE k WHEN 1 THEN '1.0' WHEN 2 THEN '1.00' WHEN 3 THEN '1' WHEN 4 THEN '0' "
        "WHEN 7 THEN '-1.005' WHEN 8 THEN '0.005' WHEN 9 THEN '10.019' END",
        "UPDATE {orders} SET padded=tag, measured="
        + ("CAST(spelling AS DECIMAL(20,4))" if db.dialect != "sqlite" else "spelling"),
    )


@pytest.mark.parametrize("kind", ["text", "code", "identity", "boolean", "number", "padded", "spelling"])
@pytest.mark.parametrize("missing", ["skip", "zero", "reject"])
async def test_typed_distinct_native_collation_padding_and_null_policy(db, kind, missing):
    await _measures(db)
    term = {"boolean": "flag", "number": "amount", "padded": "padded", "spelling": "spelling"}.get(kind, "tag")
    types = {}
    if kind == "boolean":
        types[term] = "TINYINT(1)" if db.dialect == "mysql" else "BOOLEAN"
    terms = {term: {"padded": "code", "spelling": "number"}.get(kind, kind)}
    definition = _definition(db, _op("distinct", term, missing=missing), terms=terms, types=types)
    result = await _parity(
        db,
        definition,
        error="null_value" if missing == "reject" else None,
        decision="hybrid_streaming" if kind == "spelling" else "sql_pushdown",
    )
    if result:
        expected = {"number": 6, "boolean": 2, "padded": 4}.get(kind, 5)
        if missing == "zero" and kind not in {"spelling", "boolean"}:
            expected += 1
        assert result.parent_total == str(expected)
        if kind == "boolean":
            assert [r["value"] for r in result.full_partitions] == ["2" if missing == "zero" else "1", "1"]


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("missing", ["skip", "zero"])
async def test_exact_decimal_numeric_equivalence_average_and_extremes(db, bounded, missing):
    await _measures(db)
    spec = {"mode": "bounded_decimal", "decimal_scale": 2} if bounded else None
    definition = _definition(
        db,
        *[_op(op, "measured", missing=missing) for op in ("sum", "avg", "min", "max", "distinct")],
        numeric=spec,
        terms={"measured": "number"},
    )
    native = bounded if db.dialect == "sqlite" else not bounded
    result = await _parity(db, definition, decision="sql_pushdown" if native else "hybrid_streaming")
    total = Fraction("12.02" if bounded else "12.019")
    assert result.parent_operands == {
        "sum": str(total),
        "avg": str(total / (7 if missing == "skip" else 9)),
        "min": "-1" if bounded else "-201/200",
        "max": "501/50" if bounded else "10019/1000",
        "distinct": "4" if bounded else "5",
    }


@pytest.mark.parametrize("missing", ["skip", "zero", "reject"])
@pytest.mark.parametrize("domain", ["signed", "nonnegative", "positive"])
async def test_avg_fraction_domain_and_missing(db, domain, missing):
    await _measures(db)
    where = None if domain == "signed" else leaf("id", "ne", "7")
    definition = _definition(db, _op("avg", missing=missing, domain=domain, where=where))
    error = (
        "null_value" if missing == "reject" else "value_domain" if domain == "positive" and missing == "zero" else None
    )
    result = await _parity(db, definition, error=error)
    if result:
        total, n = (190, 7) if domain == "signed" else (200, 6)
        assert result.parent_total == str(Fraction(total, n + (2 if missing == "zero" else 0)))


async def test_shared_scan_independent_conditions_all_six_operations(db):
    await _measures(db)
    definition = _definition(
        db,
        _op("sum", where=leaf("amount", "gt", 0)),
        _op("count", None, where=leaf("channel", "eq", "store")),
        _op("distinct", "tag", where=leaf("tag", "present")),
        _op("avg", missing="skip"),
        _op("min", where=leaf("channel", "ne", "other"), missing="skip"),
        _op("max", where=leaf("amount", "lt", 70)),
        terms={"tag": "code"},
    )
    result = await _parity(db, definition)
    assert result.parent_operands == {
        "sum": "200",
        "count": "4",
        "distinct": "5",
        "avg": "190/7",
        "min": "-10",
        "max": "40",
    }
    assert [r["avg"] for r in result.full_partitions] == ["20", "45"]
    queries = result.replay_material["queries"]
    assert len(queries) == 3 and queries[-1]["nodes"] == ["scan_0", "aggregate_0"] and queries[-1]["rows"] == 3


async def test_latest_resets_old_conflict_but_never_breaks_winning_ties(db):
    await db.execute(
        "INSERT INTO {orders} (d,k,region,amount) VALUES ('2026-01-01',4,'A',90),('2026-01-03',5,'A',30)",
        "UPDATE {orders_n} SET n=2 WHERE d!='2026-01-02'",
    )
    definition = _definition(db, _op("latest"))
    result = await _parity(db, definition, decision="hybrid_streaming")
    assert result.parent_total == "30" and [r["value"] for r in result.full_partitions] == ["30", "20"]
    await db.execute("UPDATE {orders} SET amount=31 WHERE k=5")
    await _parity(db, definition, error="ambiguous_latest")


@pytest.mark.parametrize("operation", ["min", "max", "avg", "latest", "distinct"])
async def test_all_missing_skip_and_empty_filtered_state(db, operation):
    await db.execute("UPDATE {orders} SET amount=NULL")
    await _parity(db, _definition(db, _op(operation, missing="skip")), error="all_missing")
    definition = _definition(db, _op(operation, where=leaf("amount", "present")))
    result = await _parity(db, definition, error=None if operation == "distinct" else "empty_state")
    if result:
        assert result.parent_total == "0"


async def test_l3_roster_mixed_levels_and_unified_pins_across_hybrid(db, tmp_path):
    path = tmp_path / "roster.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE due(d DATE, k TEXT)")
        conn.executemany("INSERT INTO due VALUES (?, ?)", [(f"2026-01-0{i}", str(i)) for i in range(1, 4)])
    conn.close()
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    sources = await db.sources(cross=True)
    sources["due"] = table_versions.SourceView(
        id="due", name="Due", database=str(path), snapshot_id="due-v1", expected_sha256=sha
    )
    data = _definition(db, _op("sum"), roles=[("dept", "static")], cross=True).wire()
    data["assurance"] = {
        "minimum_publish_level": "L3",
        "rosters": [
            {
                "fact_id": "orders",
                "source_id": "due",
                "table": "due",
                "snapshot_id": "due-v1",
                "day_column": "d",
                "key_columns": ["k"],
                "content_digest": sha,
                "independent_attested": True,
            }
        ],
    }
    base = _release("rostered", DefinitionGraph.model_validate(data))
    other = _release("dated", _definition(db, _op("count", None)))
    local = _definition(db, _op("sum"))
    root = _parent("root", {"a": base, "b": other}, _formula("out", "add", "a", "b", "sum"), local=local)
    dag = _bundle(root, base, other)
    assert composite_source_requirements(dag) == {"sales": None, "people": None, "due": "due-v1"}
    ex = PlanExecutor(sources, principal=ACTOR)
    q = request(release_id="root", requested_assurance="L1", groups=[])
    result = await execute_composite(dag, q, executor=ex)
    assert result.parent_result.parent_total == "123"
    assert result.child_results["rostered"].assurance.achieved_level == "L3"
    assert result.watermark_closure.minimum_achieved_level == result.parent_result.assurance.achieved_level == "L2"
    assert result.watermark_closure.incomplete_watermarks == ["dated", "rostered"]
    assert result.parent_result.replay_material["source_pins"] == ex.source_pins
    assert result.hybrid_local_results["root"].replay_material["source_pins"] == {"sales": ex.source_pins["sales"]}
    verify_composite_replay(result, q)


async def test_l1_draft_does_not_advance_a_watermark_from_unused_controls(db):
    # Deliberately omit the physical control table. L1 never executes the watermark.
    graph = _closed(db, _definition(db, _op("sum")))
    graph.lifecycle = "draft_explore"
    child = _release("child", graph)
    parent = _parent("parent", {"one": child})
    parent.definition.lifecycle = "draft_explore"
    dag = _bundle(_release("parent", parent.definition), child)
    q = request(release_id="parent", requested_assurance="L1")
    result = await execute_composite(dag, q, executor=await db.executor())
    assert result.watermark_closure.common_watermark is None
    assert result.watermark_closure.incomplete_watermarks == ["child"]
    assert result.watermark_closure.minimum_achieved_level == "L1"
    verify_composite_replay(result, q)


async def test_conflicting_fixed_snapshots_are_rejected_before_opening_sources(db, monkeypatch):
    first, second = _definition(db), _definition(db)
    first.binding.facts["orders"].snapshot_id = "before"
    second.binding.facts["orders"].snapshot_id = "after"
    child = _release("child", first)
    parent = _parent("parent", {"one": child}, _formula("out", "add", "orders", "one"), local=second)
    dag = _bundle(parent, child)
    ex = await db.executor()
    _offline(monkeypatch)
    with pytest.raises(Refusal) as refused:
        await execute_composite(dag, request(release_id="parent"), executor=ex)
    assert refused.value.code == "version_conflict"


async def test_group_intersection_preserves_independent_total_and_refuses_partial_rollup(db):
    full = _release("full", _definition(db, _op("sum")))
    data = _definition(db, _op("sum")).wire()
    data["facts"]["orders"]["population"] = leaf("region", "eq", "A")
    part = _release("part", DefinitionGraph.model_validate(data))
    parent = _parent("root", {"a": full, "b": part}, _formula("out", "add", "a", "b"))
    q = request(release_id="root")
    result = await execute_composite(_bundle(parent, part, full), q, executor=await db.executor())
    assert result.parent_result.parent_total == "100"
    assert [r["value"] for r in result.parent_result.full_partitions] == ["80"]
    assert not result.parent_result.replay_material["partition_complete"]
    with pytest.raises(Refusal) as refused:
        rollup_composite(result)
    assert refused.value.code == "partition_gap"
    verify_composite_replay(result, q)


@pytest.mark.parametrize("missing", ["structural_zero", "unknown"])
@pytest.mark.parametrize("op", ["distinct", "avg", "min", "max", "latest"])
async def test_multifact_missing_groups_never_invent_nonempty_states(db, op, missing):
    await db.execute(
        "CREATE TABLE {returns} " + FACT_COLUMNS,
        "INSERT INTO {returns} SELECT * FROM {orders}",
        "UPDATE {returns} SET region='C'",
        "CREATE TABLE {returns_n} (d DATE, n INTEGER)",
        "INSERT INTO {returns_n} SELECT * FROM {orders_n}",
    )
    data = graph(db, n_facts=2, missing=missing).wire()
    for operand in data["operands"].values():
        operand.update(op=op)
    definition = DefinitionGraph.model_validate(data)
    allowed = op == "distinct" and missing == "structural_zero"
    result = await _parity(db, definition, error=None if allowed else "missing_fact")
    if allowed:
        assert [r["value"] for r in result.full_partitions] == ["2", "1", "-3"]
        assert result.parent_operands == {"orders": "3", "returns": "3"}


@pytest.mark.parametrize("resource", ["row_budget", "query_budget"])
async def test_budget_shared_across_all_releases_including_proof_reads(db, resource):
    await _settlements(db)
    q = request(release_id="margin", as_of=AS_OF)
    ex = PlanExecutor(
        await db.sources(cross=True),
        principal=ACTOR,
        query_budget=5 if resource == "query_budget" else 6,
        row_budget=13,
    )
    with pytest.raises(Refusal) as error:
        await execute_composite(_ratio(db), q, executor=ex)
    assert error.value.code == resource


async def test_batched_composite_exact_large_grouped_observation_and_replay(db, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncResult

    n = 10_003
    await _settlements(db)
    await db.execute("DELETE FROM {orders}")
    stamp = db.stamp("2026-01-03 04:00:00")
    values = [(i, f"g{i % 17:02}", i % 101 + 1, f"x{i % 97}") for i in range(n)]
    for start in range(0, n, 512):
        rows = ",".join(
            f"('2026-01-0{i % 3 + 1}',{i},'{group}',{x},'{tag}',{stamp})"
            for i, group, x, tag in values[start : start + 512]
        )
        await db.execute("INSERT INTO {orders} (d,k,region,amount,channel,known) VALUES " + rows)

    def expected(xs):
        total = sum(x for _, _, x, _ in xs)
        return {"sum": str(total), "avg": str(Fraction(total, len(xs))), "distinct": str(len({r[3] for r in xs}))}

    def bundle(*additional):
        graph = _definition(db, _op("sum"), _op("avg"), _op("distinct", "channel"), *additional)
        child = _release("stats", _closed(db, graph))
        return _bundle(_parent("root", {"one": child, "two": child}, _formula("out", "add", "one", "two")), child)

    fetch_sizes = []
    original = AsyncResult.yield_per

    def watch(cursor, size):
        fetch_sizes.append(size)
        return original(cursor, size)

    monkeypatch.setattr(AsyncResult, "yield_per", watch)
    q = request(release_id="root", as_of=AS_OF, display={"limit": 2, "order_by": "value_desc"}, query_budget=3)
    ex = PlanExecutor(await db.sources(), principal=ACTOR, row_budget=n + 4)
    dag = bundle()
    pushed = await execute_composite(dag, q, executor=ex)
    streamed = await execute_composite(dag, q, executor=ex, force_reference_engine=True)
    hybrid = await execute_composite(bundle(_op("latest", where=leaf("amount", "eq", 1))), q, executor=ex)
    assert fetch_sizes and set(fetch_sizes) == {512}
    assert pushed.parent_result.full_partitions == streamed.parent_result.full_partitions
    assert pushed.watermark_closure == streamed.watermark_closure
    assert pushed.watermark_closure.common_watermark == datetime(2026, 1, 3, 22, 30, tzinfo=UTC)
    assert len(pushed.parent_result.displayed_rows) == 2 and len(pushed.parent_result.full_partitions) == 17
    _offline(monkeypatch)
    for result, decision in ((pushed, "sql_pushdown"), (streamed, "python_exact_ref"), (hybrid, "hybrid_streaming")):
        child = result.child_results["stats"]
        extra = {"latest": "1"} if result is hybrid else {}
        assert child.parent_operands == expected(values) | extra
        assert Fraction(result.parent_result.parent_total) == 2 * sum(map(Fraction, child.parent_operands.values()))
        assert child.replay_material["decision"]["engine"] == decision
        assert child.replay_material["raw_counts"] == {"orders": n}
        assert [r["rows"] for r in result.parent_result.replay_material["dependency_queries"]] == [
            3,
            1,
            18 if result is pushed else n,
        ]
        for row in child.full_partitions:
            assert row["operands"] == expected([v for v in values if v[1] == row["region"]]) | extra
        verify_composite_replay(result, q)


@pytest.mark.parametrize("scale", [None, 3])
async def test_wide_exact_sum_and_average_do_not_overflow_or_round(db, scale):
    big = 4_100_000_000_000_000_001
    await db.execute(
        "ALTER TABLE {orders} ADD wide BIGINT",
        f"UPDATE {{orders}} SET wide={big}",
        f"UPDATE {{orders}} SET wide={big + 1} WHERE k=2",
    )
    policy = {"mode": "bounded_decimal", "decimal_scale": scale} if scale else {}
    definition = _definition(
        db, _op("sum", "wide"), _op("avg", "wide"), _op("distinct", "wide"), numeric=policy, terms={"wide": "number"}
    )
    expected = "hybrid_streaming" if scale or db.dialect == "sqlite" else "sql_pushdown"
    result = await _parity(db, definition, decision=expected)
    assert result.parent_operands == {"sum": str(3 * big + 1), "avg": f"{3 * big + 1}/3", "distinct": "2"}
    if db.dialect == "sqlite":
        assert result.replay_material["proof_inputs"]["orders"]["sqlite_scaled_bits"] >= 62
        assert len(result.replay_material["queries"]) == 3


async def test_boolean_text_zero_uses_false_not_a_third_value(db):
    physical = "VARCHAR(8)" + (" CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci" if db.dialect == "mysql" else "")
    await db.execute(
        "ALTER TABLE {orders} ADD bool_text " + physical,
        "UPDATE {orders} SET bool_text=CASE k WHEN 1 THEN 'FALSE' WHEN 2 THEN 'True' END",
    )
    definition = _definition(
        db, _op("distinct", "bool_text", missing="zero"), terms={"bool_text": "boolean"}, types={"bool_text": physical}
    )
    result = await _parity(db, definition)
    assert result.parent_total == "2"
    assert [r["value"] for r in result.full_partitions] == ["1", "1"]


async def test_filtered_positive_hybrid_zero_and_division_undefined_only_on_that_group(db):
    child = _release("rev", _definition(db, _op("sum")))
    local = _definition(db, _op("sum", where=leaf("channel", "eq", "online"), domain="positive"))
    root = _parent("root", {"r": child}, _formula("out", "divide", "r", "sum"), local=local)
    q = request(release_id="root")
    result = await execute_composite(_bundle(root, child), q, executor=await db.executor())
    assert result.parent_result.parent_total == "3"
    assert [r["value"] for r in result.parent_result.full_partitions] == [None, "1"]
    verify_composite_replay(result, q)
    local = _definition(db, _op("sum", where=leaf("channel", "eq", "nowhere"), domain="positive"))
    invalid = _parent("root", {"r": child}, _formula("out", "divide", "r", "sum"), local=local)
    with pytest.raises(Refusal) as failure:
        await execute_composite(_bundle(invalid, child), q, executor=await db.executor())
    assert failure.value.code == "denominator_domain"


async def test_host_entry_resolves_and_opens_each_source_once_with_one_cutoff(db, monkeypatch):
    await _settlements(db)
    sources = await db.sources(cross=True)
    ex = PlanExecutor(sources, principal=ACTOR)
    dag, q = _ratio(db), request(release_id="margin")
    fetched, opened = [], []
    original = ro.batch

    class Session:
        async def get(self, model, sid, **options):
            fetched.append(sid)
            return sources[sid]

    def batch(source, seconds):
        opened.append(source.id)
        return original(source, seconds)

    monkeypatch.setattr(ro, "batch", batch)
    result = await execute_composite_request(Session(), ACTOR, dag, q, source_pins=ex.source_pins)
    assert fetched == opened == ["sales", "people"]
    assert (
        len({r.replay_material["proof_inputs"]["orders"]["knowledge_cutoff"] for r in result.child_results.values()})
        == 1
    )
    verify_composite_replay(result, q)
    with pytest.raises(Refusal) as refusal:
        await execute_composite_request(Session(), ACTOR, dag, q, source_pins=ex.source_pins | {"sales": "other"})
    assert refusal.value.code == "source_changed" and len(opened) == 2


@pytest.mark.parametrize("rounding", ["HALF_EVEN", "HALF_UP"])
async def test_float_ingest_quantizes_before_membership_and_exact_average(db, rounding):
    physical = {"sqlite": "REAL", "postgres": "DOUBLE PRECISION", "mysql": "DOUBLE"}[db.dialect]
    await db.execute(
        "ALTER TABLE {orders} ADD observed " + physical,
        "UPDATE {orders} SET observed=CASE k WHEN 1 THEN 0.125 WHEN 2 THEN 0.135 ELSE 0.14 END",
    )
    definition = _definition(
        db,
        _op("avg", "observed"),
        _op("distinct", "observed"),
        _op("sum", "observed", where=leaf("observed", "gt", "0.125")),
        terms={"observed": "number"},
        numeric={"mode": "bounded_decimal", "decimal_scale": 2, "rounding": rounding},
    )
    result = await _parity(db, definition, decision="sql_pushdown" if db.dialect == "sqlite" else "hybrid_streaming")
    assert result.parent_operands == {
        "avg": "2/15" if rounding == "HALF_EVEN" else "41/300",
        "distinct": "2",
        "sum": "7/25" if rounding == "HALF_EVEN" else "41/100",
    }


async def test_date_and_fractional_closures_propagate_through_intermediate_composites(db):
    await _settlements(db)
    await db.execute("CREATE TABLE {capacity_n} (wm DATE)", "INSERT INTO {capacity_n} VALUES ('2026-01-03')")
    # A DATE means the next business cut in the common calendar. SQLite can
    # additionally retain a sub-microsecond tail that must never round up.
    if db.dialect == "sqlite":
        await db.execute("UPDATE {returns_n} SET closed_at='2026-01-03T22:30:00.123456999Z'")
    base = _definition(db, _op("sum"))
    data = base.wire()
    data["assurance"]["batch_controls"] = [
        {"source_id": "sales", "fact_id": "orders", "table": db.tables["capacity_n"], "watermark_column": "wm"}
    ]
    dated = _release("dated", DefinitionGraph.model_validate(data))
    instant = _release("instant", _closed(db, base))
    mid = _parent(
        "middle",
        {"a": instant, "b": dated},
        _formula("both", "add", "sum", "a", "b"),
        local=_closed(db, base, later=True),
    )
    root = _parent("root", {"m": mid})
    dag = _bundle(root, instant, dated, mid)
    q = request(release_id="root", as_of=AS_OF)
    result = await execute_composite(dag, q, executor=await db.executor())
    cut = datetime(2026, 1, 3, 22, tzinfo=UTC)
    stamps = [p.latest_closed_watermark for p in result.watermark_closure.dependencies]
    assert stamps == [cut.replace(minute=30, microsecond=123456 if db.dialect == "sqlite" else 0), cut, cut]
    assert result.watermark_closure.common_watermark == cut
    verify_composite_replay(result, q)


@pytest.mark.parametrize("missing", ["zero", "skip", "reject"])
async def test_latest_null_policy_is_applied_before_winning_day_selection(db, missing):
    await db.execute("UPDATE {orders} SET amount=NULL WHERE k=3")
    result = await _parity(
        db,
        _definition(db, _op("latest", missing=missing)),
        decision="hybrid_streaming",
        error="null_value" if missing == "reject" else None,
    )
    if result:
        assert result.parent_total == ("20" if missing == "skip" else "0")
        assert [r["value"] for r in result.full_partitions] == ["10" if missing == "skip" else "0", "20"]
