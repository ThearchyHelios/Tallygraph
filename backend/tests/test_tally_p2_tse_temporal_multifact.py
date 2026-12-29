"""Phase 2 TSE differential cases.

SQLite always runs. Set TALLY_P2_POSTGRES_URL and/or TALLY_P2_MYSQL_URL
to exercise the same fixtures against dedicated writable test databases.
Only fixture setup uses that connection. TSE opens its own read-only batches.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import date, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.data import introspect, table_versions
from app.tally.contracts import Period, Refusal, digest
from app.tally.tse.assurance import verify_replay_proofs
from app.tally.tse.executor_v2 import PlanExecutor
from app.tally.tse.planner_v2 import branches, build_logical_plan, verify_logical_plan
from app.tally.tse.planning import v2_source_requirements
from app.tally.tse.pushdown import FactSQL, compile_physical_plan
from app.tally.v2_contracts import (
    AggregateNode,
    AlignNode,
    CompiledRuleSchedule,
    DefinitionGraph,
    ExecutionRequestV2,
    LogicalPlan,
    PhysicalPlan,
    PredicateExpr,
    RuleCompiler,
    RuleWindowSlice,
    TemporalJoinProof,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

ACTOR = SimpleNamespace(role="user", username="finance", groups=())
PERIOD = {"start": "2026-01-01", "end": "2026-01-04"}
BEFORE_CUT = "2026-01-04T05:59:59+08:00"
AT_CUT = "2026-01-04T06:00:00+08:00"
LIVE = {k: os.environ.get(f"TALLY_P2_{k.upper()}_URL") for k in ("postgres", "mysql")}
FACT_COLUMNS = """(d DATE, k INTEGER, staff INTEGER, region VARCHAR(8), amount INTEGER,
                rev INTEGER, cancelled INTEGER, known {clock}, channel VARCHAR(16))"""


def leaf(term, op, *values):
    return {"op": "leaf", "leaf": {"term_id": term, "op": op, "values": list(values)}}


def request(**changes):
    return ExecutionRequestV2.model_validate({"release_id": "r2", "period": PERIOD, "groups": ["region"]} | changes)


class Database:
    def __init__(self, dialect, url):
        self.dialect, self.url = dialect, url
        self.engine = create_async_engine(url)
        prefix = "tg_" + uuid4().hex[:12] + "_"
        self.tables = {
            name: prefix + name
            for name in (
                "orders",
                "returns",
                "capacity",
                "departments",
                "current_rows",
                "orders_n",
                "returns_n",
                "capacity_n",
            )
        }
        # stamp() supplies instants in UTC. DATETIME is exercised separately
        # with PostgreSQL's timestamp without time zone as a civil clock.
        self.clock = {"sqlite": "TEXT", "postgres": "TIMESTAMPTZ", "mysql": "TIMESTAMP(6)"}[dialect]

    async def execute(self, *statements):
        async with self.engine.begin() as conn:
            if self.dialect == "mysql":
                await conn.exec_driver_sql("SET time_zone='+00:00'")
            for stmt in statements:
                await conn.exec_driver_sql(stmt.format(**self.tables, clock=self.clock))

    def stamp(self, value):
        return f"'{value}'" if self.dialect == "mysql" else f"'{value}Z'"

    async def sources(self, *, cross=False):
        cache = {}
        if self.dialect != "sqlite":
            async with self.engine.connect() as conn:
                cache = await conn.run_sync(
                    introspect.reflect_names, None, list(self.tables.values()), {self.tables["current_rows"]}
                )
        return {
            sid: table_versions.SourceView(
                id=sid,
                name=sid,
                origin="manual",
                immutable=False,
                kind=self.dialect,
                host=self.url.host,
                port=self.url.port,
                username=self.url.username,
                password=self.url.password,
                database=self.url.database,
                schema_cache=cache,
            )
            for sid in (("sales", "people") if cross else ("sales",))
        }

    async def executor(self, *, cross=False, compiler=None):
        return PlanExecutor(await self.sources(cross=cross), principal=ACTOR, rule_compiler=compiler)


@pytest.fixture(params=["sqlite", *(k for k, url in LIVE.items() if url)])
async def db(request, tmp_path):
    dialect = request.param
    url = make_url(LIVE.get(dialect) or f"sqlite+aiosqlite:///{tmp_path}/fixture.db")
    url = url.set(
        drivername={"mysql": "mysql+aiomysql", "postgres": "postgresql+asyncpg", "sqlite": "sqlite+aiosqlite"}[dialect]
    )
    db = Database(dialect, url)
    known = db.stamp("2026-01-03 04:00:00")
    late = db.stamp("2026-01-04 00:00:00")
    try:
        await db.execute(
            "CREATE TABLE {orders} " + FACT_COLUMNS,
            f"""INSERT INTO {{orders}} VALUES
               ('2026-01-01', 1, 11, 'A', 10, 1, 0, {known}, 'store'),
               ('2026-01-02', 2, 11, 'B', 20, 1, 0, {known}, 'online'),
               ('2026-01-03', 3, 11, 'A', 30, 1, 0, {known}, 'store')""",
            "CREATE VIEW {current_rows} AS SELECT * FROM {orders} WHERE rev=1",
            """CREATE TABLE {departments} (emp INTEGER, dept VARCHAR(16), since_d DATE,
               until_d DATE, known {clock}, rev INTEGER, cancelled INTEGER)""",
            f"""INSERT INTO {{departments}} VALUES
               (11, 'old','2025-12-01','2026-01-02',{known},1,0),
               (11, 'before','2026-01-02',NULL,{known},1,0),
               (11, 'new','2026-01-02','2026-01-04',{known},2,0),
               (11, 'corrected','2026-01-02','2026-01-04',{late},3,0),
               (11, 'cancelled','2026-01-03',NULL,{known},1,0),
               (11, 'deleted','2026-01-03',NULL,{known},2,1),
               (11, 'next','2026-01-04',NULL,{known},1,0)""",
            "CREATE TABLE {orders_n} (d DATE, n INTEGER)",
            "INSERT INTO {orders_n} VALUES ('2026-01-01',1),('2026-01-02',1),('2026-01-03',1)",
        )
        yield db
    finally:
        try:
            await db.execute(
                "DROP VIEW IF EXISTS {current_rows}",
                *("DROP TABLE IF EXISTS " + table for name, table in db.tables.items() if name != "current_rows"),
            )
        finally:
            await db.engine.dispose()


def graph(
    db,
    *,
    mode="unique",
    moved="day_scoped",
    roles=(),
    cross=False,
    unmatched="allow_null",
    n_facts=1,
    missing="structural_zero",
    rules=(),
):
    terms = {
        "day": ("date", "date"),
        "id": ("identity", "identity"),
        "region": ("dimension", "code"),
        "amount": ("measure", "number"),
        "channel": ("attribute", "text"),
    }
    edges = {}
    for role, anchor in roles:
        terms[role] = ("dimension", "code")
        edge_id = role + "_edge"
        edge = {
            "edge_id": edge_id,
            "from_fact": "orders",
            "to_table": db.tables["departments"],
            "role": role,
            "to_source_id": "people" if cross else "sales",
            "join_keys": [("staff", "emp")],
            "unmatched_policy": unmatched,
            "exposed_terms": {role: "dept"},
        }
        if anchor != "static":
            edge.update(known_at_col="known", revision_col="rev", cancelled_col="cancelled")
            if anchor == "as_of":
                edge.update(temporal_mode=anchor)
            else:
                edge.update(
                    temporal_mode="scd2_interval",
                    temporal_anchor=anchor,
                    valid_from_col="since_d",
                    valid_to_col="until_d",
                )
        edges[edge_id] = edge
    controls, facts, bindings, operands = [], {}, {}, {}
    for fid in ("orders", "returns", "capacity")[:n_facts]:
        facts[fid] = {
            "fact_id": fid,
            "label": fid,
            "grain_terms": ["id"],
            "day_term": "day",
            "revision_mode": mode,
            "moved_day_policy": moved,
            "missing_group": missing,
        }
        bindings[fid] = {
            "fact_id": fid,
            "source_id": "sales",
            "table": db.tables[fid],
            "day_column": "d",
            "term_columns": {"day": "d", "id": "k", "region": "region", "amount": "amount", "channel": "channel"},
            "known_at_column": "known",
            "cancelled_column": "cancelled",
            "revision_column": "rev" if mode in {"latest", "increments"} else None,
        }
        controls.append(
            {
                "source_id": "sales",
                "fact_id": fid,
                "control_table": db.tables[fid + "_n"],
                "control_day_column": "d",
                "control_count_column": "n",
            }
        )
        operands[fid] = {"operand_id": fid, "fact_id": fid, "measure_term": "amount", "label": fid}
    if mode == "effective_view":
        bindings["orders"].update(table=db.tables["current_rows"], effective_view_proof="upstream latest ledger")
    formulas, output = {}, "orders"
    if n_facts >= 2:
        formulas["net"] = {"node_id": "net", "op": "subtract", "label": "net", "inputs": ["orders", "returns"]}
        output = "net"
    if n_facts == 3:
        formulas["total"] = {"node_id": "total", "op": "add", "label": "total", "inputs": ["net", "capacity"]}
        output = "total"
    return DefinitionGraph.model_validate(
        {
            "object_id": "result",
            "name": "Result",
            "owner": "finance",
            "facts": facts,
            "operands": operands,
            "formulas": formulas,
            "output": output,
            "rule_layers": list(rules),
            "assurance": {"batch_controls": controls},
            "glossary": {
                "terms": {
                    k: {"term_id": k, "display_name": k, "kind": kind, "value_kind": value_kind}
                    for k, (kind, value_kind) in terms.items()
                }
            },
            "binding": {
                "calendar": {"zone": "Asia/Shanghai", "cutoff": "06:00:00"},
                "facts": bindings,
                "relations": edges,
            },
        }
    )


async def parity(ex, definition, req, *, engine="sql_pushdown"):
    native = await ex.run(definition, req)
    reference = await ex.run(definition, req, force_reference_engine=True)
    assert native.replay_material["decision"]["engine"] == engine
    assert reference.replay_material["decision"]["engine"] == "python_exact_ref"
    for field in ("parent_total", "parent_operands", "full_partitions", "displayed_rows", "hidden_net", "assurance"):
        assert getattr(native, field) == getattr(reference, field)
    for result in (native, reference):
        replay = result.replay_material
        assert verify_replay_proofs(definition, req, result, rule_compiler=ex.rule_compiler) == result.assurance
        assert replay["fact_proofs"] == result.assurance.wire()["fact_proofs"]
        assert replay["statement_digests"] == [q["statement_digest"] for q in replay["queries"]]
        assert replay["proof_digest"] == digest(
            [result.plan_id, {k: v for k, v in replay.items() if k != "proof_digest"}, result.assurance.wire()]
        )
        for fid, fp in result.assurance.fact_proofs.items():
            assert fp.source_pin == ex.source_pins[definition.binding.facts[fid].source_id]
            assert set(fp.statement_digests) <= set(replay["statement_digests"])
            assert fp.raw_row_count == replay["raw_counts"][fid]
            assert replay["join_proofs"][fid] == [p.wire() for p in fp.join_proofs]
            for proof in fp.join_proofs:
                wire = proof.wire()
                assert wire.pop("proof_digest") == digest(wire)
                assert TemporalJoinProof.model_validate(proof.wire()) == proof
                assert set(proof.statement_digests) <= set(fp.statement_digests)
    return native


ROLES = (("order_dept", "fact_day"), ("current_dept", "period_end"), ("known_dept", "as_of_date"))


@pytest.mark.parametrize("cross", [False, True])
async def test_temporal_roles_isolate_pinned_statements_and_preserve_every_fact(db, cross):
    ex = await db.executor(cross=cross)
    definition = graph(db, roles=ROLES, cross=cross, mode="latest")
    groups = [role for role, _ in ROLES]
    req = request(groups=groups, as_of=AT_CUT)
    for reference in (False, True):
        plan = ex.preview(definition, req, force_reference_engine=reference)
        assert PhysicalPlan.model_validate(plan.wire()) == plan
        (path,) = branches(plan.logical)
        assert [j.right_id for j in path.joins] == [n.node_id for n in path.lookups]
        assert {j.node_id for j in path.joins} <= set(plan.decision.local_node_ids)
        assert set(plan.decision.pushed_node_ids) == {n for s in plan.statements for n in s.node_ids}
        assert len(plan.statements) == 4
        for statement in plan.statements:
            (node,) = statement.node_ids
            assert plan.logical.nodes[node].source_id == statement.source_id
        assert (await ex.execute(definition, plan)).parent_total == "60"
    result = await parity(ex, definition, req, engine="hybrid_streaming")
    assert [(r["members"], r["value"]) for r in result.full_partitions] == [
        (["new", "new", "next"], "50"),
        (["old", "new", "next"], "10"),
    ]
    proofs = result.assurance.fact_proofs["orders"].join_proofs
    assert [p.role for p in proofs] == sorted(groups)
    for p in proofs:
        assert p.input_fact_rows == p.joined_rows == 3
        assert p.max_matches_per_fact == 1 and p.unmatched_rows == p.overlap_violations == 0
        assert p.to_source_pin == ex.source_pins["people" if cross else "sales"]
        assert p.as_of_applied == req.as_of and len(p.statement_digests) == 2
    early = await ex.run(definition, request(groups=groups, as_of=BEFORE_CUT))
    assert {r["known_dept"] for r in early.full_partitions} == {"new"}
    late = await ex.run(definition, request(groups=groups, as_of="2026-01-04T00:00:00Z"))
    assert {r["current_dept"] for r in late.full_partitions} == {"corrected"}
    with pytest.raises(Refusal, match="知识时点"):
        ex.preview(definition, request(groups=groups))


@pytest.mark.parametrize("kind", ["overlap", "tied_winner", "static_fanout"])
async def test_conflicting_lookups_fail_before_population(db, kind):
    ex = await db.executor(cross=True)
    anchor = "static" if kind == "static_fanout" else "fact_day"
    definition = graph(db, roles=[("dept", anchor)], cross=True)
    if kind == "overlap":
        await db.execute("UPDATE {departments} SET until_d=NULL WHERE dept='old'")
    elif kind == "tied_winner":
        await db.execute("UPDATE {departments} SET rev=2, cancelled=1 WHERE dept='before'")
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(
                definition,
                request(groups=["dept"], as_of=AT_CUT, scope_filters=leaf("region", "eq", "Z")),
                force_reference_engine=ref,
            )
        assert (
            err.value.code
            == {"overlap": "temporal_overlap", "tied_winner": "revision_conflict", "static_fanout": "join_fanout"}[kind]
        )


@pytest.mark.parametrize("cross", [True, False])
async def test_unmatched_retains_null_until_grouping_and_reject_is_before_p(db, cross):
    ex = await db.executor(cross=cross)
    await db.execute("UPDATE {orders} SET staff=42 WHERE k=1")
    definition = graph(db, roles=[("dept", "fact_day")], cross=cross)
    req = request(groups=["dept"], as_of=AT_CUT, scope_filters=leaf("dept", "is_null"))
    result = await parity(ex, definition, req, engine="hybrid_streaming")
    assert result.parent_total == "10" and result.full_partitions[0]["dept"] == "__unknown__"
    (proof,) = result.assurance.fact_proofs["orders"].join_proofs
    assert proof.unmatched_rows == 1 and proof.max_matches_per_fact == 1
    definition.binding.relations["dept_edge"].unmatched_policy = "reject"
    with pytest.raises(Refusal) as err:
        await ex.run(definition, request(groups=["dept"], as_of=AT_CUT, scope_filters=leaf("dept", "present")))
    assert err.value.code == "unmatched_relation"
    await db.execute("UPDATE {orders} SET staff=NULL")
    definition.binding.relations["dept_edge"].unmatched_policy = "unknown_member"
    result = await ex.run(definition, request(groups=["dept"], as_of=AT_CUT))
    (proof,) = result.assurance.fact_proofs["orders"].join_proofs
    assert proof.unmatched_rows == 3 and proof.max_matches_per_fact == 0


async def test_as_of_relation_without_revision_uses_latest_visible_instant(db):
    ex = await db.executor()
    definition = graph(db, roles=[("dept", "as_of")])
    definition.binding.relations["dept_edge"].revision_col = None
    await db.execute("DELETE FROM {departments} WHERE dept NOT IN ('new','corrected')")
    for instant, expected in ((BEFORE_CUT, "new"), ("2026-01-04T00:00:00Z", "corrected")):
        result = await parity(ex, definition, request(groups=["dept"], as_of=instant), engine="hybrid_streaming")
        assert result.full_partitions[0]["dept"] == expected
    await db.execute("UPDATE {departments} SET known=" + db.stamp("2026-01-03 04:00:00"))
    with pytest.raises(Refusal) as err:
        await ex.run(definition, request(groups=["dept"], as_of=AT_CUT))
    assert err.value.code == "revision_conflict"


async def test_latest_visible_then_cancel_and_tied_winner(db):
    ex = await db.executor()
    definition = graph(db, mode="latest")
    late = db.stamp("2026-01-04 00:00:00")
    await db.execute(
        f"""INSERT INTO {{orders}} VALUES ('2026-01-01',1,11,'A',99,2,0,{late},'online'),
           ('2026-01-02',2,11,'B',700,2,1,{late},'store')"""
    )
    early = await parity(ex, definition, request(as_of=AT_CUT))
    assert early.parent_total == "60"
    await db.execute("UPDATE {orders_n} SET n=0 WHERE d='2026-01-02'")
    req = request(as_of="2026-01-04T00:00:00Z")
    late_result = await parity(ex, definition, req)
    assert late_result.parent_total == "129"
    assert late_result.assurance.fact_proofs["orders"].raw_row_count == 2
    assert late_result.assurance.verified_empty_days == [date(2026, 1, 2)]
    await db.execute("UPDATE {orders} SET rev=2 WHERE k=2")
    with pytest.raises(Refusal) as err:
        await ex.run(definition, req)
    assert err.value.code == "revision_conflict"


@pytest.mark.parametrize("broken", [1, 4, None])
async def test_increment_continuity_includes_cancelled_but_excludes_future(db, broken):
    ex = await db.executor()
    definition = graph(db, mode="increments")
    known = db.stamp("2026-01-03 04:00:00")
    late = db.stamp("2026-01-04 00:00:00")
    await db.execute(
        f"""INSERT INTO {{orders}} VALUES ('2026-01-01',1,11,'A',99,2,1,{known},'online'),
           ('2026-01-01',1,11,'A',3,3,0,{known},'store'),
           ('2026-01-01',1,11,'A',42,8,0,{late},'store')""",
        "UPDATE {orders_n} SET n=2 WHERE d='2026-01-01'",
    )
    result = await parity(ex, definition, request(as_of=AT_CUT))
    assert result.parent_total == "63" and result.assurance.fact_proofs["orders"].raw_row_count == 4
    with pytest.raises(Refusal) as future:
        await ex.run(definition, request(as_of="2026-01-04T00:00:00Z"))
    assert future.value.code == "revision_sequence"
    await db.execute(f"UPDATE {{orders}} SET rev={broken or 'NULL'} WHERE rev=2")
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(
                definition, request(as_of=AT_CUT, scope_filters=leaf("region", "eq", "B")), force_reference_engine=ref
            )
        assert err.value.code == "revision_sequence"


@pytest.mark.parametrize("moved_to", ["2026-01-02", "2026-01-07"])
async def test_moved_day_checked_before_period_revision_cancellation_and_p(db, moved_to):
    ex = await db.executor()
    late = db.stamp("2026-01-04 00:00:00")
    await db.execute(f"INSERT INTO {{orders}} VALUES ('{moved_to}',1,11,'A',99,2,1,{late},'online')")
    strict = graph(db, mode="latest", moved="reject_moved_day")
    assert (await parity(ex, strict, request(as_of=AT_CUT))).parent_total == "60"
    req = request(as_of="2026-01-04T00:00:00Z")
    assert (await parity(ex, graph(db, mode="latest"), req)).parent_total == "60"
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(strict, req, force_reference_engine=ref)
        assert err.value.code == "moved_day_revision"


async def test_effective_view_requires_live_view_and_applies_knowledge_and_cancellation(db):
    ex = await db.executor()
    definition = graph(db, mode="effective_view")
    await db.execute(
        "UPDATE {orders} SET cancelled=1 WHERE k=1",
        "UPDATE {orders} SET known=" + db.stamp("2026-01-04 00:00:00") + " WHERE k=2",
        "UPDATE {orders_n} SET n=0 WHERE d<'2026-01-03'",
    )
    result = await parity(ex, definition, request(as_of=AT_CUT))
    assert result.parent_total == "30"
    assert result.assurance.fact_proofs["orders"].verified_empty_days == [date(2026, 1, 1), date(2026, 1, 2)]
    definition.binding.facts["orders"].table = db.tables["orders"]
    with pytest.raises(Refusal) as err:
        await ex.run(definition, request(as_of=AT_CUT))
    assert err.value.code == "view_policy"


async def test_as_of_requires_aware_clock_and_fact_knowledge_column(db):
    ex = await db.executor()
    definition = graph(db)
    with pytest.raises(Refusal) as naive:
        ex.preview(definition, request(as_of="2026-01-04T00:00:00"))
    assert naive.value.code == "unsupported_as_of"
    definition.binding.facts["orders"].known_at_column = None
    with pytest.raises(Refusal) as missing:
        ex.preview(definition, request(as_of=AT_CUT))
    assert missing.value.code == "unsupported_as_of"


async def add_facts(db):
    for name in ("returns", "capacity"):
        await db.execute(
            "CREATE TABLE " + db.tables[name] + " " + FACT_COLUMNS,
            "CREATE TABLE " + db.tables[name + "_n"] + " (d DATE, n INTEGER)",
        )
    await db.execute(
        "INSERT INTO {returns} SELECT * FROM {orders} WHERE k IN (1,2)",
        "UPDATE {returns} SET region='B', amount=5 WHERE k=1",
        "UPDATE {returns} SET region='D', amount=8 WHERE k=2",
        "INSERT INTO {returns_n} SELECT * FROM {orders_n}",
        "UPDATE {returns_n} SET n=0 WHERE d='2026-01-03'",
        "INSERT INTO {capacity} SELECT * FROM {orders}",
        "UPDATE {capacity} SET region='A', amount=100 WHERE k=1",
        "UPDATE {capacity} SET region='D', amount=3 WHERE k=2",
        "UPDATE {capacity} SET region='C', amount=7 WHERE k=3",
        "INSERT INTO {capacity_n} SELECT * FROM {orders_n}",
    )


@pytest.mark.parametrize("n_facts", [2, 3])
async def test_multifact_outer_align_preserves_distinct_parents_and_one_sided_members(db, n_facts):
    await add_facts(db)
    ex = await db.executor()
    definition = graph(db, n_facts=n_facts)
    req = request(display={"filters": [{"dimension": "region", "members": ["A"]}]})
    plan = ex.preview(definition, req)
    (align,) = [n for n in plan.logical.nodes.values() if isinstance(n, AlignNode)]
    assert align.join_mode == "outer" and len(set(align.input_ids)) == n_facts
    assert all(
        isinstance(plan.logical.nodes[n], AggregateNode)
        and plan.logical.nodes[n].retain_parent_total
        and plan.logical.nodes[n].group_terms == align.align_terms == req.groups
        for n in align.input_ids
    )
    assert align.node_id in plan.decision.local_node_ids
    assert len(plan.statements) == n_facts
    result = await parity(ex, definition, req)
    assert result.parent_total == ("47" if n_facts == 2 else "157")
    assert result.parent_operands["returns"] == "13" and result.parent_operands["orders"] == "60"
    rows = {r["region"]: r for r in result.full_partitions}
    assert rows["A"]["support"]["returns"] == rows["D"]["support"]["orders"] == 0
    assert rows["B"]["value"] == "15"
    assert rows["D"]["value"] == ("-8" if n_facts == 2 else "-5")
    if n_facts == 3:
        assert rows["C"]["support"] == {"orders": 0, "returns": 0, "capacity": 1}
        assert rows["C"]["value"] == "7"
    assert len(result.displayed_rows) == 1 and result.displayed_rows[0]["region"] == "A"
    assert int(result.hidden_net["value"]) + int(rows["A"]["value"]) == int(result.parent_total)
    proofs = result.assurance.fact_proofs
    assert len(proofs) == len({p.control_digest for p in proofs.values()}) == n_facts
    assert all(p.achieved_level == "L2" and not p.missing_days for p in proofs.values())
    assert proofs["returns"].verified_empty_days == [date(2026, 1, 3)] and proofs["returns"].raw_row_count == 2
    assert proofs["orders"].verified_empty_days == [] and proofs["orders"].raw_row_count == 3
    assert not result.assurance.verified_empty_days
    definition.facts["returns"].missing_group = "unknown"
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(definition, req, force_reference_engine=ref)
        assert err.value.code == "missing_fact"


@pytest.mark.parametrize("missing_first", [False, True])
async def test_empty_returns_cannot_mask_missing_capacity_even_on_refusal(db, missing_first):
    await add_facts(db)
    ex = await db.executor()
    definition = graph(db, n_facts=3)
    await db.execute("DELETE FROM {returns}", "UPDATE {returns_n} SET n=0")
    complete = await parity(ex, definition, request())
    assert complete.parent_operands["returns"] == "0"
    assert complete.replay_material["parent_support"] == {"orders": 3, "returns": 0, "capacity": 3}
    assert len(complete.assurance.fact_proofs["returns"].verified_empty_days) == 3
    await db.execute("DELETE FROM {capacity} WHERE k=3", "DELETE FROM {capacity_n} WHERE d='2026-01-03'")
    if missing_first:
        definition.facts = dict(reversed(definition.facts.items()))
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert err.value.code == "control_mismatch"
        receipt = err.value.details["assurance"]
        assert receipt["achieved_level"] == "L1" and receipt["missing_days"] == ["2026-01-03"]
        assert receipt["verified_empty_days"] == []
        proofs = receipt["fact_proofs"]
        assert proofs["capacity"]["missing_days"] == ["2026-01-03"]
        assert proofs["capacity"]["achieved_level"] == "L1"
        assert proofs["returns"]["verified_empty_days"][-1] == "2026-01-03"
        assert proofs["returns"]["achieved_level"] == "L2"


def dated_rule_graph(db, count, scope):
    start = date(2026, 1, 1)
    layers = []
    for i in range(count):
        day = start + timedelta(days=2 * i + 1)
        tag = f"rule_{i}"
        layers.append(dict(layer_id=tag, target_scope=scope, provenance_ref="policy",
                           effective=dict(start=day, end=day + timedelta(days=1)),
                           predicate=leaf("channel", "eq", tag)))
    data = graph(db, rules=layers).wire()
    data["operands"]["gross"] = dict(data["operands"]["orders"], operand_id="gross")
    data["operands"]["orders"]["where"] = leaf("amount", "lt", 40)
    data["formulas"]["total"] = dict(node_id="total", label="total", op="add", inputs=["orders", "gross"])
    data["output"] = "total"
    return DefinitionGraph.model_validate(data), Period(start=start, end=start + timedelta(days=2 * count + 1))


async def dated_rules(db, count, scope):
    definition, period = dated_rule_graph(db, count, scope)
    rows, controls = [], []
    known = db.stamp("2026-01-01 00:00:00")
    for offset in range(period.days):
        day = period.start + timedelta(days=offset)
        tag = f"rule_{offset // 2}"
        # Both NULL and a non-matching channel pass on identity days only.
        for j, channel in enumerate((f"'{tag}'", "'other'", "NULL", f"'{tag}'")):
            region = "AB"[j % 2]
            rows.append(f"('{day}',{4*offset+j},11,'{region}',{10*(j+1)},1,0,{known},{channel})")
        controls.append(f"('{day}',4)")
    await db.execute(
        "DELETE FROM {orders}", "DELETE FROM {orders_n}",
        "INSERT INTO {orders} VALUES " + ",".join(rows),
        "INSERT INTO {orders_n} VALUES " + ",".join(controls),
        "CREATE TABLE {returns} (k INTEGER, start_d DATE, end_d DATE, channel VARCHAR(16))",
        "INSERT INTO {returns} SELECT k,d,NULL,channel FROM {orders}",
    )
    return definition, period


@pytest.mark.parametrize("count,scope,restrict", [
    (31, "population", True), (31, "orders", False),
    (39, "population", True), (39, "orders", False),
    (64, "population", False), (64, "population", True), (64, "orders", True),
])
async def test_distinct_dated_rules_across_all_engines_and_offline_replay(db, count, scope, restrict):
    definition, period = await dated_rules(db, count, scope)
    caller = leaf("amount", "ne", 20) if restrict else None
    if count == 39:
        # The schedule takes 126 nodes. A three-node filter fits on its own
        # but cannot share the same PredicateExpr with the schedule.
        if scope == "population":
            caller = {"op": "all", "children": [leaf("amount", "gt", 0), caller]}
        else:
            definition.operands["orders"].where = PredicateExpr(
                op="all", children=[leaf("amount", "gt", 0), leaf("amount", "lt", 40)])
    req = request(period=period, scope_filters=caller)
    ex = await db.executor()
    plan = ex.preview(definition, req)
    assert plan.decision.engine == "sql_pushdown"
    restored = PhysicalPlan.model_validate_json(json.dumps(plan.wire()))
    assert restored == plan
    assert verify_logical_plan(definition, restored.logical).scope_filters == req.scope_filters
    branch, = branches(plan.logical)
    assert branch.aggregate.retain_parent_total and "channel" in branch.scan.projected_terms
    accumulator = next(a for a in branch.aggregate.accumulators if a.operand_id == "orders")
    node = branch.population if scope == "population" else accumulator
    assert bool(node.rule_schedule) == (count in (39, 64))
    if node.rule_schedule and scope == "population":
        assert branch.population.predicate == req.scope_filters
    if node.rule_schedule and scope == "orders":
        assert accumulator.filter_expr == definition.operands["orders"].where
    statement, = plan.statements
    assert len(statement.params) <= 1000 and len(statement.sql) <= 65536
    assert "rule_0" not in statement.sql and "2026-01-01" not in statement.sql
    assert any(p.value == f"rule_{count-1}" for p in statement.params)
    native = await parity(ex, definition, req)
    material = native.replay_material
    schedule = material["rule_schedules"]["orders"][scope]
    assert len(schedule["slices"]) == 2 * count + 1
    assert schedule.get("lowered_mode", "single_predicate") == (
        "piecewise_slices" if count == 64 else "single_predicate")
    if node.rule_schedule:
        assert digest(node.rule_schedule.wire()) == digest(schedule)
    assert material["rule_schedule_digests"]["orders"] == {scope: digest(schedule)}
    assert native.assurance.fact_proofs["orders"].rule_schedule_digests == {scope: digest(schedule)}
    gaps, all_days = count + 1, 2 * count + 1
    gross, support = (80, 3) if restrict else (100, 4)
    expected = (gross - 40) * gaps + 10 * count
    baseline = gross * gaps + 50 * count if scope == "population" else gross * all_days
    assert native.parent_operands == {"orders": str(expected), "gross": str(baseline)}
    assert native.parent_total == str(expected + baseline)
    assert material["parent_support"]["orders"] == (
        support * gaps + 2 * count if scope == "population" else support * all_days)

    # Supply the same term through an SCD-2 edge instead. Only the schedule
    # references channel, so omitting any slice terms loses the lookup.
    data = definition.wire()
    del data["binding"]["facts"]["orders"]["term_columns"]["channel"]
    data["binding"]["relations"]["history"] = dict(
        edge_id="history", role="channel", from_fact="orders", join_keys=[("k", "k")],
        to_source_id="sales", to_table=db.tables["returns"], temporal_mode="scd2_interval",
        valid_from_col="start_d", valid_to_col="end_d", exposed_terms={"channel": "channel"})
    temporal = DefinitionGraph.model_validate(data)
    hybrid = await parity(ex, temporal, req, engine="hybrid_streaming")
    assert hybrid.parent_total == native.parent_total and hybrid.parent_operands == native.parent_operands
    assert hybrid.full_partitions == native.full_partitions
    if node.rule_schedule:
        node.rule_schedule.slices[1].effective_predicate = PredicateExpr.model_validate(leaf("channel", "present"))
        with pytest.raises(Refusal, match="规则计划"):
            verify_logical_plan(definition, plan.logical)
        # Reseal the receipt and its inner schedule digests after altering a
        # slice. Replay must still derive the schedule from the approved graph.
        schedule["slices"][1]["effective_predicate"] = leaf("channel", "present")
        proof = native.assurance.fact_proofs["orders"]
        proof.rule_schedule_digests[scope] = material["rule_schedule_digests"]["orders"][scope] = digest(schedule)
        material["fact_proofs"]["orders"] = proof.wire()
        material.pop("proof_digest")
        material["proof_digest"] = digest([native.plan_id, material, native.assurance.wire()])
        with pytest.raises(Refusal) as replay:
            verify_replay_proofs(definition, req, native)
        assert replay.value.code == "replay_proof"


@pytest.mark.parametrize("count,scope,value", [
    (31, "population", 1), (31, "orders", 1), (39, "population", 1), (39, "orders", 1),
    (39, "orders", 0), (64, "population", 1), (64, "orders", 1), (64, "caller", 1),
])
async def test_boolean_substitution_in_numeric_plan_rejected_before_dispatch(db, count, scope, value, monkeypatch):
    definition, period = dated_rule_graph(db, count, "population" if scope == "caller" else scope)
    literal = PredicateExpr.model_validate(leaf("amount", "eq", value))
    if count < 64:
        for i, layer in enumerate(definition.rule_layers):
            layer.predicate = PredicateExpr.model_validate(leaf("amount", "eq", i))
    elif scope == "population":
        definition.facts["orders"].population = literal
    elif scope == "orders":
        definition.operands["orders"].where = literal
    req = request(period=period, scope_filters=literal if scope == "caller" else leaf("region", "ne", "C"))
    ex = await db.executor()
    monkeypatch.setattr("app.data.tally_readonly.batch", lambda *_: pytest.fail("opened connection"))
    for exact in (False, True):
        plan = ex.preview(definition, req, force_reference_engine=exact).model_copy(deep=True)
        path, = branches(plan.logical)
        node = path.population if scope != "orders" else path.aggregate.accumulators[0]
        assert bool(node.rule_schedule) == (count == 64)
        expr = node.filter_expr if scope == "orders" else node.predicate
        # Mutate the plan copy only. The authoritative graph must retain its
        # integer literal even when the planner reused a fixed predicate.
        atom, = [a for a in expr.leaves() if a.term_id == "amount" and a.values == [value]]
        atom.values[0] = bool(value)
        changed = PhysicalPlan.model_validate_json(json.dumps(plan.wire()))
        with pytest.raises(Refusal) as verification:
            verify_logical_plan(definition, changed.logical)
        assert verification.value.code == "invalid_plan"
        with pytest.raises(Refusal) as compilation:
            compile_physical_plan(definition, changed.logical, dialect=db.dialect, source_pins=ex.source_pins,
                                  actor_domain=ex.actor_domain, force_reference_engine=exact)
        assert compilation.value.code == "invalid_plan"
        with pytest.raises(Refusal) as execution:
            await ex.execute(definition, changed)
        assert execution.value.code == "invalid_plan"


@pytest.mark.parametrize("count", [39, 64])
def test_separate_schedule_recovers_only_caller_and_preserves_filter_budget(count):
    db = SimpleNamespace(tables={"orders": "orders", "orders_n": "orders_n"})
    definition, period = dated_rule_graph(db, count, "population")
    fixed = PredicateExpr(op="all", children=[leaf("amount", "gt", 0), leaf("amount", "lt", 40)])
    for owner in (definition.facts["orders"], definition.evaluation_scope):
        owner.population = fixed
        for caller in (None, leaf("amount", "ne", 20), fixed):
            req = request(period=period, scope_filters=caller)
            logical = build_logical_plan(definition, req)
            path, = branches(logical)
            assert path.population.rule_schedule is not None
            restored = LogicalPlan.model_validate_json(json.dumps(logical.wire()))
            assert verify_logical_plan(definition, restored).scope_filters == req.scope_filters
        owner.population = None

    # Two valid 65-node filters cannot share the fixed predicate slot.
    large = PredicateExpr(op="all", children=[leaf("amount", "ne", i) for i in range(64)])
    definition.facts["orders"].population = large
    with pytest.raises(Refusal) as err:
        build_logical_plan(definition, request(period=period, scope_filters=large))
    assert err.value.code == "predicate_budget"


@pytest.mark.parametrize("scope,logical_digest,plan_id", [
    ("population", "53ee1e43ddf127e483c12f63d862568d57db7802b897c675b09d498b6b4fafa4",
     "c87d402f07ed75e3bccc1859eda95b02c4fe8660d6a446a843fa86dea4af26a1"),
    ("orders", "87ead4ca8d098b36b63defe0060f64f3b4917143d12baf3913010a141876d89b",
     "d6b358d8b2a738b232a2d09ef74bdc749b52315d0476b654f6c85b3640317b7a"),
])
def test_128_node_inline_plan_keeps_existing_fingerprints(scope, logical_digest, plan_id):
    # Captured on 6c8331b5 with one 126-node schedule, a leaf and the enclosing AND.
    db = SimpleNamespace(tables={"orders": "orders", "orders_n": "orders_n"})
    definition, period = dated_rule_graph(db, 39, scope)
    logical = build_logical_plan(definition, request(period=period, scope_filters=leaf("amount", "ne", 20)))
    assert digest(logical.wire()) == logical_digest
    physical = compile_physical_plan(definition, logical, dialect="sqlite", source_pins={"sales": "pin"},
                                     actor_domain="finance")
    assert physical.plan_id == plan_id


@pytest.mark.parametrize("count,scope", [(31, "population"), (64, "orders")])
async def test_large_rule_schedule_on_native_business_clock(db, count, scope):
    definition, period = await dated_rules(db, count, scope)
    wall, local_cut = {
        "sqlite": ("DATETIME", "d || ' 06:00:00'"),
        "postgres": ("TIMESTAMP WITHOUT TIME ZONE", "d + INTERVAL '6 hours'"),
        "mysql": ("DATETIME(6)", "DATE_ADD(d, INTERVAL 6 HOUR)"),
    }[db.dialect]
    await db.execute("ALTER TABLE {orders} ADD COLUMN occurred " + wall,
                     "UPDATE {orders} SET occurred = " + local_cut)
    data = definition.wire()
    binding = data["binding"]["facts"]["orders"]
    binding["term_columns"]["day"] = binding["day_column"] = "occurred"
    binding["day_kind"] = "local_time"
    if count == 64:
        # A two-day exclusion tests the half-open range path and NOT UNKNOWN.
        # The row with a NULL channel and amount 30 qualifies on both days.
        first = data["rule_layers"][0]
        first["effective"]["start"] = period.start.isoformat()
        first.update(effect="exclude", predicate={"op": "not", "children": [first["predicate"]]})
    definition = DefinitionGraph.model_validate(data)
    result = await parity(await db.executor(), definition, request(period=period))
    expected = 60 * (count + 1) + 10 * count
    if count == 64:
        expected += 2 * 40 - (60 + 10)
    assert result.parent_operands["orders"] == str(expected)


@pytest.mark.parametrize("width", [16, 32])
async def test_oversized_rule_literals_stream_without_relaxing_sql_limits(db, width):
    definition, period = await dated_rules(db, 64, "orders")
    # Each predicate is still one legal leaf. Together they exceed the bind
    # budget, and the larger case also exceeds the statement length budget.
    for i, layer in enumerate(definition.rule_layers):
        choices = [f"rule_{i}", *(f"unused_{i}_{j}" for j in range(width - 1))]
        layer.predicate = PredicateExpr.model_validate(leaf("channel", "in", *choices))
    ex = await db.executor()
    req = request(period=period)
    plan = ex.preview(definition, req)
    assert "rule schedule" in plan.decision.fallback_reason
    assert all(len(s.params) <= 1000 and len(s.sql) <= 65536 for s in plan.statements)
    result = await parity(ex, definition, req, engine="hybrid_streaming")
    assert result.parent_operands == {"orders": str(65 * 60 + 64 * 10), "gross": str(129 * 100)}


class MidPeriodCompiler:
    """Protocol fixture for two independent require layers, one per scope."""

    proof = "a" * 64

    def detect_conflicts(self, graph, *, target_scope="population"):
        return []

    def compile_schedule(self, graph, period, *, fact_id, target_scope="population"):
        (layer,) = [r for r in graph.rule_layers if r.target_scope == target_scope]
        prefix = Period(start=period.start, end=layer.effective.start)
        day = graph.facts[fact_id].day_term
        return CompiledRuleSchedule(
            fact_id=fact_id,
            day_term=day,
            target_scope=target_scope,
            period=period,
            slices=[
                RuleWindowSlice(period=prefix),
                RuleWindowSlice(
                    period=layer.effective, active_layer_ids=[layer.layer_id], effective_predicate=layer.predicate
                ),
            ],
            lowered_predicate=PredicateExpr(
                op="any", children=[leaf(day, "lt", prefix.end.isoformat()), layer.predicate]
            ),
            mdd_proof_digest=self.proof,
        )


def rules_graph(db):
    rules = [
        {
            "layer_id": scope + "_rule",
            "effective": {"start": "2026-01-02", "end": PERIOD["end"]},
            "target_scope": scope,
            "predicate": leaf("channel", "eq", channel),
            "provenance_ref": "terms-v2",
        }
        for scope, channel in (("population", "store"), ("orders", "online"))
    ]
    data = graph(db, rules=rules).wire()
    data["operands"]["gross"] = dict(data["operands"]["orders"], operand_id="gross")
    data["operands"]["orders"]["where"] = leaf("amount", "lt", 40)
    data["formulas"]["sum_both"] = {"node_id": "sum_both", "label": "sum", "op": "add", "inputs": ["orders", "gross"]}
    data["output"] = "sum_both"
    return DefinitionGraph.model_validate(data)


def test_legacy_logical_digests_and_invalid_slice_from_custom_compiler():
    db = SimpleNamespace(tables={"orders": "orders", "orders_n": "orders_n"})
    req = request(scope_filters=leaf("region", "ne", "C"))
    # Sealed logical fingerprints from 584f7156, before piecewise execution.
    assert digest(build_logical_plan(graph(db), req).wire()) == (
        "5556dcf80b3f2af768df5fa5630a6ec21dbcd4f887e17c07d19fea57e4004cf1")
    definition = rules_graph(db)
    assert digest(build_logical_plan(definition, req).wire()) == (
        "a9905da888902d1bb7c8a84761fcf55f2bc819fe06820f3ab3e251297c5f0744")

    class InvalidSlice(MidPeriodCompiler):
        def compile_schedule(self, *args, **kwargs):
            schedule = super().compile_schedule(*args, **kwargs)
            schedule.slices[-1].effective_predicate = PredicateExpr.model_validate(leaf("channel", "eq", 1))
            return schedule

    with pytest.raises(Refusal) as error:
        build_logical_plan(definition, req, rule_compiler=InvalidSlice())
    assert error.value.code == "predicate_type"


async def test_rule_schedule_lowering_replays_caller_scope_and_both_accumulators(db):
    known = db.stamp("2026-01-03 04:00:00")
    await db.execute(
        f"""INSERT INTO {{orders}} VALUES
                     ('2026-01-01',4,11,'C',500,1,0,{known},'store'),
                     ('2026-01-01',5,11,'A',40,1,0,{known},'online')""",
        "UPDATE {orders_n} SET n=3 WHERE d='2026-01-01'",
    )
    # Exercise the default compiler as soon as the concurrent TSM implementation is present.
    compiler = None if find_spec("app.tally.tsm.rules") else MidPeriodCompiler()
    ex = await db.executor(compiler=compiler)
    definition = rules_graph(db)
    req = request(scope_filters=leaf("region", "ne", "C"))
    logical = build_logical_plan(definition, req, rule_compiler=compiler)
    restored = LogicalPlan.model_validate(logical.wire())
    assert verify_logical_plan(definition, restored, rule_compiler=compiler).scope_filters == req.scope_filters
    (branch,) = branches(restored)
    assert branch.population.stage == "population" and branch.population.predicate.children[-1] == req.scope_filters
    assert branch.aggregate.accumulators[0].filter_expr.children[0] == definition.operands["orders"].where
    assert branch.aggregate.accumulators[1].filter_expr is None
    result = await parity(ex, definition, req)
    assert result.parent_operands == {"orders": "10", "gross": "80"} and result.parent_total == "90"
    replay = result.replay_material
    assert replay["scope_filters"] == req.scope_filters.wire() and replay["parent_support"] == {"orders": 3}
    schedules = replay["rule_schedules"]["orders"]
    assert schedules.keys() == {"population", "orders"}
    assert replay["rule_schedule_digests"]["orders"] == {k: digest(s) for k, s in schedules.items()}
    assert result.assurance.fact_proofs["orders"].rule_schedule_digests == replay["rule_schedule_digests"]["orders"]
    assert all(len(s["slices"]) == 2 for s in schedules.values())


async def test_rule_proof_and_predicate_drift_fail_closed_before_dispatch(db):
    compiler = MidPeriodCompiler()
    assert isinstance(compiler, RuleCompiler)
    ex = await db.executor(compiler=compiler)
    definition = rules_graph(db)
    if not find_spec("app.tally.tsm.rules"):
        with pytest.raises(Refusal) as err:
            build_logical_plan(definition, request())
        assert err.value.code == "rule_compiler_unavailable"
    plan = ex.preview(definition, request())
    assert verify_logical_plan(definition, plan.logical, rule_compiler=compiler).scope_filters is None
    compiler.proof = "b" * 64
    with pytest.raises(Refusal) as changed:
        await ex.execute(definition, plan)
    assert changed.value.code == "invalid_plan"
    compiler.proof = "a" * 64
    for target in ("population", "orders"):
        tampered = plan.logical.model_copy(deep=True)
        (path,) = branches(tampered)
        if target == "population":
            path.population.predicate = PredicateExpr.model_validate(leaf("channel", "eq", "store"))
        else:
            path.aggregate.accumulators[0].filter_expr = definition.operands["orders"].where
        with pytest.raises(Refusal) as exc:
            verify_logical_plan(definition, tampered, rule_compiler=compiler)
        assert exc.value.code == "invalid_plan"


async def test_cross_source_dimension_upload_has_independent_pin_and_dialect(db, tmp_path):
    sources = await db.sources()
    path = tmp_path / "people.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE depts (emp INTEGER, dept TEXT, since_d DATE, until_d DATE, rev INTEGER,
                                known TEXT, cancelled INTEGER);
            INSERT INTO depts VALUES
              (11,'x','2025-12-31','2026-01-02',1,'2025-12-31T03:00:00Z',0),
              (11,'y','2026-01-02',NULL,1,'2025-12-31T03:00:00Z',0);
        """)
    conn.close()
    sources["people"] = table_versions.SourceView(
        id="people",
        name="roles",
        database=str(path),
        snapshot_id="dim-01",
        expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    definition = graph(db, roles=ROLES[:2], cross=True)
    for edge in definition.binding.relations.values():
        edge.to_table, edge.snapshot_id = "depts", "dim-01"
    ex = PlanExecutor(sources, principal=ACTOR)
    req = request(groups=["order_dept", "current_dept"], as_of=AT_CUT)
    assert v2_source_requirements(definition) == {"sales": None, "people": "dim-01"}
    preview = ex.preview(definition, req)
    assert [s.dialect for s in preview.statements] == [db.dialect, "sqlite", "sqlite"]
    result = await parity(ex, definition, req, engine="hybrid_streaming")
    assert [r["members"] for r in result.full_partitions] == [["x", "y"], ["y", "y"]]
    assert all(
        p.to_source_pin == p.to_snapshot_id == "dim-01" for p in result.assurance.fact_proofs["orders"].join_proofs
    )
    for pins in ({"sales": "s"}, {"sales": "s", "people": "stale"}):
        with pytest.raises(Refusal) as err:
            compile_physical_plan(definition, preview.logical, dialect=db.dialect, source_pins=pins, actor_domain="u")
        assert err.value.code in {"source_changed", "snapshot_changed"}
    definition.binding.relations["current_dept_edge"].snapshot_id = "dim-02"
    with pytest.raises(Refusal) as err:
        v2_source_requirements(definition)
    assert err.value.code == "version_conflict"


async def test_instant_fact_and_timestamp_intervals_share_the_business_cut(db):
    native = "TIMESTAMP(6)" if db.dialect == "mysql" else db.clock
    before = db.stamp("2026-01-01 21:59:59.999999")
    cut = db.stamp("2026-01-01 22:00:00")
    tomorrow = db.stamp("2026-01-02 22:00:00")
    start = db.stamp("2025-12-31 22:00:00")
    await db.execute(
        f"ALTER TABLE {{orders}} ADD COLUMN occurred {native} NULL",
        f"ALTER TABLE {{departments}} ADD COLUMN start_at {native} NULL",
        f"ALTER TABLE {{departments}} ADD COLUMN end_at {native} NULL",
        f"UPDATE {{orders}} SET occurred={before} WHERE k=1",
        f"UPDATE {{orders}} SET occurred={cut} WHERE k=2",
        f"UPDATE {{orders}} SET occurred={tomorrow} WHERE k=3",
        "DELETE FROM {departments} WHERE dept NOT IN ('old','new')",
        f"UPDATE {{departments}} SET start_at={start}, end_at={cut} WHERE dept='old'",
        f"UPDATE {{departments}} SET start_at={cut} WHERE dept='new'",
    )
    ex = await db.executor()
    definition = graph(db, mode="latest", roles=ROLES[:2], moved="reject_moved_day")
    binding = definition.binding.facts["orders"]
    binding.day_column = binding.term_columns["day"] = "occurred"
    binding.day_kind = "instant"
    for edge in definition.binding.relations.values():
        edge.valid_time_kind = "timestamp"
        edge.valid_from_col, edge.valid_to_col = "start_at", "end_at"
    req = request(groups=["day", "order_dept", "current_dept"], as_of=AT_CUT)
    result = await parity(ex, definition, req, engine="hybrid_streaming")
    assert [r["members"] for r in result.full_partitions] == [
        ["2026-01-01", "old", "new"],
        ["2026-01-02", "new", "new"],
        ["2026-01-03", "new", "new"],
    ]


@pytest.mark.parametrize("cross", [False, True])
async def test_static_left_join_proof_in_both_engines(db, cross):
    await db.execute("DELETE FROM {departments} WHERE dept <> 'new'", "UPDATE {orders} SET staff=NULL WHERE k=1")
    definition = graph(db, roles=[("dept", "static")], cross=cross)
    req = request(groups=["dept"])
    ex = await db.executor(cross=cross)
    result = await parity(ex, definition, req, engine="hybrid_streaming" if cross else "sql_pushdown")
    (proof,) = result.assurance.fact_proofs["orders"].join_proofs
    assert proof.role == "dept" and proof.input_fact_rows == proof.joined_rows == 3
    assert proof.temporal_mode == "static" and proof.unmatched_rows == 1
    assert [r["value"] for r in result.full_partitions] == ["10", "50"]
    definition.binding.relations["dept_edge"].unmatched_policy = "reject"
    with pytest.raises(Refusal) as err:
        await ex.run(definition, req)
    assert err.value.code == "unmatched_relation"


async def test_effective_view_cannot_reuse_its_base_table_as_a_control(db):
    definition = graph(db, mode="effective_view")
    control = definition.assurance.batch_controls[0]
    control.control_table = db.tables["orders"]
    control.control_count_column = "rev"
    ex = await db.executor()
    with pytest.raises(Refusal) as err:
        await ex.run(definition, request(as_of=AT_CUT))
    assert err.value.code == "invalid_control"


async def test_replay_binds_temporal_rules_pins_and_actual_query_sequence_offline(db):
    compiler = MidPeriodCompiler()
    original = rules_graph(db).wire()
    roles = graph(db, roles=ROLES, cross=True).wire()
    original["glossary"] = roles["glossary"]
    original["binding"]["relations"] = roles["binding"]["relations"]
    definition = DefinitionGraph.model_validate(original)
    ex = await db.executor(compiler=compiler, cross=True)
    req = request(groups=["order_dept", "current_dept"], as_of=AT_CUT)
    result = await parity(ex, definition, req, engine="hybrid_streaming")
    # The local accumulator includes both the immutable where and its rule.
    assert result.parent_operands == {"orders": "10", "gross": "40"}
    assert result.assurance.fact_proofs["orders"].join_proofs[0].joined_rows == 3

    def verify(observation):
        return verify_replay_proofs(definition, req, observation, rule_compiler=compiler)

    # Recomputing the outer digest cannot legitimize internally inconsistent evidence.
    for what in ("join", "pin", "as_of", "statement", "schedule", "fact"):
        changed = result.model_copy(deep=True)
        replay = changed.replay_material
        fp = changed.assurance.fact_proofs["orders"]
        if what == "join":
            fp.join_proofs[0].unmatched_rows = 1
            replay["join_proofs"]["orders"][0] = fp.join_proofs[0].wire()
        elif what == "pin":
            replay["source_pins"]["people"] = "stale"
        elif what == "as_of":
            replay["as_of"] = BEFORE_CUT
        elif what == "statement":
            replay["queries"][-1]["statement_digest"] = replay["statement_digests"][-1] = "1" * 64
        elif what == "schedule":
            replay["rule_schedules"]["orders"]["population"]["mdd_proof_digest"] = "0" * 64
        else:
            fp.raw_row_count += 1
        replay["fact_proofs"]["orders"] = fp.wire()
        replay.pop("proof_digest")
        replay["proof_digest"] = digest([changed.plan_id, replay, changed.assurance.wire()])
        with pytest.raises(Refusal) as err:
            verify(changed)
        assert err.value.code == "replay_proof"


async def test_multi_branch_local_role_and_native_fact_statements_are_dispatched_once(db):
    await add_facts(db)
    ex = await db.executor(cross=True)
    definition = graph(db, n_facts=3, roles=ROLES[:1], cross=True)
    definition.facts["orders"].population = PredicateExpr.model_validate(leaf("order_dept", "eq", "new"))
    result = await parity(ex, definition, request(as_of=AT_CUT), engine="hybrid_streaming")
    assert result.parent_operands == {"orders": "50", "returns": "13", "capacity": "110"}
    assert result.replay_material["parent_support"] == {"orders": 2, "returns": 2, "capacity": 3}
    assert result.assurance.fact_proofs["orders"].join_proofs[0].joined_rows == 3
    assert not result.assurance.fact_proofs["returns"].join_proofs
    reads = [r for r in result.replay_material["queries"] if r["nodes"] != ["assurance"]]
    assert [(r["fact_id"], r["source_id"]) for r in reads] == [
        ("capacity", "sales"),
        ("orders", "people"),
        ("orders", "sales"),
        ("returns", "sales"),
    ]


async def test_same_grain_can_repeat_by_business_day_only_when_declared(db):
    ex = await db.executor()
    await db.execute("UPDATE {orders} SET k=1")
    req = request(groups=["day"], as_of=AT_CUT)
    for mode in ("latest", "increments"):
        assert (await parity(ex, graph(db, mode=mode), req)).parent_total == "60"
        with pytest.raises(Refusal) as moved:
            await ex.run(graph(db, mode=mode, moved="reject_moved_day"), req)
        assert moved.value.code == "moved_day_revision"


async def test_empty_fact_and_no_matching_role_emit_zero_match_proof(db):
    await db.execute("DELETE FROM {orders}", "UPDATE {orders_n} SET n=0")
    ex = await db.executor(cross=True)
    definition = graph(db, mode="latest", roles=ROLES[:1], unmatched="reject", cross=True)
    result = await parity(ex, definition, request(groups=["order_dept"], as_of=AT_CUT), engine="hybrid_streaming")
    (proof,) = result.assurance.fact_proofs["orders"].join_proofs
    assert proof.input_fact_rows == proof.joined_rows == proof.max_matches_per_fact == proof.unmatched_rows == 0
    assert result.parent_total == "0" and result.full_partitions == []


async def test_three_facts_preserve_entry_exit_coordinates_across_periods(db):
    from app.tally.tae.contributions import contributions

    await add_facts(db)
    ex = await db.executor()
    definition = graph(db, n_facts=3)
    req = request(
        period={"start": "2026-01-02", "end": "2026-01-03"},
        reference_period={"start": "2026-01-01", "end": "2026-01-02"},
    )
    for reference in (False, True):
        before = await ex.run(definition, req, side="reference", force_reference_engine=reference)
        after = await ex.run(definition, req, side="target", force_reference_engine=reference)
        assert verify_replay_proofs(definition, req, before, side="reference") == before.assurance
        assert before.parent_total == "105" and after.parent_total == "15"
        paired = contributions(definition, before, after, ratio=False)
        assert paired["check"] == "verified" and paired["total"] == "-90"
        rows = {row["members"][0]: row for row in paired["rows"]}
        assert rows["A"]["net"] == "-110" and rows["A"]["coordinates"][1] is None
        assert rows["D"]["net"] == "-5" and rows["D"]["coordinates"][0] is None
        assert rows["B"]["net"] == "25" and all(rows["B"]["coordinates"])


def reseal(result):
    """Refresh every redundant receipt copy as an adversary with no new read could."""
    replay = result.replay_material
    proofs = result.assurance.wire()["fact_proofs"]
    replay["fact_proofs"] = proofs
    replay["join_proofs"] = {k: v["join_proofs"] for k, v in proofs.items()}
    replay["statement_digests"] = [q["statement_digest"] for q in replay["queries"]]
    result.assurance.control_digest = digest({k: p["control_digest"] for k, p in proofs.items()})
    del replay["proof_digest"]
    replay["proof_digest"] = digest([result.plan_id, replay, result.assurance.wire()])


async def test_replay_reconstructs_ordered_daily_controls_and_support_per_fact(db):
    await add_facts(db)
    await db.execute("DELETE FROM {returns}", "UPDATE {returns_n} SET n=0")
    ex = await db.executor()
    definition, req = graph(db, n_facts=3), request()
    result = await parity(ex, definition, req)
    for change in (
        "empty_days",
        "no_control",
        "substitute",
        "order",
        "zero_support",
        "child",
        "count",
        "daily",
        "digest",
    ):
        changed = result.model_copy(deep=True)
        proofs = changed.assurance.fact_proofs
        replay = changed.replay_material
        orders = proofs["orders"]
        reads = replay["queries"]
        checks = [r for r in reads if r["fact_id"] == "orders" and r["nodes"] == ["assurance"]]
        if change == "empty_days":
            proofs["capacity"].verified_empty_days = proofs["returns"].verified_empty_days
            proofs["returns"].verified_empty_days = []
        elif change == "no_control":
            reads.remove(checks[-1])
            orders.statement_digests.pop()
        elif change == "substitute":
            checks[-1]["statement_digest"] = orders.statement_digests[-1] = proofs["capacity"].statement_digests[-1]
        elif change == "order":
            a, b = reads.index(checks[-1]), reads.index(checks[-2])
            reads[a], reads[b] = reads[b], reads[a]
            orders.statement_digests[-2:] = reversed(orders.statement_digests[-2:])
        elif change == "zero_support":
            replay["parent_support"]["orders"] = 0
        elif change == "child":
            row = changed.full_partitions[0]
            row["returns"] = row["operands"]["returns"] = "1"
            replay["partition_digest"] = digest(changed.full_partitions)
        elif change == "count":
            orders.raw_row_count = replay["raw_counts"]["orders"] = 5
        elif change == "daily":
            daily = replay["proof_inputs"]["orders"]["daily_counts"]
            daily["2026-01-01"], daily["2026-01-02"] = 0, 2
        else:
            orders.control_digest = proofs["returns"].control_digest
        reseal(changed)
        with pytest.raises(Refusal) as err:
            verify_replay_proofs(definition, req, changed)
        assert err.value.code == "replay_proof", change


async def test_replay_rejects_control_read_substituted_for_static_join(db):
    await db.execute("DELETE FROM {departments} WHERE dept <> 'new'")
    ex = await db.executor()
    definition = graph(db, roles=[("dept", "static")])
    req = request(groups=["dept"])
    for ref in (False, True):
        result = await ex.run(definition, req, force_reference_engine=ref)
        fp = result.assurance.fact_proofs["orders"]
        (join,) = fp.join_proofs
        assert join.statement_digests != [fp.statement_digests[-1]]
        join.statement_digests = [fp.statement_digests[-1]]
        join.proof_digest = digest({k: v for k, v in join.wire().items() if k != "proof_digest"})
        reseal(result)
        with pytest.raises(Refusal) as err:
            verify_replay_proofs(definition, req, result)
        assert err.value.code == "replay_proof"


@pytest.mark.parametrize("case", ["facts", "roles", "operands"])
async def test_json_mapping_order_never_changes_logical_physical_or_offline_replay(db, case):
    req = request()
    if case == "facts":
        await add_facts(db)
        original = graph(db, n_facts=3)
    elif case == "roles":
        original = graph(db, roles=ROLES)
        req = request(groups=[r for r, _ in ROLES], as_of=AT_CUT)
    else:
        original = rules_graph(db)
    ex = await db.executor(compiler=MidPeriodCompiler())
    restored = DefinitionGraph.model_validate(json.loads(json.dumps(original.wire(), sort_keys=True)))
    assert original == restored
    for ref in (False, True):
        plan = ex.preview(original, req, force_reference_engine=ref)
        other = ex.preview(restored, req, force_reference_engine=ref)
        assert plan.logical == other.logical and plan.plan_id == other.plan_id and plan == other
        serialized = PhysicalPlan.model_validate(json.loads(json.dumps(plan.wire(), sort_keys=True)))
        first, second = await ex.execute(original, plan), await ex.execute(restored, serialized)
        assert first.plan_id == second.plan_id and first.replay_material == second.replay_material
        assert verify_replay_proofs(restored, req, first, rule_compiler=ex.rule_compiler) == first.assurance


async def test_day_alias_cannot_split_an_entity_revision_key(db):
    await db.execute("UPDATE {orders} SET k=1, rev=2 WHERE k=2")
    ex = await db.executor()
    wire = graph(db, mode="latest", moved="reject_moved_day").wire()
    wire["glossary"]["terms"]["date_alias"] = dict(wire["glossary"]["terms"]["id"], term_id="date_alias")
    wire["binding"]["facts"]["orders"]["term_columns"]["date_alias"] = "d"
    wire["facts"]["orders"]["grain_terms"].append("date_alias")
    definition = DefinitionGraph.model_validate(wire)
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            ex.preview(definition, request(), force_reference_engine=ref)
        assert err.value.code == "moved_day_revision"
    (branch,) = branches(ex.preview(graph(db, mode="latest", moved="reject_moved_day"), request()).logical)
    builder = FactSQL(definition, branch, db.dialect)
    for query in (builder.moved_day_query, builder.revision_keys):
        with pytest.raises(Refusal) as err:
            query()
        assert err.value.code == "moved_day_revision"


async def test_varchar_revision_cannot_silently_rank_9_ahead_of_10(db):
    await db.execute(
        "ALTER TABLE {orders} ADD COLUMN ordinal VARCHAR(12)",
        "ALTER TABLE {orders} ADD COLUMN revision_at {clock} NULL",
        "ALTER TABLE {departments} ADD COLUMN ordinal VARCHAR(12)",
        "UPDATE {orders} SET ordinal='9', rev=9",
        """INSERT INTO {orders} SELECT d,k,staff,region,100,10,cancelled,known,channel,'10',NULL
           FROM {orders} WHERE k=1""",
        "UPDATE {orders} SET revision_at=" + db.stamp("2026-01-03 04:00:00") + " WHERE rev=9",
        "UPDATE {orders} SET revision_at=" + db.stamp("2026-01-03 05:00:00") + " WHERE rev=10",
    )
    ex = await db.executor()
    definition = graph(db, mode="latest")
    assert (await parity(ex, definition, request())).parent_total == "150"
    if db.dialect != "sqlite":
        definition.binding.facts["orders"].revision_column = "revision_at"
        assert (await parity(ex, definition, request())).parent_total == "150"
    definition.binding.facts["orders"].revision_column = "ordinal"
    lookup = graph(db, roles=ROLES[:1])
    lookup.binding.relations["order_dept_edge"].revision_col = "ordinal"
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert err.value.code == "revision_conflict"
        with pytest.raises(Refusal) as err:
            await ex.run(lookup, request(groups=["order_dept"]), force_reference_engine=ref)
        assert err.value.code == "revision_conflict"
    if db.dialect == "sqlite":
        # The declared INTEGER affinity alone does not certify a SQLite row.
        await db.execute("UPDATE {orders} SET rev='bogus' WHERE rev=9 AND k=1")
        with pytest.raises(Refusal) as err:
            await ex.run(graph(db, mode="latest"), request())
        assert err.value.code == "revision_conflict"


async def test_exact_text_join_group_and_predicate_ignore_default_collation(db):
    text_type = {
        "sqlite": "TEXT COLLATE NOCASE",
        "mysql": "VARCHAR(8)",  # Default MySQL 8 collation is utf8mb4_0900_ai_ci.
        "postgres": "VARCHAR(8)",
    }[db.dialect]
    await db.execute(
        f"ALTER TABLE {{orders}} ADD COLUMN code {text_type}",
        f"ALTER TABLE {{departments}} ADD COLUMN code {text_type}",
        "UPDATE {orders} SET code=region",
        "UPDATE {departments} SET code='A' WHERE dept='old'",
        "UPDATE {departments} SET code='b' WHERE dept='new'",
    )
    ex = await db.executor()
    definition = graph(db, roles=[("dept", "static"), *ROLES[:1]])
    definition.binding.facts["orders"].term_columns["region"] = "code"
    definition.binding.relations["dept_edge"].join_keys = [("code", "code")]
    definition.operands["orders"].where = PredicateExpr.model_validate(leaf("dept", "present"))
    for groups, engine in ((["dept"], "sql_pushdown"), (["dept", "order_dept"], "hybrid_streaming")):
        result = await parity(ex, definition, request(groups=groups, as_of=AT_CUT), engine=engine)
        assert result.parent_total == "40"
        assert result.assurance.fact_proofs["orders"].join_proofs[0].unmatched_rows == 1
    await db.execute("UPDATE {orders} SET code='b' WHERE k=3")
    definition.operands["orders"].where = PredicateExpr.model_validate(leaf("region", "in", "A", "B"))
    for groups, engine in ((["region"], "sql_pushdown"), (["region", "order_dept"], "hybrid_streaming")):
        result = await parity(ex, definition, request(groups=groups, as_of=AT_CUT), engine=engine)
        assert {r["region"]: r["value"] for r in result.full_partitions} == {"A": "10", "B": "20", "b": "0"}


async def test_naive_interval_bounds_use_the_business_zone_at_the_cut(db):
    wall = {"sqlite": "TEXT", "postgres": "TIMESTAMP WITHOUT TIME ZONE", "mysql": "DATETIME(6)"}[db.dialect]
    await db.execute(
        f"ALTER TABLE {{departments}} ADD COLUMN starts {wall}",
        f"ALTER TABLE {{departments}} ADD COLUMN ends {wall}",
        "DELETE FROM {departments} WHERE dept <> 'new'",
        "UPDATE {departments} SET starts='2026-01-01 06:00:00', ends='2026-01-03 06:00:00'",
    )
    ex = await db.executor()
    definition = graph(db, roles=ROLES[:1])
    edge = definition.binding.relations["order_dept_edge"]
    edge.valid_time_kind, edge.valid_from_col, edge.valid_to_col = "timestamp", "starts", "ends"
    result = await parity(
        ex, definition, request(groups=["day", "order_dept"], as_of=AT_CUT), engine="hybrid_streaming"
    )
    assert [r["order_dept"] for r in result.full_partitions] == ["new", "new", "__unknown__"]


@pytest.mark.parametrize("member", ["static", "lookup", "direct"])
async def test_reserved_unknown_never_collides_with_a_real_value(db, member):
    await db.execute(
        "DELETE FROM {departments} WHERE dept <> 'new'",
        "UPDATE {orders} SET staff=NULL WHERE k=1",
        "UPDATE {departments} SET dept='__unknown__'",
        "UPDATE {orders} SET channel='__unknown__' WHERE k=3",
    )
    ex = await db.executor()
    definition = graph(db, roles=[("dept", "static"), *ROLES[:1]])
    req = request(groups=[{"static": "dept", "lookup": "order_dept", "direct": "channel"}[member]])
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(definition, req, force_reference_engine=ref)
        assert err.value.code == "reserved_member"


@pytest.mark.parametrize("scope", ["where", "population", "request", "rule"])
async def test_noncanonical_date_literal_is_refused_before_dispatch(db, scope):
    ex = await db.executor(compiler=MidPeriodCompiler())
    definition = rules_graph(db) if scope == "rule" else graph(db)
    bad = PredicateExpr.model_validate(leaf("day", "in", "20260102", "2026-W01-5"))
    if scope == "where":
        definition.operands["orders"].where = bad
    elif scope == "population":
        definition.facts["orders"].population = bad
    elif scope == "rule":
        definition.rule_layers[0].predicate = bad
    req = request(scope_filters=bad if scope == "request" else None)
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            ex.preview(definition, req, force_reference_engine=ref)
        assert err.value.code == "predicate_type"


async def test_partial_revision_failure_cannot_certify_global_empty_days(db):
    await add_facts(db)
    await db.execute(
        "DELETE FROM {capacity}",
        "UPDATE {capacity_n} SET n=0",
        "INSERT INTO {orders} SELECT * FROM {orders} WHERE k=1",
    )
    ex = await db.executor()
    definition = graph(db, mode="latest", n_facts=3)
    definition.facts = dict(sorted(definition.facts.items()))
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert err.value.code == "revision_conflict"
        receipt = err.value.details["assurance"]
        assert receipt["verified_empty_days"] == []
        assert len(receipt["fact_proofs"]["capacity"]["verified_empty_days"]) == 3
        assert "returns" not in receipt["fact_proofs"]


async def test_offline_roster_requires_original_normalized_and_observed_reads(db, tmp_path):
    entries = [(f"2026-01-0{i}", str(i)) for i in range(1, 5)]
    path = tmp_path / "due.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE due(d DATE, k TEXT)")
        conn.executemany("INSERT INTO due VALUES (?, ?)", entries)
    conn.close()
    sources = await db.sources()
    sources["roster"] = table_versions.SourceView(
        id="roster",
        name="Roster",
        database=str(path),
        snapshot_id="due-01",
        expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    wire = graph(db).wire()
    wire["glossary"]["terms"]["id"]["value_kind"] = "number"
    wire["assurance"]["rosters"] = [
        {
            "fact_id": "orders",
            "source_id": "roster",
            "table": "due",
            "snapshot_id": "due-01",
            "day_column": "d",
            "key_columns": ["k"],
            "content_digest": digest(entries),
            "independent_attested": True,
        }
    ]
    definition = DefinitionGraph.model_validate(wire)
    ex = PlanExecutor(sources, principal=ACTOR)
    req = request(requested_assurance="L3")
    result = await parity(ex, definition, req)
    assert result.assurance.achieved_level == "L3"
    checks = [r for r in result.replay_material["queries"] if r["nodes"] == ["assurance"]]
    assert [(r["source_id"], r["rows"]) for r in checks[1:4]] == [("roster", 4), ("sales", 3), ("roster", 4)]
    for index in (1, 2, 3):
        changed = result.model_copy(deep=True)
        changed.replay_material["queries"].pop(index)
        changed.assurance.fact_proofs["orders"].statement_digests.pop(index)
        reseal(changed)
        with pytest.raises(Refusal) as err:
            verify_replay_proofs(definition, req, changed)
        assert err.value.code == "replay_proof"


async def test_every_control_including_watermark_is_required_on_replay(db):
    await db.execute(
        "ALTER TABLE {orders_n} ADD COLUMN closed {clock}",
        "UPDATE {orders_n} SET closed=" + db.stamp("2026-01-04 01:00:00"),
    )
    wire = graph(db).wire()
    wire["assurance"]["batch_controls"][0].update(
        table=db.tables["orders_n"], watermark_column="closed", max_lateness_minutes=30
    )
    definition = DefinitionGraph.model_validate(wire)
    ex = await db.executor()
    req = request(as_of="2026-01-04T02:00:00Z")
    result = await parity(ex, definition, req)
    for mutation in ("omit", "expired", "rows"):
        changed = result.model_copy(deep=True)
        replay = changed.replay_material
        if mutation == "omit":
            replay["queries"].pop(-2)
            changed.assurance.fact_proofs["orders"].statement_digests.pop()
        elif mutation == "expired":
            replay["proof_inputs"]["orders"]["controls"][-1][-1] = "2026-01-02T12:00:00Z"
        else:
            replay["queries"][-2]["rows"] = 0
        reseal(changed)
        with pytest.raises(Refusal) as err:
            verify_replay_proofs(definition, req, changed)
        assert err.value.code == "replay_proof"


async def test_l1_exploration_preserves_missing_days_and_never_claims_controls(db):
    definition = graph(db)
    definition.lifecycle = "draft_explore"
    await db.execute("DELETE FROM {orders} WHERE k=3")
    req = request(requested_assurance="L1", groups=[])
    result = await parity(await db.executor(), definition, req)
    assert result.assurance.achieved_level == "L1" and result.assurance.control_digest is None
    assert result.assurance.missing_days == [date(2026, 1, 3)] and not result.assurance.verified_empty_days
    assert result.replay_material["proof_inputs"]["orders"]["controls"] == []


async def test_wall_clock_visibility_and_role_winners_use_the_same_cutoff(db):
    wall = {"sqlite": "TEXT", "postgres": "TIMESTAMP WITHOUT TIME ZONE", "mysql": "DATETIME(6)"}[db.dialect]
    await db.execute(
        f"ALTER TABLE {{departments}} ADD COLUMN recorded {wall}",
        f"ALTER TABLE {{orders}} ADD COLUMN recorded {wall}",
        "DELETE FROM {departments} WHERE dept NOT IN ('old','new','corrected')",
        "UPDATE {departments} SET recorded='2026-01-04 05:59:59' WHERE dept='old'",
        "UPDATE {departments} SET recorded='2026-01-04 06:00:00' WHERE dept='new'",
        "UPDATE {departments} SET recorded='2026-01-04 06:00:01' WHERE dept='corrected'",
        "UPDATE {orders} SET recorded='2026-01-04 06:00:00'",
        "UPDATE {orders} SET recorded='2026-01-04 06:00:01' WHERE k=3",
        "UPDATE {orders_n} SET n=0 WHERE d='2026-01-03'",
    )
    ex = await db.executor()
    definition = graph(db, roles=[("dept", "as_of")])
    definition.binding.facts["orders"].known_at_column = "recorded"
    edge = definition.binding.relations["dept_edge"]
    edge.known_at_col, edge.revision_col = "recorded", None
    assert (await parity(ex, definition, request(as_of=AT_CUT))).parent_total == "30"
    result = await parity(ex, definition, request(groups=["dept"], as_of=AT_CUT), engine="hybrid_streaming")
    assert [(r["dept"], r["value"]) for r in result.full_partitions] == [("new", "30")]


def assert_replay_rejects_match_counts(definition, req, result, *, unmatched, maximum):
    changed = result.model_copy(deep=True)
    (join,) = changed.assurance.fact_proofs["orders"].join_proofs
    join.unmatched_rows = unmatched
    join.max_matches_per_fact = maximum
    join.proof_digest = digest({k: v for k, v in join.wire().items() if k != "proof_digest"})
    reseal(changed)
    assert changed.replay_material["queries"] == result.replay_material["queries"]
    assert changed.full_partitions == result.full_partitions
    with pytest.raises(Refusal) as err:
        verify_replay_proofs(definition, req, changed)
    assert err.value.code == "replay_proof"


async def test_replay_empty_lookup_receipt_cannot_prove_a_match(db):
    await db.execute("DELETE FROM {departments}")
    ex = await db.executor(cross=True)
    definition = graph(db, roles=ROLES[:1], cross=True)
    req = request(groups=["order_dept"], as_of=AT_CUT)
    for ref in (False, True):
        result = await ex.run(definition, req, force_reference_engine=ref)
        assert verify_replay_proofs(definition, req, result) == result.assurance
        (jp,) = result.assurance.fact_proofs["orders"].join_proofs
        (lookup,) = [r for r in result.replay_material["queries"] if r["statement_digest"] == jp.statement_digests[1]]
        assert lookup["rows"] == 0 and (jp.unmatched_rows, jp.max_matches_per_fact) == (3, 0)
        assert result.full_partitions[0]["order_dept"] == "__unknown__"
        assert_replay_rejects_match_counts(definition, req, result, unmatched=0, maximum=1)
        assert_replay_rejects_match_counts(definition, req, result, unmatched=2, maximum=1)


@pytest.mark.parametrize("cross", [False, True])
async def test_replay_nonnull_role_support_requires_enough_matched_facts(db, cross):
    await db.execute("DELETE FROM {departments} WHERE dept <> 'new'")
    wire = graph(db, roles=[("dept", "static")], cross=cross).wire()
    # Two exposed terms on one role describe the same three matches.
    wire["glossary"]["terms"]["label"] = dict(wire["glossary"]["terms"]["dept"], term_id="label")
    wire["binding"]["relations"]["dept_edge"]["exposed_terms"]["label"] = "dept"
    definition = DefinitionGraph.model_validate(wire)
    ex = await db.executor(cross=cross)
    req = request(groups=["region", "dept", "label"])
    for ref in (False, True):
        result = await ex.run(definition, req, force_reference_engine=ref)
        assert verify_replay_proofs(definition, req, result) == result.assurance
        assert [r["support"]["orders"] for r in result.full_partitions] == [2, 1]
        assert all(r["dept"] == r["label"] == "new" for r in result.full_partitions)
        assert_replay_rejects_match_counts(definition, req, result, unmatched=3, maximum=0)
        assert_replay_rejects_match_counts(definition, req, result, unmatched=1, maximum=1)
        assert_replay_rejects_match_counts(definition, req, result, unmatched=0, maximum=0)


@pytest.mark.parametrize("cross", [False, True])
@pytest.mark.parametrize("empty_orders", [False, True])
async def test_replay_ignores_returns_only_group_in_orders_join_proof(db, cross, empty_orders):
    await add_facts(db)
    await db.execute("DELETE FROM {departments}", "UPDATE {returns} SET region='new'")
    if empty_orders:
        await db.execute("DELETE FROM {orders}", "UPDATE {orders_n} SET n=0")
    wire = graph(db, n_facts=2, roles=[("dept", "static")], cross=cross).wire()
    wire["binding"]["facts"]["returns"]["term_columns"]["dept"] = "region"
    definition = DefinitionGraph.model_validate(wire)
    ex = await db.executor(cross=cross)
    result = await parity(
        ex, definition, request(groups=["dept"]), engine="hybrid_streaming" if cross else "sql_pushdown"
    )
    rows = {r["dept"]: r for r in result.full_partitions}
    assert rows["new"]["support"] == {"orders": 0, "returns": 2}
    assert rows["new"]["operands"] == {"orders": "0", "returns": "13"}
    orders = result.assurance.fact_proofs["orders"]
    (join,) = orders.join_proofs
    assert join.max_matches_per_fact == 0
    assert join.input_fact_rows == join.unmatched_rows == (0 if empty_orders else 3)
    if empty_orders:
        assert len(orders.verified_empty_days) == 3 and set(rows) == {"new"}
    else:
        assert rows["__unknown__"]["support"] == {"orders": 3, "returns": 0}


@pytest.mark.parametrize("fixed_side", ["fact", "dimension"])
async def test_fixed_width_char_padding_agrees_across_native_and_local_joins(db, fixed_side):
    left, right = ("CHAR(3)", "VARCHAR(3)") if fixed_side == "fact" else ("VARCHAR(3)", "CHAR(3)")
    # PostgreSQL pads B to three characters in the stored CHAR column. SQLite
    # needs explicit padding to exercise the same input at the driver boundary.
    padded = "B  " if db.dialect == "sqlite" else "B"
    fact_b, dim_b = (padded, "B") if fixed_side == "fact" else ("B", padded)
    await db.execute(
        f"ALTER TABLE {{orders}} ADD COLUMN code {left}",
        f"ALTER TABLE {{departments}} ADD COLUMN code {right}",
        f"UPDATE {{orders}} SET code=CASE WHEN k=2 THEN '{fact_b}' ELSE 'ABC' END",
        "UPDATE {departments} SET code='ABC' WHERE dept='old'",
        f"UPDATE {{departments}} SET code='{dim_b}' WHERE dept='new'",
    )
    for cross, temporal in ((False, False), (False, True), (True, False)):
        ex = await db.executor(cross=cross)
        definition = graph(db, roles=[("dept", "static"), *ROLES[:1]], cross=cross)
        definition.binding.facts["orders"].term_columns["region"] = "code"
        edge = definition.binding.relations["dept_edge"]
        edge.join_keys = [("code", "code")]
        edge.exposed_terms["dept"] = "code"
        definition.operands["orders"].where = PredicateExpr.model_validate(leaf("dept", "present"))
        groups = ["region", "dept"] + (["order_dept"] if temporal else [])
        req = request(groups=groups, as_of=AT_CUT)
        engine = "hybrid_streaming" if cross or temporal else "sql_pushdown"
        result = await parity(ex, definition, req, engine=engine)
        assert result.parent_total == "60"
        assert {(r["region"], r["dept"]) for r in result.full_partitions} == {("ABC", "ABC"), ("B", "B")}
        proof = next(jp for jp in result.assurance.fact_proofs["orders"].join_proofs if jp.role == "dept")
        assert (proof.unmatched_rows, proof.max_matches_per_fact) == (0, 1)
        # A space explicitly stored in the VARCHAR key is significant.
        table, condition = ("{departments}", "dept='new'") if fixed_side == "fact" else ("{orders}", "k=2")
        await db.execute(f"UPDATE {table} SET code='B ' WHERE {condition}")
        result = await parity(ex, definition, req, engine=engine)
        assert result.parent_total == "40"
        proof = next(jp for jp in result.assurance.fact_proofs["orders"].join_proofs if jp.role == "dept")
        assert proof.unmatched_rows == 1
        await db.execute(f"UPDATE {table} SET code='B' WHERE {condition}")


async def test_fixed_width_group_and_predicate_use_live_type_without_a_join(db):
    declaration = "BPCHAR(3)" if db.dialect == "postgres" else "CHARACTER(3)"
    await db.execute(
        f"ALTER TABLE {{orders}} ADD COLUMN code {declaration}",
        "UPDATE {orders} SET code=CASE WHEN k=2 THEN 'B  ' ELSE ' A ' END",
    )
    definition = graph(db)
    binding = definition.binding.facts["orders"]
    binding.term_columns["region"] = "code"
    binding.cancelled_column = None
    definition.operands["orders"].where = PredicateExpr.model_validate(leaf("region", "eq", "B"))
    result = await parity(await db.executor(), definition, request())
    assert result.parent_total == "20"
    assert {r["region"]: r["value"] for r in result.full_partitions} == {" A": "0", "B": "20"}
