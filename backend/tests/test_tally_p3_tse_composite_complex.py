"""Phase 3 TSE matrix. Reuse the isolated Phase 2 SQLite / optional PG and MySQL fixture."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from fractions import Fraction
from types import SimpleNamespace

import pytest
from app.data import engine, table_versions
from app.data import tally_readonly as ro
from app.tally.contracts import Refusal, digest
from app.tally.tse.assurance import proof_material, verify_replay_proofs
from app.tally.tse.composite import (
    _assemble,
    execute_composite,
    execute_composite_request,
    preview_composite,
    verify_composite_replay,
)
from app.tally.tse.executor_v2 import PlanExecutor
from app.tally.tse.planning import composite_source_requirements, v2_source_requirements
from app.tally.tse.rollup import rollup_composite, verify_reductions
from app.tally.v2_contracts import (
    AssuranceReceipt,
    CompositeExecutionResultV3,
    DefinitionGraph,
    ExecutionResultV2,
    MetricDagBundle,
    ReleaseWrapperV2,
)
from app.tally.v2_contracts.phase3_planning import _metric_dag_digest
from pydantic import ValidationError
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
    assert (
        not {"parent_has_local_facts", "parent_local_watermark", "parent_local_achieved_level"} & closure.wire().keys()
    )
    assert closure.common_watermark == datetime(2026, 1, 3, 22, 30, tzinfo=UTC)
    assert closure.dependencies[1].latest_closed_watermark == datetime(2026, 1, 4, 1, tzinfo=UTC)
    with pytest.raises(Refusal) as exc:
        rollup_composite(result)
    assert exc.value.code == "non_additive"
    _offline(monkeypatch)
    wire = CompositeExecutionResultV3.model_validate_json(result.model_dump_json())
    verify_composite_replay(wire, q, side=side)


@pytest.mark.parametrize("local_mode", ["dated", "earlier", "draft"])
async def test_hybrid_root_local_evidence_participates_in_closure(db, local_mode):
    await _settlements(db)
    base = _definition(db, _op("sum"))
    child = _release("child", _closed(db, base, later=True))
    local = base if local_mode == "dated" else _closed(db, base)
    if local_mode == "draft":
        local.lifecycle = "draft_explore"
    root = _parent("root", {"c": child}, _formula("out", "add", "c", "sum"), local=local)
    q = request(release_id="root", as_of=AS_OF, requested_assurance="L1")
    result = await execute_composite(_bundle(root, child), q, executor=await db.executor())
    closure = result.watermark_closure
    assert closure.parent_has_local_facts and closure.dependencies[0].achieved_level == "L2"
    assert closure.dependencies[0].latest_closed_watermark == datetime(2026, 1, 4, 1, tzinfo=UTC)
    level = "L1" if local_mode == "draft" else "L2"
    assert closure.minimum_achieved_level == closure.parent_local_achieved_level == level
    expected = datetime(2026, 1, 3, 22, 30, tzinfo=UTC) if local_mode == "earlier" else None
    assert closure.common_watermark == closure.parent_local_watermark == expected
    assert closure.incomplete_watermarks == ([] if expected else ["root"])
    verify_composite_replay(result, q)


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
        assert left.replay_material["parent_digest"] == right.replay_material["parent_digest"] == _parent_digest(left)
        assert left.replay_material.get("reduction_states") == right.replay_material.get("reduction_states")
        assert left.model_dump(exclude={"plan_id", "replay_material"}) == right.model_dump(
            exclude={"plan_id", "replay_material"}
        )
        return left


def _parent_digest(result):
    return digest([result.parent_total, result.parent_operands, result.displayed_rows, result.hidden_net])


def _reseal(result):
    replay = result.replay_material
    replay.pop("proof_digest")
    replay["proof_digest"] = digest([result.plan_id, replay, result.assurance.wire()])


def _without_reductions(result, *, legacy):
    copy = result.model_copy(deep=True)
    copy.replay_material.pop("parent_digest")
    copy.replay_material.pop("reduction_states", None)
    if legacy:
        copy.replay_material.pop("reduction_version")
    _reseal(copy)
    return copy


@pytest.mark.parametrize("operation", ["min", "max", "avg", "latest", "distinct", "sum", "count"])
@pytest.mark.parametrize("reference", [False, True])
async def test_grouped_parent_forgery_fails_even_after_resealing(db, operation, reference, monkeypatch):
    await db.execute("UPDATE {orders} SET amount=40 WHERE k=3")
    child = _release("child", _definition(db, _op(operation)))
    dag = _bundle(_parent("root", {"c": child}), child)
    ex = await db.executor()
    q = request(release_id="root", display={"order_by": "value_desc", "limit": 1})
    composite = await execute_composite(dag, q, executor=ex, force_reference_engine=reference)
    original = composite.child_results["child"]
    engine_name = "hybrid_streaming" if operation == "latest" else "sql_pushdown"
    assert original.replay_material["decision"]["engine"] == ("python_exact_ref" if reference else engine_name)
    assert len(original.full_partitions) == 2 and len(original.displayed_rows) == 1
    assert original.replay_material["parent_digest"] == _parent_digest(original)
    if operation in {"sum", "count"}:
        assert "reduction_states" not in original.replay_material
    else:

        def state(n, day):
            value = {"qualified": n, "valid": n}
            if operation == "latest":
                value["at"] = day
            return value

        assert original.replay_material["reduction_states"] == {
            operation: {
                "parent": state(3, "2026-01-03"),
                "groups": [state(2, "2026-01-03"), state(1, "2026-01-02")],
            }
        }
    _offline(monkeypatch)
    verify_composite_replay(composite, q)
    leaf_request = q.model_copy(update={"release_id": "child"})
    for legacy in (False, True):
        stripped = _without_reductions(original, legacy=legacy)
        if legacy:
            # A genuine pre-state receipt remains verifiable as a standalone V2
            # result. It can never substitute for a composite's sealed leaf.
            verify_replay_proofs(child.definition, leaf_request, stripped, release_fingerprint=child.fingerprint)
        else:
            with pytest.raises(Refusal, match="parent_digest"):
                verify_replay_proofs(child.definition, leaf_request, stripped, release_fingerprint=child.fingerprint)
        with pytest.raises(Refusal):
            _assemble(dag, q, "target", {"child": stripped}, ex.actor_domain)
        stripped.parent_total = stripped.parent_operands[operation] = "999"
        _reseal(stripped)
        with pytest.raises(Refusal):
            verify_replay_proofs(child.definition, leaf_request, stripped, release_fingerprint=child.fingerprint)
    # 22 is inside [20, 25] but the weighted average is 70/3.
    # 20 is a real terminal value, on the day before the winning day.
    for forged in ["999", *{"avg": ["22"], "latest": ["20"], "distinct": ["3/2"]}.get(operation, [])]:
        for reseal in (False, True):
            bad = composite.model_copy(deep=True)
            leaf_result = bad.child_results["child"]
            leaf_result.parent_total = leaf_result.parent_operands[operation] = forged
            if reseal:
                leaf_result.replay_material["parent_digest"] = _parent_digest(leaf_result)
                _reseal(leaf_result)
            with pytest.raises(Refusal, match=None if reseal else "parent_digest") as failure:
                verify_replay_proofs(
                    child.definition,
                    leaf_request,
                    leaf_result,
                    release_fingerprint=child.fingerprint,
                )
            assert failure.value.code == "replay_proof"
            with pytest.raises(Refusal if operation in {"sum", "count"} else ValidationError):
                _assemble(dag, q, "target", {"child": leaf_result}, ex.actor_domain)
            with pytest.raises(Refusal):
                verify_composite_replay(bad, q)


@pytest.mark.parametrize("case", ["latest", "distinct", "avg_count", "avg_sum"])
@pytest.mark.parametrize("reference", [False, True])
async def test_resealed_composite_must_match_visible_keys_and_sibling_operands(db, case, reference, monkeypatch):
    groups = ["day"] if case == "latest" else ["region"]
    if case.startswith("avg"):
        await db.execute(
            "UPDATE {orders} SET amount=40 WHERE k=3",
            "INSERT INTO {orders} (d,k,region,amount) VALUES ('2026-01-02',4,'B',NULL)",
            "UPDATE {orders_n} SET n=2 WHERE d='2026-01-02'",
        )
        # A = (10 + 40) / 2 and B = 20 / 1. A lowered valid count makes
        # 45/2 appear internally consistent with the two grouped averages.
        ops = [_op("avg", missing="skip"), _op("sum", missing="skip")]
        if case == "avg_count":
            ops.append(_op("count", missing="skip"))
    else:
        ops = [_op("latest")] if case == "latest" else [_op("distinct", "region")]
    child = _release("child", _definition(db, *ops))
    dag = _bundle(_parent("root", {"c": child}), child)
    q = request(release_id="root", groups=groups)
    ex = await db.executor()
    composite = await execute_composite(dag, q, executor=ex, force_reference_engine=reference)
    _offline(monkeypatch)
    verify_composite_replay(composite, q)
    result = composite.child_results["child"]
    states = result.replay_material["reduction_states"]
    if case == "latest":
        assert result.parent_total == "30"
        dates = states["latest"]["groups"]
        dates[1]["at"], dates[2]["at"] = dates[2]["at"], dates[1]["at"]
        result.parent_total = result.parent_operands["latest"] = "20"
        reason = "最新业务日|终态日期"
    elif case == "distinct":
        assert result.parent_total == "2"
        result.parent_total = result.parent_operands["distinct"] = "1"
        reason = "可见有效分组成员去重数"
    else:
        assert result.parent_operands["avg"] == "70/3" and result.parent_operands["sum"] == "70"
        states["avg"]["groups"][0]["valid"] = 1
        states["avg"]["parent"]["valid"] = 2
        result.parent_operands["avg"] = "45/2"
        result.parent_total = str(sum(map(Fraction, result.parent_operands.values())))
        reason = "valid|SUM"
    result.replay_material["parent_digest"] = _parent_digest(result)
    _reseal(result)
    child_request = q.model_copy(update={"release_id": "child"})
    with pytest.raises(Refusal, match=reason):
        verify_replay_proofs(child.definition, child_request, result, release_fingerprint=child.fingerprint)
    with pytest.raises(ValidationError, match=reason):
        _assemble(dag, q, "target", {"child": result}, ex.actor_domain)
    with pytest.raises(Refusal):
        verify_composite_replay(composite, q)
    legacy = _without_reductions(result, legacy=True)
    with pytest.raises(Refusal):
        verify_replay_proofs(child.definition, child_request, legacy, release_fingerprint=child.fingerprint)


@pytest.mark.parametrize("filter_kind", ["where", "schedule"])
async def test_sibling_counts_and_extrema_share_only_effective_inputs(db, filter_kind, monkeypatch):
    await db.execute("UPDATE {orders} SET amount=NULL WHERE k=1")
    data = _definition(
        db,
        _op("count", None, operand_id="star"),
        _op("count", missing="zero", operand_id="zero"),
        _op("count", missing="skip", operand_id="valid"),
        *[_op(name, missing="skip") for name in ("min", "max", "avg", "latest")],
        _op("count", None, operand_id="other", where=leaf("region", "eq", "B")),
    ).wire()
    for oid, op in data["operands"].items():
        if oid == "other":
            continue
        predicate = leaf("channel", "present")
        if filter_kind == "where":
            op["where"] = predicate
        else:
            data["rule_layers"].append(
                {"layer_id": f"filter_{oid}", "target_scope": oid, "provenance_ref": "policy", "predicate": predicate}
            )
    definition = DefinitionGraph.model_validate(data)
    q = request()
    original = await _parity(db, definition, q, decision="hybrid_streaming")
    assert original.parent_operands == {
        "star": "3",
        "zero": "3",
        "valid": "2",
        "min": "20",
        "max": "30",
        "avg": "25",
        "latest": "30",
        "other": "1",
    }
    _offline(monkeypatch)
    # Change the group, independent parent, formulas and both digests together.
    # Each operand still reconciles in isolation.
    for oid, i, group, parent in (
        ("star", 0, "1", "2"),
        ("zero", 0, "1", "2"),
        ("valid", 0, "2", "3"),
        ("min", 1, "21", "21"),
        ("latest", 0, "31", "31"),
        ("avg", 0, "31", "51/2"),
    ):
        bad = original.model_copy(deep=True)
        bad.parent_operands[oid] = parent
        bad.parent_total = str(sum(map(Fraction, bad.parent_operands.values())))
        for row in (bad.full_partitions[i], bad.displayed_rows[i]):
            row["operands"][oid] = row[oid] = group
            row["value"] = str(sum(map(Fraction, row["operands"].values())))
        bad.replay_material.update(parent_digest=_parent_digest(bad), partition_digest=digest(bad.full_partitions))
        _reseal(bad)
        with pytest.raises(Refusal, match="qualified|valid|MIN|MAX"):
            verify_replay_proofs(definition, q, bad)


async def test_distinct_grouped_by_measure_counts_only_unique_qualified_visible_keys(db):
    definition = _definition(db, _op("distinct", "region", where=leaf("channel", "eq", "store")))
    result = await _parity(db, definition, request(groups=["day", "region"]))
    assert [r["value"] for r in result.full_partitions] == ["1", "0", "1"]
    assert result.parent_total == "1"


async def _static_distinct_lookup(db, cross, kind, policy, *, missing="zero"):
    await db.execute(
        "DELETE FROM {departments} WHERE dept <> 'new'",
        "ALTER TABLE {departments} ADD rank_n INTEGER",
        "UPDATE {departments} SET rank_n=0",
        "UPDATE {orders} SET staff=12 WHERE k=2",
    )
    data = _definition(
        db,
        _op("distinct", "dept", missing=missing),
        roles=[("dept", "static")],
        cross=cross,
        unmatched=policy,
    ).wire()
    data["glossary"]["terms"]["dept"]["value_kind"] = kind
    if kind in {"number", "boolean"}:
        data["binding"]["relations"]["dept_edge"]["exposed_terms"]["dept"] = "rank_n"
    return DefinitionGraph.model_validate(data)


@pytest.mark.parametrize("cross", [False, True], ids=["same-source", "cross-source"])
@pytest.mark.parametrize(
    "kind, policy",
    [
        ("number", "allow_null"),
        ("boolean", "allow_null"),
        ("code", "allow_null"),
        ("text", "unknown_member"),
        ("identity", "unknown_member"),
        ("code", "unknown_member"),
    ],
)
async def test_distinct_static_lookup_keeps_display_groups_and_replays_typed_keys(db, cross, kind, policy, monkeypatch):
    supplied = policy == "unknown_member"
    definition = await _static_distinct_lookup(db, cross, kind, policy, missing="reject" if supplied else "zero")
    child = _release("staff", definition)
    dag = _bundle(_parent("root", {"level": child}), child)
    ex = await db.executor(cross=cross)
    q = request(release_id="root", groups=["dept"])
    native = await execute_composite(dag, q, executor=ex)
    reference = await execute_composite(dag, q, executor=ex, force_reference_engine=True)
    assert native.parent_result.full_partitions == reference.parent_result.full_partitions
    matched = {"number": "0", "boolean": "false"}.get(kind, "new")
    expected = "1" if kind in {"number", "boolean"} else "2"
    # The planner streams cross-source and typed numeric lookups. A static
    # same-source code lookup can push down the full aggregate on all engines.
    pushed = not cross and not supplied and (kind == "code" or kind == "boolean" and db.dialect == "sqlite")
    _offline(monkeypatch)
    for result, mode in ((native, "sql_pushdown" if pushed else "hybrid_streaming"), (reference, "python_exact_ref")):
        leaf_result = result.child_results["staff"]
        assert leaf_result.replay_material["decision"]["engine"] == mode
        assert leaf_result.assurance.fact_proofs["orders"].join_proofs[0].unmatched_rows == 1
        assert leaf_result.parent_total == result.parent_result.parent_total == expected
        assert leaf_result.replay_material["reduction_states"]["distinct"]["parent"] == {
            "qualified": 3,
            "valid": 3 if supplied else 2,
        }
        for receipt in (leaf_result, result.parent_result):
            assert {row["groups"]["dept"]: row["value"] for row in receipt.displayed_rows} == {
                matched: "1",
                "__unknown__": "1",
            }
        verify_replay_proofs(
            child.definition,
            q.model_copy(update={"release_id": "staff"}),
            leaf_result,
            release_fingerprint=child.fingerprint,
        )
        verify_composite_replay(CompositeExecutionResultV3.model_validate(result.wire()), q)


@pytest.mark.parametrize("cross", [False, True], ids=["same-source", "cross-source"])
@pytest.mark.parametrize("kind", ["text", "code", "identity"])
@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
async def test_unknown_member_matched_sql_null_binds_join_proof(db, cross, kind, reference, monkeypatch):
    definition = await _static_distinct_lookup(db, cross, kind, "unknown_member")
    await db.execute(
        "UPDATE {departments} SET dept='HQ'",
        "INSERT INTO {departments} (emp, dept) VALUES (12, NULL)",
    )
    child = _release("staff", definition)
    dag = _bundle(_parent("root", {"level": child}), child)
    q = request(release_id="root", groups=["dept"])
    child_q = q.model_copy(update={"release_id": "staff"})
    ex = await db.executor(cross=cross)
    composite = await execute_composite(dag, q, executor=ex, force_reference_engine=reference)
    result = composite.child_results["staff"]
    assert result.replay_material["decision"]["engine"] == ("python_exact_ref" if reference else "hybrid_streaming")
    assert result.assurance.fact_proofs["orders"].join_proofs[0].unmatched_rows == 0
    for receipt in (result, composite.parent_result):
        assert receipt.parent_total == "2"
        assert {r["groups"]["dept"]: r["value"] for r in receipt.displayed_rows} == {"HQ": "1", "__unknown__": "1"}
    index = next(i for i, row in enumerate(result.full_partitions) if row["dept"] == "__unknown__")
    state = result.replay_material["reduction_states"]["distinct"]
    assert state["parent"] == {"qualified": 3, "valid": 2}
    assert state["groups"][index] == {"qualified": 1, "valid": 0}

    _offline(monkeypatch)
    for receipt in (result, _without_reductions(result, legacy=True)):
        verify_replay_proofs(child.definition, child_q, receipt, release_fingerprint=child.fingerprint)
    verify_composite_replay(CompositeExecutionResultV3.model_validate(composite.wire()), q)

    # Counts still conserve and the distinct totals stay unchanged, but no join supplied a literal.
    state["groups"][index]["valid"] = 1
    state["parent"]["valid"] += 1
    _reseal(result)
    with pytest.raises(Refusal, match="关联证明可行区间"):
        verify_replay_proofs(child.definition, child_q, result, release_fingerprint=child.fingerprint)
    with pytest.raises(Refusal):
        verify_composite_replay(composite, q)


async def _mixed_lookup(db, cross, kind, *, missing="zero"):
    definition = await _static_distinct_lookup(db, cross, kind, "unknown_member", missing=missing)
    await db.execute(
        "UPDATE {departments} SET dept='HQ'",
        "INSERT INTO {departments} (emp, dept) VALUES (12, NULL)",
        "UPDATE {orders} SET staff=13 WHERE k=3",
    )
    return definition


@pytest.mark.parametrize("groups", [["day", "dept"], ["dept"]], ids=["split", "merged"])
@pytest.mark.parametrize("cross", [False, True], ids=["same-source", "cross-source"])
@pytest.mark.parametrize("kind", ["text", "code", "identity"])
@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
async def test_mixed_lookup_union_replays_current_and_legacy(db, groups, cross, kind, reference, monkeypatch):
    child = _release("staff", await _mixed_lookup(db, cross, kind))
    dag = _bundle(_parent("root", {"level": child}), child)
    q = request(release_id="root", groups=groups)
    child_q = q.model_copy(update={"release_id": "staff"})
    ex = await db.executor(cross=cross)
    composite = await execute_composite(dag, q, executor=ex, force_reference_engine=reference)
    result = composite.child_results["staff"]
    proof = result.assurance.fact_proofs["orders"].join_proofs[0]
    assert (proof.input_fact_rows, proof.unmatched_rows) == (3, 1)
    assert result.parent_total == composite.parent_result.parent_total == "3"
    state = result.replay_material["reduction_states"]["distinct"]
    assert state["parent"] == {"qualified": 3, "valid": 2}
    unknown = [i for i, row in enumerate(result.full_partitions) if row["dept"] == "__unknown__"]
    assert [result.full_partitions[i]["value"] for i in unknown] == (["1", "1"] if "day" in groups else ["2"])
    assert sum(state["groups"][i]["valid"] for i in unknown) == 1

    _offline(monkeypatch)

    def verify(receipt):
        verify_replay_proofs(child.definition, child_q, receipt, release_fingerprint=child.fingerprint)

    verify_composite_replay(CompositeExecutionResultV3.model_validate(composite.wire()), q)
    verify(result)
    legacy = _without_reductions(result, legacy=True)
    verify(legacy)
    legacy.parent_total = legacy.parent_operands["distinct"] = "2"
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify(legacy)

    # Each cell is individually plausible. Across all three qualified rows exactly one must be unmatched.
    for literal_count in (0, 2):
        bad = result.model_copy(deep=True)
        counts = bad.replay_material["reduction_states"]["distinct"]
        counts["parent"]["valid"] = 1 + literal_count
        for i in unknown:
            cell = counts["groups"][i]
            cell["valid"] = cell["qualified"] if literal_count else 0
            for row in (bad.full_partitions[i], bad.displayed_rows[i]):
                row["operands"]["distinct"] = row["distinct"] = row["value"] = "1"
        bad.parent_total = bad.parent_operands["distinct"] = "2"
        bad.replay_material.update(parent_digest=_parent_digest(bad), partition_digest=digest(bad.full_partitions))
        _reseal(bad)
        with pytest.raises(Refusal, match="关联证明可行区间"):
            verify(bad)
        with pytest.raises(ValidationError, match="关联证明可行区间"):
            _assemble(dag, q, "target", {"staff": bad}, ex.actor_domain)
        if len(unknown) == 1 and literal_count == 0:
            # Even shrinking the merged group to a singleton cannot explain the legacy total.
            with pytest.raises(Refusal, match="关联证明可行范围"):
                verify(_without_reductions(bad, legacy=True))


async def _filtered_mixed_lookup(db, rows):
    data = (await _mixed_lookup(db, False, "code")).wire()
    await db.execute(
        "INSERT INTO {departments} (emp, dept) VALUES (14, 'HQ')",
        "INSERT INTO {orders} (d, k, staff, region, amount) VALUES ('2026-01-01', 4, 14, 'A', 40)",
        "UPDATE {orders_n} SET n=2 WHERE d='2026-01-01'",
    )
    if rows == 6:
        await db.execute(
            "INSERT INTO {departments} (emp, dept) VALUES (15, NULL)",
            "INSERT INTO {orders} (d, k, staff, region, amount) VALUES "
            "('2026-01-02', 5, 15, 'A', 50), ('2026-01-03', 6, 16, 'B', NULL)",
            "UPDATE {orders_n} SET n=2",
        )
    data["operands"]["distinct"]["where"] = leaf("region", "present")
    return data


@pytest.mark.parametrize(
    "term, missing, rows",
    [(None, "reject", 4), ("amount", "zero", 4), ("amount", "reject", 4), ("amount", "skip", 4), ("amount", "skip", 6)],
)
@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
async def test_legacy_mixed_lookup_uses_filtered_sibling_count(db, term, missing, rows, reference, monkeypatch):
    data = await _filtered_mixed_lookup(db, rows)
    where = data["operands"]["distinct"]["where"]
    data["operands"]["count"] = _op("count", term, missing=missing, where=where)
    data.update(formulas={"total": _formula("total", "add", "distinct", "count")}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    ex = await db.executor()
    result = await ex.run(definition, q, force_reference_engine=reference)
    proof = result.assurance.fact_proofs["orders"].join_proofs[0]
    assert (proof.input_fact_rows, proof.unmatched_rows) == (rows, 1 if rows == 4 else 2)
    assert [r["support"]["orders"] for r in result.full_partitions] == ([2, 1, 1] if rows == 4 else [2, 2, 2])
    assert result.parent_total == ("7" if rows == 4 else "8")
    assert result.parent_operands == {"distinct": "3", "count": "4" if rows == 4 else "5"}
    assert [(r["dept"], r["count"], r["distinct"]) for r in result.full_partitions] == [
        ("HQ", "2", "1"),
        ("__unknown__", "1" if rows == 4 else "2", "1"),
        ("__unknown__", "1", "1"),
    ]
    _offline(monkeypatch)
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)
    # The sibling counts force both a matched NULL and an unmatched literal to contribute.
    legacy.parent_operands["distinct"] = "2"
    legacy.parent_total = "6" if rows == 4 else "7"
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


async def test_legacy_mixed_lookup_combines_skip_counts_per_group(db):
    data = await _filtered_mixed_lookup(db, 6)
    await db.execute("UPDATE {orders} SET amount=NULL, channel='store' WHERE k=4")
    for term in ("amount", "channel"):
        data["operands"][term] = _op("count", term, operand_id=term, missing="skip", where=leaf("region", "present"))
    data.update(formulas={"total": _formula("total", "add", "distinct", "amount", "channel")}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    result = await _parity(db, definition, q, decision="hybrid_streaming")
    # Neither COUNT alone proves five qualifying rows. The per-group maxima do.
    assert [(r["amount"], r["channel"]) for r in result.full_partitions] == [("1", "2"), ("2", "1"), ("1", "1")]
    assert result.parent_total == "11"
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)
    legacy.parent_operands["distinct"] = "2"
    legacy.parent_total = "10"
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
@pytest.mark.parametrize(
    "case, expected, forged",
    [
        ("same_measure", "5", "6"),
        ("sibling_distinct", "7", "6"),
        ("avg_zero", "128", "127"),
        ("avg_skip", "128", "127"),
        ("avg_reject", "128", "127"),
        ("zero_group", "131/2", "129/2"),
        ("two_zero_groups", "39", "38"),
    ],
)
async def test_legacy_lookup_reconciles_sibling_evidence(db, case, expected, forged, reference, monkeypatch):
    data = await _filtered_mixed_lookup(db, 4)
    ops = data["operands"]
    where = ops["distinct"]["where"]
    if case == "same_measure":
        # One HQ row is filtered out. Both unknown groups are unmatched singletons.
        await db.execute("UPDATE {orders} SET staff=16 WHERE k=2", "UPDATE {orders} SET region=NULL WHERE k=4")
        ops["count"] = _op("count", "dept", missing="skip", where=where)
    elif case == "sibling_distinct":
        ops["amounts"] = _op("distinct", operand_id="amounts", missing="skip", where=where)
    else:
        missing = case.removeprefix("avg_")
        if case in {"zero_group", "two_zero_groups"}:
            # A single hidden denominator follows from 4 - 1 - 1.
            await db.execute("UPDATE {orders} SET amount=-10 WHERE k=4")
            missing = "zero"
        if case == "two_zero_groups":
            # Both denominators are hidden, but SUM / AVG still proves all five rows qualified.
            await db.execute(
                "INSERT INTO {departments} (emp, dept) VALUES (15, NULL)",
                "INSERT INTO {orders} (d,k,staff,region,amount) VALUES ('2026-01-02',5,15,'A',-20)",
                "UPDATE {orders_n} SET n=2 WHERE d='2026-01-02'",
            )
        for name in ("sum", "avg"):
            ops[name] = _op(name, missing=missing, where=where)
    data.update(formulas={"total": _formula("total", "add", *ops)}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    ex = await db.executor()
    result = await ex.run(definition, q, force_reference_engine=reference)
    assert result.parent_total == expected
    if case == "same_measure":
        assert [r["count"] for r in result.full_partitions] == ["1", "1", "1"]
    elif case == "sibling_distinct":
        assert [r["amounts"] for r in result.full_partitions] == ["2", "1", "1"]
    elif case == "zero_group":
        assert result.full_partitions[0]["sum"] == result.full_partitions[0]["avg"] == "0"
    elif case == "two_zero_groups":
        assert result.parent_operands == {"distinct": "3", "sum": "30", "avg": "6"}
        assert [r["avg"] for r in result.full_partitions] == ["0", "0", "30"]
    else:
        assert result.parent_operands == {"distinct": "3", "sum": "100", "avg": "25"}

    _offline(monkeypatch)
    verify_replay_proofs(definition, q, result)
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)
    legacy.parent_operands["distinct"] = "3" if case == "same_measure" else "2"
    legacy.parent_total = forged
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
@pytest.mark.parametrize("missing", ["zero", "skip"])
async def test_legacy_lookup_binds_sibling_distinct_membership(db, missing, reference, monkeypatch):
    data = await _filtered_mixed_lookup(db, 4)
    # Both unknown groups are literal singletons. The fourth row is outside the shared filter.
    await db.execute("UPDATE {orders} SET staff=16 WHERE k=2", "UPDATE {orders} SET region=NULL WHERE k=4")
    data["operands"]["other"] = _op(
        "distinct", "dept", operand_id="other", missing=missing, where=data["operands"]["distinct"]["where"]
    )
    data.update(formulas={"total": _formula("total", "add", "distinct", "other")}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    ex = await db.executor()
    result = await ex.run(definition, q, force_reference_engine=reference)
    assert result.parent_total == "4" and result.parent_operands == {"distinct": "2", "other": "2"}
    assert [(r["distinct"], r["other"]) for r in result.full_partitions] == [("1", "1")] * 3
    _offline(monkeypatch)
    verify_replay_proofs(definition, q, result)
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)

    # Keep both parent counts equal but violate the policy relation in one group.
    bad = legacy.model_copy(deep=True)
    for row in (bad.full_partitions[1], bad.displayed_rows[1]):
        row["operands"]["distinct"] = row["distinct"] = "0"
        row["value"] = "1"
    bad.replay_material["partition_digest"] = digest(bad.full_partitions)
    _reseal(bad)
    with pytest.raises(Refusal, match="DISTINCT"):
        verify_replay_proofs(definition, q, bad)

    legacy.parent_operands["distinct"] = "3"
    legacy.parent_total = "5"
    with pytest.raises(Refusal, match="DISTINCT|关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


async def test_legacy_lookup_zero_and_skip_share_a_mixed_group(db):
    data = (await _mixed_lookup(db, False, "code")).wire()
    data["operands"]["other"] = _op("distinct", "dept", operand_id="other", missing="skip")
    data.update(formulas={"total": _formula("total", "add", "distinct", "other")}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["dept"])
    result = await _parity(db, definition, q, decision="hybrid_streaming")
    assert result.parent_operands == {"distinct": "3", "other": "2"}
    unknown = next(r for r in result.full_partitions if r["dept"] == "__unknown__")
    assert unknown["operands"] == {"distinct": "2", "other": "1"}
    verify_replay_proofs(definition, q, _without_reductions(result, legacy=True))


@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
@pytest.mark.parametrize("a, b, total", [("min", "max", 53), ("min", "avg", 38), ("avg", "max", 68)])
async def test_legacy_lookup_unequal_reductions_need_two_rows(db, a, b, total, reference, monkeypatch):
    data = await _filtered_mixed_lookup(db, 4)
    for name in (a, b):
        data["operands"][name] = _op(name, missing="zero", where=data["operands"]["distinct"]["where"])
    data.update(formulas={"total": _formula("total", "add", "distinct", a, b)}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    ex = await db.executor()
    result = await ex.run(definition, q, force_reference_engine=reference)
    assert result.parent_total == str(total) and result.parent_operands["distinct"] == "3"
    hq = result.full_partitions[0]
    assert hq["dept"] == "HQ" and hq[a] != hq[b]
    _offline(monkeypatch)
    verify_replay_proofs(definition, q, result)
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)
    legacy.parent_operands["distinct"] = "2"
    legacy.parent_total = str(total - 1)
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
async def test_legacy_lookup_indivisible_unknown_groups(db, reference, monkeypatch):
    data = await _filtered_mixed_lookup(db, 4)
    await db.execute(
        "INSERT INTO {departments} (emp, dept) VALUES (15, NULL)",
        "UPDATE {orders} SET staff=12 WHERE k=3",
        "UPDATE {orders} SET staff=13, d='2026-01-02', region=NULL WHERE k=4",
        "INSERT INTO {orders} (d,k,staff,region,amount) VALUES ('2026-01-02',5,15,'A',50), ('2026-01-03',6,15,'B',60)",
        "UPDATE {orders_n} SET n=CASE d WHEN '2026-01-01' THEN 1 WHEN '2026-01-02' THEN 3 ELSE 2 END",
    )
    data["operands"]["count"] = _op("count", None, where=data["operands"]["distinct"]["where"])
    data.update(formulas={"total": _formula("total", "add", "distinct", "count")}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    ex = await db.executor()
    result = await ex.run(definition, q, force_reference_engine=reference)
    proof = result.assurance.fact_proofs["orders"].join_proofs[0]
    assert (proof.input_fact_rows, proof.unmatched_rows) == (6, 1)
    assert [(r["support"]["orders"], r["count"], r["distinct"]) for r in result.full_partitions] == [
        (1, "1", "1"),
        (3, "2", "1"),
        (2, "2", "1"),
    ]
    assert result.parent_total == "7" and result.parent_operands == {"distinct": "2", "count": "5"}
    _offline(monkeypatch)
    verify_replay_proofs(definition, q, result)
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)
    # Each unknown group needs either zero or two unmatched rows. Only one is available.
    legacy.parent_operands["distinct"] = "3"
    legacy.parent_total = "8"
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


@pytest.mark.parametrize("reference", [False, True], ids=["native", "reference"])
@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
async def test_legacy_lookup_joint_capacity_with_two_zero_averages(db, reverse, reference, monkeypatch):
    data = (await _mixed_lookup(db, False, "code")).wire()
    await db.execute(
        "INSERT INTO {departments} (emp, dept) VALUES (15, NULL), (17, NULL)",
        "UPDATE {orders} SET amount=30 WHERE k=1",
        "UPDATE {orders} SET staff=12 WHERE k=3",
        "INSERT INTO {orders} (d,k,staff,region,amount) VALUES "
        "('2026-01-02',4,15,'A',-20), ('2026-01-02',5,13,NULL,99), "
        "('2026-01-03',6,15,'A',-30), ('2026-01-03',7,17,'A',0)",
        "UPDATE {orders_n} SET n=3 WHERE d>'2026-01-01'",
    )
    if reverse:
        # The two qualifying rows are unmatched. The filtered row has a matched NULL.
        await db.execute(
            "UPDATE {orders} SET staff=CASE k WHEN 2 THEN 13 WHEN 4 THEN 16 ELSE 12 END WHERE d='2026-01-02'"
        )
    where = leaf("region", "present")
    data["operands"]["distinct"]["where"] = where
    for name in ("sum", "avg"):
        data["operands"][name] = _op(name, missing="zero", where=where)
    data.update(formulas={"total": _formula("total", "add", "distinct", "sum", "avg")}, output="total")
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["day", "dept"])
    ex = await db.executor()
    result = await ex.run(definition, q, force_reference_engine=reference)
    proof = result.assurance.fact_proofs["orders"].join_proofs[0]
    assert (proof.input_fact_rows, proof.unmatched_rows) == (7, 2 if reverse else 1)
    assert [(r["support"]["orders"], r["sum"], r["avg"], r["distinct"]) for r in result.full_partitions] == [
        (1, "30", "30", "1"),
        (3, "0", "0", "1"),
        (3, "0", "0", "1"),
    ]
    assert result.parent_operands == {"distinct": "3" if reverse else "2", "sum": "30", "avg": "5"}
    assert result.parent_total == ("38" if reverse else "37")
    _offline(monkeypatch)
    verify_replay_proofs(definition, q, result)
    legacy = _without_reductions(result, legacy=True)
    verify_replay_proofs(definition, q, legacy)

    # Six rows qualified, leaving five in two groups of at most three.
    # In each group at least two rows must supply the same key.
    legacy.parent_operands["distinct"] = "2" if reverse else "3"
    legacy.parent_total = "37" if reverse else "38"
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, legacy)


def test_legacy_lookup_minimum_and_maximum_need_the_same_assignment():
    db = SimpleNamespace(tables={name: name for name in ("orders", "orders_n", "departments")})
    where = leaf("region", "present")
    definition = _definition(
        db,
        _op("distinct", "dept", missing="zero", where=where),
        _op("sum", missing="zero", where=where),
        _op("avg", missing="zero", where=where),
        roles=[("dept", "static")],
        unmatched="unknown_member",
    )
    rows = []
    for i, support in enumerate([2, 2, 7, 7], 1):
        keys = {"day": f"2026-01-0{i}", "dept": "HQ" if i == 1 else "__unknown__"}
        amount = "16" if i == 1 else "0"
        rows.append(
            {
                "groups": keys,
                "members": list(keys.values()),
                "operands": {"distinct": "1", "sum": amount, "avg": amount},
                "support": {"orders": support},
            }
        )

    def check(unmatched):
        join = SimpleNamespace(edge_id="dept_edge", input_fact_rows=18, unmatched_rows=unmatched)
        verify_reductions(
            definition,
            ["day", "dept"],
            {"distinct": "3", "sum": "16", "avg": "1"},
            {"orders": 18},
            rows,
            None,
            fact_proofs={"orders": SimpleNamespace(join_proofs=[join])},
        )

    # Only one of the two HQ rows qualified. The three unknown groups need
    # 15 rows in ranges [1, 2], [6, 7], [6, 7], each wholly matched or unmatched.
    for unmatched in (4, 6, 11, 13):
        check(unmatched)
    for unmatched in (5, 12):
        with pytest.raises(Refusal, match="关联证明可行范围"):
            check(unmatched)


def test_legacy_lookup_exact_membership_across_bitset_limit():
    db = SimpleNamespace(tables={name: name for name in ("orders", "orders_n", "departments")})
    definition = _definition(
        db, _op("distinct", "dept", missing="zero"), roles=[("dept", "static")], unmatched="unknown_member"
    )
    sizes = [21_000, 29_001, 50_000]
    rows = []
    for i, n in enumerate(sizes, 1):
        keys = {"day": f"2026-01-0{i}", "dept": "__unknown__"}
        rows.append(
            {"groups": keys, "members": list(keys.values()), "operands": {"distinct": "1"}, "support": {"orders": n}}
        )

    def check(unmatched):
        join = SimpleNamespace(edge_id="dept_edge", input_fact_rows=sum(sizes), unmatched_rows=unmatched)
        verify_reductions(
            definition,
            ["day", "dept"],
            {"distinct": "2"},
            {"orders": sum(sizes)},
            rows,
            None,
            fact_proofs={"orders": SimpleNamespace(join_proofs=[join])},
        )

    # The third group or the first two can supply all literals, with no partial assignments.
    check(50_000)
    check(50_001)
    for unmatched in (49_999, 50_002):
        with pytest.raises(Refusal, match="关联证明可行范围"):
            check(unmatched)


@pytest.mark.parametrize(
    "predicate, qualified, valid",
    [(leaf("id", "ne", "3"), 1, 0), (leaf("id", "ne", "2"), 1, 1), (leaf("id", "eq", "1"), 0, 0)],
    ids=["only-null", "only-literal", "neither"],
)
async def test_mixed_lookup_filter_can_exclude_unmatched_rows(db, predicate, qualified, valid):
    data = (await _mixed_lookup(db, False, "text")).wire()
    data["operands"]["distinct"]["where"] = predicate
    definition = DefinitionGraph.model_validate(data)
    q = request(groups=["dept"])
    result = await _parity(db, definition, q, decision="hybrid_streaming")
    assert result.assurance.fact_proofs["orders"].join_proofs[0].unmatched_rows == 1
    index = next(i for i, row in enumerate(result.full_partitions) if row["dept"] == "__unknown__")
    assert result.full_partitions[index]["support"]["orders"] == 2
    assert result.replay_material["reduction_states"]["distinct"]["groups"][index] == {
        "qualified": qualified,
        "valid": valid,
    }
    assert result.parent_total == str(1 + qualified)
    verify_replay_proofs(definition, q, _without_reductions(result, legacy=True))


@pytest.mark.parametrize("missing, cardinality", [("zero", "2"), ("skip", "1")])
async def test_unknown_member_matched_null_and_unmatched_literal_share_a_group(db, missing, cardinality):
    definition = await _mixed_lookup(db, False, "code", missing=missing)
    q = request(groups=["dept"])
    result = await _parity(db, definition, q, decision="hybrid_streaming")
    assert result.assurance.fact_proofs["orders"].join_proofs[0].unmatched_rows == 1
    assert result.parent_total == str(1 + int(cardinality))
    index = next(i for i, row in enumerate(result.full_partitions) if row["dept"] == "__unknown__")
    assert result.full_partitions[index]["value"] == cardinality
    state = result.replay_material["reduction_states"]["distinct"]
    assert state["groups"][index] == {"qualified": 2, "valid": 1}
    verify_replay_proofs(definition, q, _without_reductions(result, legacy=True))
    if missing == "zero":
        # Both rows claimed as literal would explain only one of the two keys.
        state["groups"][index]["valid"] = 2
        state["parent"]["valid"] += 1
        _reseal(result)
        with pytest.raises(Refusal, match="基数与有效行数冲突"):
            verify_replay_proofs(definition, q, result)


def _relabel_group(result, groups, index, term, label):
    for row in (result.full_partitions[index], result.displayed_rows[index]):
        row["members"][groups.index(term)] = row["groups"][term] = row[term] = label
    result.replay_material.update(parent_digest=_parent_digest(result), partition_digest=digest(result.full_partitions))
    _reseal(result)


@pytest.mark.parametrize("missing, claimed", [("skip", "1"), ("zero", "2")])
async def test_legacy_unknown_member_without_unmatched_rows_can_only_be_null(db, missing, claimed):
    definition = await _static_distinct_lookup(db, False, "text", "unknown_member", missing=missing)
    await db.execute("INSERT INTO {departments} (emp, dept) VALUES (12, 'other')")
    q = request(groups=["dept"])
    result = await _parity(db, definition, q, decision="hybrid_streaming")
    assert result.assurance.fact_proofs["orders"].join_proofs[0].unmatched_rows == 0
    verify_replay_proofs(definition, q, _without_reductions(result, legacy=True))
    # The two facts in this group can support the claimed count, but the join cannot supply a literal.
    index = next(i for i, row in enumerate(result.full_partitions) if row["dept"] == "new")
    for row in (result.full_partitions[index], result.displayed_rows[index]):
        row["operands"]["distinct"] = row["distinct"] = row["value"] = claimed
    result.parent_total = result.parent_operands["distinct"] = str(1 + int(claimed))
    _relabel_group(result, q.groups, index, "dept", "__unknown__")
    with pytest.raises(Refusal, match="关联证明可行范围"):
        verify_replay_proofs(definition, q, _without_reductions(result, legacy=True))


@pytest.mark.parametrize("cross", [False, True], ids=["same-source", "cross-source"])
@pytest.mark.parametrize("kind, key", [("number", "1"), ("boolean", "true")])
async def test_relabel_matched_lookup_must_agree_with_valid_counts(db, cross, kind, key):
    definition = await _static_distinct_lookup(db, cross, kind, "allow_null")
    await db.execute("INSERT INTO {departments} (emp, dept, rank_n) VALUES (12, 'other', 1)")
    ex = await db.executor(cross=cross)
    q = request(groups=["dept"])
    for reference in (False, True):
        result = await ex.run(definition, q, force_reference_engine=reference)
        verify_replay_proofs(definition, q, result)
        assert result.parent_total == "2"
        index = next(i for i, row in enumerate(result.full_partitions) if row["dept"] == key)
        assert result.replay_material["reduction_states"]["distinct"]["groups"][index] == {"qualified": 1, "valid": 1}

        # Pretend that staff 12 was unmatched and that its zero coincides with staff 11's real zero.
        bad = result.model_copy(deep=True)
        bad.parent_total = bad.parent_operands["distinct"] = "1"
        _relabel_group(bad, q.groups, index, "dept", "__unknown__")
        with pytest.raises(Refusal, match="valid 计数必须为 0"):
            verify_replay_proofs(definition, q, bad)

        # Conversely, conserved counts cannot make a visible non-null key missing.
        state = result.replay_material["reduction_states"]["distinct"]
        state["groups"][index]["valid"] = 0
        state["parent"]["valid"] -= 1
        _reseal(result)
        with pytest.raises(Refusal, match="valid 计数必须等于 qualified"):
            verify_replay_proofs(definition, q, result)


@pytest.mark.parametrize("kind", ["number", "boolean"])
async def test_relabel_filtered_zero_distinct_cannot_hide_supported_direct_groups(db, kind):
    await db.execute(
        "ALTER TABLE {orders} ADD rank_n INTEGER",
        "UPDATE {orders} SET rank_n=CASE WHEN region='A' THEN 0 ELSE 1 END",
    )
    definition = _definition(
        db,
        _op("distinct", "rank_n", missing="zero", where=leaf("region", "eq", "A")),
        _op("sum"),
        terms={"rank_n": kind},
        types={"rank_n": "INTEGER"},
    )
    ex = await db.executor()
    q = request(groups=["rank_n", "region"])
    for reference in (False, True):
        result = await ex.run(definition, q, force_reference_engine=reference)
        verify_replay_proofs(definition, q, result)
        index = next(i for i, row in enumerate(result.full_partitions) if row["region"] == "B")
        row = result.full_partitions[index]
        assert row["operands"] == {"distinct": "0", "sum": "20"} and row["support"]["orders"] == 1
        for term in q.groups:
            bad = result.model_copy(deep=True)
            _relabel_group(bad, q.groups, index, term, "__unknown__")
            with pytest.raises(Refusal, match="保留缺失标记"):
                verify_replay_proofs(definition, q, bad)

        _relabel_group(result, q.groups, index, "rank_n", "not-a-typed-key")
        with pytest.raises(Refusal, match="数值|布尔字段"):
            verify_replay_proofs(definition, q, result)


@pytest.mark.parametrize("kind", ["number", "boolean"])
async def test_distinct_direct_typed_group_rejects_reserved_literal_even_when_resealed(db, kind):
    await db.execute(
        "ALTER TABLE {orders} ADD rank_n INTEGER",
        "UPDATE {orders} SET rank_n=0, channel='__unknown__'",
    )
    definition = _definition(
        db, _op("distinct", "rank_n", missing="zero"), terms={"rank_n": kind}, types={"rank_n": "INTEGER"}
    )
    q = request(groups=["rank_n"])
    result = await _parity(db, definition, q)
    assert result.parent_total == "1"
    # An unconditional conversion to None would accept this fake zero group.
    _relabel_group(result, q.groups, 0, "rank_n", "__unknown__")
    with pytest.raises(Refusal) as error:
        verify_replay_proofs(definition, q, result)
    assert error.value.code == "replay_proof"

    direct = _definition(db, _op("distinct", "channel", missing="zero"), terms={"channel": kind})
    ex = await db.executor()
    for reference in (False, True):
        with pytest.raises(Refusal) as error:
            await ex.run(direct, request(groups=["channel"]), force_reference_engine=reference)
        assert error.value.code in {"reserved_member", "not_numeric", "boolean_type"}


@pytest.mark.parametrize("groups", [[], ["region"]])
async def test_reduction_counts_dates_and_display_are_bound_to_the_receipt(db, groups, monkeypatch):
    await db.execute("UPDATE {orders} SET amount=NULL WHERE k=1")
    definition = _definition(
        db, _op("avg", missing="skip"), _op("latest", missing="zero"), _op("distinct", missing="zero")
    )
    q = request(groups=groups)
    original = await _parity(db, definition, q, decision="hybrid_streaming")
    states = original.replay_material["reduction_states"]
    assert states["avg"]["parent"] == {"qualified": 3, "valid": 2}
    assert states["avg"]["groups"] == ([{"qualified": 2, "valid": 1}, {"qualified": 1, "valid": 1}] if groups else [])
    _offline(monkeypatch)
    for mutate in (
        lambda s: s.pop("avg"),
        lambda s: s.update(extra=s["latest"]),
        lambda s: s["avg"]["parent"].update(valid=True),
        lambda s: s["avg"]["parent"].update(qualified=4),
        lambda s: s["avg"]["groups"].append({"qualified": 0, "valid": 0}),
        lambda s: s["distinct"]["parent"].update(valid=-1),
        lambda s: s["latest"]["parent"].update(at="bad-date"),
        lambda s: s["latest"]["parent"].update(at="2099-01-01"),
        lambda s: s["latest"]["parent"].update(at="2026-01-02"),
        *(
            [
                lambda s: s["latest"]["groups"][1].update(at="2026-01-03"),
                lambda s: s["avg"]["groups"][0].update(valid=2),
                lambda s: s["avg"]["groups"].reverse(),
            ]
            if groups
            else []
        ),
    ):
        bad = original.model_copy(deep=True)
        mutate(bad.replay_material["reduction_states"])
        _reseal(bad)
        with pytest.raises(Refusal) as failure:
            verify_replay_proofs(definition, q, bad)
        assert failure.value.code == "replay_proof"
    for mutate in (
        lambda r: r.replay_material.pop("reduction_states"),
        lambda r: r.replay_material.pop("parent_digest"),
        lambda r: r.replay_material.update(reduction_version="invalid"),
        lambda r: r.replay_material.update(reduction_states=None),
        lambda r: r.replay_material.update(parent_digest=None),
        lambda r: r.displayed_rows.append({"value": "999"}),
        lambda r: setattr(r, "hidden_net", {"value": "999"}),
    ):
        bad = original.model_copy(deep=True)
        mutate(bad)
        _reseal(bad)
        with pytest.raises(Refusal):
            verify_replay_proofs(definition, q, bad)


@pytest.mark.parametrize("operation", ["count", "distinct"])
async def test_live_text_zero_keeps_numeric_missing_sentinel_separate(db, operation):
    await db.execute("UPDATE {orders} SET channel=CASE WHEN k=3 THEN NULL WHEN k=1 THEN '0' ELSE channel END")
    definition = _definition(db, _op(operation, "channel", missing="zero"))
    result = await _parity(db, definition, request(groups=[]))
    assert result.parent_total == "3"
    if operation == "distinct":
        assert result.replay_material["reduction_states"]["distinct"] == {
            "parent": {"qualified": 3, "valid": 2},
            "groups": [],
        }


@pytest.mark.parametrize(
    "term, operation, total, plan_id, statement_digest, proof_digest",
    [
        (
            "channel",
            "count",
            "3",
            "49dd534c8a7483a7f2f717a3b5d3b30d6075309e00db14aeadbb8a1f07d20569",
            "7afb18e74d9e181a06962a86f4f52f9e691f4cd9d3d8f42a8ae3b87bc2760d09",
            "b45ddb8a8b2f42fef674b261d30fc4c970a9d158c8c6028a9b41a61d53427f06",
        ),
        (
            "channel",
            "distinct",
            "2",
            "0ed56d98894cfe35340ad66afd1519cbae5d80b4eefbbefe46e3063203f2ae4f",
            "3fb0ccbf50af37c8abb010fd0ebba9533a726a3d846bfb051951a15383e25c4e",
            "fb2d88924813c9d521a1e33a9d319c9f5a65dba8c27ffbecd0834cf740b7d745",
        ),
        (
            "bool_text",
            "count",
            "3",
            "25e62ec672ee92c02564c6775530ab8ec3a210f7ca882ba77f8fdb904a536fca",
            "9d3ed24fccded99aaf3d1c527a40b42d7490b189c2e0496e20d4576f4ac485b6",
            "b9469968932bd4a7f0ed90677b5a86bd49bf4da44bca1bf159bbc62999e6e95b",
        ),
        (
            "bool_text",
            "distinct",
            "3",
            "79de4d4fb1cb99c8bc884fad551c56faee2e470b7668fa1d69d9a9c90dbbc6e8",
            "b2b911900fd40e27547e53f5e2168734468042e578fdba30950bdd70d53f3f6f",
            "15963069106e4b1a52320dbb80ddaddcec9292f2b6331ec11ed16b4d22e0e25c",
        ),
    ],
    ids=["count", "distinct", "boolean-count", "boolean-distinct"],
)
def test_mysql_3951213c_text_zero_receipt_replays_offline(
    term, operation, total, plan_id, statement_digest, proof_digest, monkeypatch
):
    # Captured with 3951213c on MySQL 8.0.46. COALESCE conflated '0' with NULL
    # on text and counted a third distinct key on ('True', 'FALSE', NULL).
    # Preserve the historical observation and its original seals offline.
    _offline(monkeypatch)
    if term == "bool_text":
        prefix = "tg_7dfaacb6f58c_"
        physical = "VARCHAR(8)"
        options = {"terms": {term: "boolean"}, "types": {term: physical}}
        pin = "dd97b589e22ba8b9c62c41d66cf91ce455e6e5422dfa8f939367e9bc24f4fa52"
        actor = "918f7df806bce9b93f249878dde097acf29d7e708d473bf13d36581f6f3e7517"
        control = "df3230b69ddf174bc50f2fd266647a746dd6f04bb81728c00356c5fb950fa645"
        fact_control = "2205401734193eb75caac4a40a1c8eba63170a89da0161d588e821f16be7739b"
        checks = [
            "f38e753d691013e9714ab287d50b2303d75aaf9aa23caa5e54924580d6c4413c",
            "08f68d3d7a4e18ee469d72808cfe31e38b3785c5ed4827d8f6acc10ff4119a51",
        ]
    else:
        prefix = "tg_c48b3c981562_"
        physical = "VARCHAR(16)"
        options = {}
        pin = "007f7739336dfdf6b2957dd82280b8c5ff7b29b7c227d69bd88542176c23bfde"
        actor = "b5809ae2bf765018b8d2df6518206eb815c3625ec3e136779a1c46a8856fd687"
        control = "102bd7a4bce9b9dd1147ba04732d99ba0016a053b87dffb118e02ef1ded18a77"
        fact_control = "88dcc080c947ae9874cc44d89fb8be16374e92dedc26b248618e413da2ade78e"
        checks = [
            "d4fa56ec9c63aa0a8c9b547f35a981124e0ef98107fca37db8aa5793da9d9954",
            "03f7a1ab1f8fa3a9a1fe9c1254184aba739041a2088106c0e8b216ad5f964ee8",
        ]
    tables = {key: prefix + key for key in ("orders", "orders_n")}
    definition = _definition(SimpleNamespace(tables=tables), _op(operation, term, missing="zero"), **options)
    q = request(groups=[])
    receipt = AssuranceReceipt(
        requested_level="L2",
        achieved_level="L2",
        trust_label="L2 · 已核对批次，未验证逐键完整性",
        claim_limits=["批次或控制总量不能证明逐键应报身份。"],
        control_digest=control,
        fact_proofs={
            "orders": {
                "fact_id": "orders",
                "achieved_level": "L2",
                "raw_row_count": 3,
                "source_pin": pin,
                "statement_digests": checks,
                "control_digest": fact_control,
            }
        },
    )
    scans = ["scan_0", "aggregate_0"]
    reads = [
        {"source_id": "sales", "fact_id": "orders", "statement_digest": stmt, "nodes": nodes, "rows": rows}
        for stmt, nodes, rows in [
            (checks[0], ["assurance"], 3),
            (checks[1], ["assurance"], 3),
            (statement_digest, scans, 1),
        ]
    ]
    daily = {"2026-01-01": 1, "2026-01-02": 1, "2026-01-03": 1}
    replay = {
        "release_id": "r2",
        "purpose": "explore",
        "scope_filters": None,
        "as_of": None,
        "groups": [],
        "side": "target",
        "period": q.period.wire(),
        "source_pins": {"sales": pin},
        "source_dialects": {"sales": "mysql"},
        "graph_fingerprint": digest(definition.wire()),
        "release_fingerprint": digest(definition.wire()),
        "actor_domain": actor,
        "decision": {
            "engine": "sql_pushdown",
            "dialect": "mysql",
            "pushed_node_ids": scans,
            "local_node_ids": ["assurance", "formula"],
            "fallback_reason": None,
            "row_limit_mode": "unbounded_pushdown",
            "sql_three_valued_guard": True,
        },
        "parent_support": {"orders": 3},
        "raw_counts": {"orders": 3},
        "aggregate_rows": 1,
        "proof_inputs": {
            "orders": {
                "daily_counts": daily,
                "controls": [[definition.assurance.batch_controls[0].wire(), [list(pair) for pair in daily.items()]]],
                "fact_types": {term: physical, "d": "DATE", "k": "INTEGER", "known": "TIMESTAMP(6)"},
                "lookup_types": {},
                "watermark_types": [],
                "knowledge_cutoff": None,
            }
        },
        "queries": reads,
        "partition_digest": digest([]),
        "proof_digest": proof_digest,
        **proof_material(receipt, {"orders": {}}, reads),
    }
    result = ExecutionResultV2(
        plan_id=plan_id,
        parent_operands={operation: total},
        parent_total=total,
        assurance=receipt,
        replay_material=replay,
    )
    assert verify_replay_proofs(definition, q, result) == receipt
    for mutate in (
        lambda r: setattr(r, "plan_id", "0" * 64),
        lambda r: r.replay_material["statement_digests"].pop(),
        lambda r: r.replay_material["queries"][-1].update(rows=2),
        lambda r: r.replay_material["queries"][-1].update(extra="unexpected"),
        lambda r: r.replay_material.update(parent_digest=_parent_digest(r)),
    ):
        bad = result.model_copy(deep=True)
        mutate(bad)
        _reseal(bad)
        with pytest.raises(Refusal):
            verify_replay_proofs(definition, q, bad)
    result.replay_material["proof_digest"] = "0" * 64
    with pytest.raises(Refusal):
        verify_replay_proofs(definition, q, result)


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
    assert result.watermark_closure.incomplete_watermarks == ["dated", "root", "rostered"]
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


@pytest.mark.parametrize("operation", ["count", "distinct"])
async def test_boolean_text_zero_uses_false_not_a_third_value(db, operation):
    physical = "VARCHAR(8)" + (" CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci" if db.dialect == "mysql" else "")
    await db.execute(
        "ALTER TABLE {orders} ADD bool_text " + physical,
        "UPDATE {orders} SET bool_text=CASE k WHEN 1 THEN 'FALSE' WHEN 2 THEN 'True' END",
    )
    definition = _definition(
        db, _op(operation, "bool_text", missing="zero"), terms={"bool_text": "boolean"}, types={"bool_text": physical}
    )
    result = await _parity(db, definition)
    assert result.parent_total == ("2" if operation == "distinct" else "3")
    assert [r["value"] for r in result.full_partitions] == (["1", "1"] if operation == "distinct" else ["2", "1"])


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
