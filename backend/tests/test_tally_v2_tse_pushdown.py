"""Real managed reads through the frozen V2 contracts, including exact differential checks."""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import sqlglot
from pydantic import ValidationError
from sqlglot import exp

from app.data import engine, table_versions, tally_readonly
from app.tally.contracts import Refusal, digest
from app.tally.tse import assurance, database
from app.tally.tse.executor_v2 import PlanExecutor, execute_request
from app.tally.tse.planner_v2 import branches, build_logical_plan
from app.tally.tse.pushdown import FactSQL, compile_physical_plan
from app.tally.v2_contracts import (
    AggregateNode, AlignNode, DefinitionGraph, ExecutionRequestV2, FilterNode, NumericPolicy,
    PlanExecutor as PlanProtocol, PredicateExpr, TypedParam,
)
from tests.tally_sqlite_writer import crash_control, spilled_control

FRIDAY = "2026-01-02"
PERIOD = dict(start=FRIDAY, end="2026-01-03")
ACTOR = SimpleNamespace(role="user", username="finance", groups=())
FACTS = [
    (1, "EAST", "ONLINE", "PAID", 50, 1),
    (2, "EAST", "STORE", "PAID", 25, 1),
    (3, "WEST", "ONLINE", "PAID", 10, 1),
    (4, "WEST", None, "PAID", 15, 1),
    (5, "WEST", "ONLINE", "VOID", 999, 1),
    (6, "WEST", "ONLINE", "PAID", 101, 2),
]
CONTROL = dict(source_id="sales", fact_id="orders", control_table="totals", control_day_column="d",
               control_count_column="n")
WATERMARK = dict(source_id="sales", fact_id="orders", table="batches", watermark_column="watermark",
                 watermark_closed_at_col="closed_at", max_lateness_minutes=60)


def leaf(term, op, *values):
    return dict(op="leaf", leaf=dict(term_id=term, op=op, values=list(values)))


def request(**changes):
    return ExecutionRequestV2.model_validate(dict(
        release_id="rr", period=PERIOD, groups=["region"], requested_assurance="L2",
        scope_filters=leaf("tenant", "eq", 1), display=dict(filters=[dict(dimension="region", members=["EAST"])]),
    ) | changes)


def graph(*, controls=(CONTROL,), roster=None, numeric=None, draft=False, joins=False):
    terms = {"day": ("date", "date"), "id": ("identity", "identity"), "region": ("dimension", "code"),
             "channel": ("attribute", "code"), "status": ("attribute", "text"), "amount": ("measure", "number"),
             "tenant": ("attribute", "number")}
    fields = {k: k for k in terms}
    relations = {}
    if joins:
        del fields["region"]
        relations["location"] = dict(edge_id="location", from_fact="orders", to_source_id="sales",
                                     to_table="locations", role="location", join_keys=[("region", "code")],
                                     exposed_terms={"region": "name"})
    operand = dict(fact_id="orders", measure_term="amount", unit="CNY")
    return DefinitionGraph.model_validate(dict(
        lifecycle="draft_explore" if draft else "published", object_id="online", name="Share", owner="finance",
        glossary=dict(terms={k: dict(term_id=k, display_name=k, kind=kind, value_kind=value_kind)
                             for k, (kind, value_kind) in terms.items()}),
        evaluation_scope=dict(population=leaf("status", "eq", "PAID"), calendar_zone="UTC"),
        facts={"orders": dict(fact_id="orders", label="Orders", grain_terms=["id"], day_term="day",
                              population=leaf("tenant", "gt", "0"))},
        operands={"num": dict(**operand, operand_id="num", label="Online", where=dict(op="all", children=[
            dict(op="not", children=[leaf("channel", "eq", "STORE")]), leaf("amount", "gt", "0.00")])),
                  "den": dict(**operand, operand_id="den", label="Total")},
        formulas={"ratio": dict(node_id="ratio", label="Ratio", op="divide", inputs=["num", "den"])},
        output="ratio", display_format="percent", policy=dict(ratio=["num", "den"], compare="percentage_points"),
        numeric=numeric or {}, assurance=dict(minimum_publish_level="L3" if roster else "L2",
                                             batch_controls=list(controls), roster=roster),
        binding=dict(calendar=dict(zone="UTC"), relations=relations, facts={
            "orders": dict(fact_id="orders", source_id="sales", table="orders", day_column="day", term_columns=fields)
        })))


def source(tmp_path, *, rows=FACTS, data_type="INTEGER"):
    path = tmp_path / "sales.db"
    with sqlite3.connect(path) as db:
        db.execute(f"CREATE TABLE orders (day DATE, id INTEGER, region TEXT, channel TEXT, status TEXT, "
                   f"amount {data_type}, tenant INTEGER)")
        db.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)", [(FRIDAY, *row) for row in rows])
        db.execute("CREATE TABLE totals(d DATE, n INTEGER)")
        db.executemany("INSERT INTO totals VALUES (?, ?)", [(FRIDAY, len(rows)), ("2026-01-03", 0), ("2026-01-04", 0)])
        db.executescript("""
            CREATE TABLE batches(watermark TEXT, closed_at TEXT);
            INSERT INTO batches VALUES ('2026-01-03T00:00:00Z', '2026-01-03T01:00:00Z');
            CREATE TABLE locations(code TEXT, name TEXT);
            INSERT INTO locations VALUES ('EAST', 'EAST'), ('WEST', 'WEST');
        """)
    db.close()
    return table_versions.SourceView(id="sales", name="Sales", origin="manual", database=str(path), immutable=False)


def independent(tmp_path, ids=range(1, 7)):
    path = tmp_path / "obligations.db"
    keys = [(FRIDAY, str(i)) for i in ids]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE roster(d DATE, k TEXT)")
        db.executemany("INSERT INTO roster VALUES (?,?)", keys)
    db.close()
    ref = dict(source_id="expected", table="roster", snapshot_id="snap-01", day_column="d", key_columns=["k"],
               fact_id="orders", content_digest=digest(sorted(keys)), independent_attested=True)
    snapshot = table_versions.SourceView(id="expected", name="Roster", database=str(path), snapshot_id="snap-01",
                                         expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    return ref, snapshot


def executor(*sources):
    return PlanExecutor({s.id: s for s in sources}, principal=ACTOR)


def equal(left, right):
    assert left.replay_material["decision"]["engine"] == "sql_pushdown"
    assert right.replay_material["decision"]["engine"] == "python_exact_ref"
    for key in ("parent_total", "parent_operands", "full_partitions", "displayed_rows", "hidden_net", "assurance"):
        assert getattr(left, key) == getattr(right, key)


@pytest.mark.parametrize("dialect", ["sqlite", "postgres", "mysql", "oracle"])
def test_all_values_are_bound_including_negation_and_join(dialect):
    definition = graph(joins=True)
    poison = " x' OR 1=1 ; -- "
    req = request(scope_filters=leaf("status", "not_in", poison, "abc"))
    logical = build_logical_plan(definition, req, release_fingerprint="a" * 32)
    assert [n.kind for n in logical.nodes.values()] == [
        "scan", "join", "filter", "aggregate", "formula_eval", "assurance_check", "display_project"]
    population = next(n for n in logical.nodes.values() if isinstance(n, FilterNode))
    assert population.stage == "population"
    assert population.predicate.children == [definition.evaluation_scope.population,
                                            definition.facts["orders"].population, req.scope_filters]
    agg, = [n for n in logical.nodes.values() if isinstance(n, AggregateNode)]
    assert agg.retain_parent_total and [a.filter_expr for a in agg.accumulators] == [definition.operands["num"].where, None]
    plan = compile_physical_plan(definition, logical, dialect=dialect, actor_domain="u", source_pins={"sales": "v"})
    assert plan.decision.sql_three_valued_guard and plan.decision.row_limit_mode == "unbounded_pushdown"
    statement, = plan.statements
    parsed = sqlglot.parse_one(statement.sql, read=dialect)
    assert not list(parsed.find_all(exp.Literal))
    assert {p.name for p in parsed.find_all(exp.Placeholder)} == {p.name for p in statement.params}
    assert all(isinstance(p, TypedParam) for p in statement.params)
    assert {poison, "abc", "STORE", "PAID", FRIDAY, PERIOD["end"], "0.00"} <= {p.value for p in statement.params}
    assert not any(s in statement.sql for s in (poison, "abc", "STORE", "PAID", FRIDAY))
    assert all(parsed.find(cls) for cls in (exp.Group, exp.Count, exp.Sum, exp.Join, exp.Where, exp.Case))
    assert set(statement.node_ids) == set(plan.decision.pushed_node_ids)


@pytest.mark.parametrize("joins", [False, True])
async def test_real_ratio_full_partition_hidden_net_and_null_under_not(tmp_path, joins):
    ex = executor(source(tmp_path))
    assert isinstance(ex, PlanProtocol)
    definition, req = graph(joins=joins), request()
    result = await ex.run(definition, req)
    equal(result, await ex.run(definition, req, force_reference_engine=True))
    assert Fraction(result.parent_total) == Fraction(3, 5)
    assert result.parent_operands == {"num": "60", "den": "100"}
    assert [r["value"] for r in result.full_partitions] == ["2/3", "2/5"]
    assert [r["region"] for r in result.displayed_rows] == ["EAST"]
    assert result.hidden_net["masked_members"] == 1 and result.hidden_net["contribution_pp"] == "10"
    assert result.hidden_net["operands"] == result.full_partitions[1]["operands"] == {"num": "10", "den": "25"}
    assert sum(Fraction(r["contribution"]) for r in result.full_partitions) == Fraction(result.parent_total)
    assert result.assurance.achieved_level == "L2" and result.assurance.control_digest
    assert result.assurance.trust_label.startswith("L2") and result.assurance.claim_limits
    assert result.replay_material["aggregate_rows"] == 3


@pytest.mark.parametrize("force_reference", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
async def test_both_endpoints_seal_w2_coordinates_before_display(tmp_path, force_reference, scoped):
    sales = source(tmp_path, rows=[])
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN known TEXT DEFAULT '2026-01-03T20:30:00Z'")
        for day, online in [(FRIDAY, 15), ("2026-01-03", 25)]:
            for i, region in enumerate(("EAST", "WEST")):
                db.executemany("INSERT INTO orders(day,id,region,channel,status,amount,tenant) "
                               "VALUES (?,?,?,?,'PAID',?,1)",
                               [(day, 2*i, region, "ONLINE", online), (day, 2*i+1, region, "STORE", 50-online)])
            db.execute("UPDATE totals SET n=4 WHERE d=?", (day,))
    definition, ex = graph(), executor(sales)
    definition.binding.facts["orders"].known_at_column = "known"
    req = request(period=dict(start="2026-01-03", end="2026-01-04"), reference_period=PERIOD,
                  purpose="report" if scoped else "explore",
                  as_of="2026-01-04T06:00:00+08:00" if scoped else None,
                  scope_filters=leaf("tenant", "eq", 1) if scoped else None)
    wire = req.wire()
    endpoints = []
    for side, key, amount in [("reference", "reference_period", "30"), ("target", "period", "50")]:
        result = await ex.run(definition, req, side=side, force_reference_engine=force_reference)
        endpoints.append(result)
        assert result.parent_operands == {"num": amount, "den": "100"}
        expected = {k: wire[k] for k in ("release_id", "purpose", "scope_filters", "as_of", "groups")}
        expected.update(side=side, period=wire[key], graph_fingerprint=digest(definition.wire()))
        material = result.replay_material
        assert digest({k: material[k] for k in expected}) == digest(expected)
        assert material["release_fingerprint"] == expected["graph_fingerprint"]
        assert material["actor_domain"] == ex.actor_domain and material["source_pins"] == ex.source_pins
        assert material["parent_support"] == {"orders": 4}
        assert material["partition_digest"] == digest(result.full_partitions)
        assert [r["region"] for r in result.displayed_rows] == ["EAST"]
    base, target = endpoints
    assert 100 * (Fraction(target.parent_total) - Fraction(base.parent_total)) == 20
    assert {b["region"]: 100 * (Fraction(b["contribution"]) - Fraction(a["contribution"]))
            for a, b in zip(base.full_partitions, target.full_partitions, strict=True)} == {"EAST": 10, "WEST": 10}
    assert int(target.hidden_net["contribution_pp"]) - int(base.hidden_net["contribution_pp"]) == 10


@pytest.mark.parametrize("side", ["reference", "target", "trial"])
async def test_serialized_physical_plan_preserves_authorized_purpose_and_release(tmp_path, side):
    definition, ex = graph(), executor(source(tmp_path))
    req = request(reference_period=PERIOD, purpose="investigation")
    release = "f" * 64
    logical = ex.build_logical_plan(definition, req, side=side, release_fingerprint=release)
    plan = ex.compile_physical_plan(definition, logical, dialect="sqlite", source_pins=ex.source_pins,
                                    actor_domain=ex.actor_domain)
    restored = type(plan).model_validate(plan.wire())
    actual = await ex.execute(definition, restored)
    direct = await ex.run(definition, req, side=side, release_fingerprint=release)
    assert actual.replay_material == direct.replay_material
    assert actual.replay_material["release_fingerprint"] == release
    assert actual.replay_material["graph_fingerprint"] == digest(definition.wire())
    assert actual.replay_material["purpose"] == req.purpose
    assert actual.replay_material["scope_filters"] == req.wire()["scope_filters"]


async def test_500k_real_rows_are_aggregated_in_sql_and_match_exact_reference(tmp_path):
    sales = source(tmp_path, rows=[])
    with sqlite3.connect(sales.database) as db:
        db.executescript("""
            WITH RECURSIVE ids(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM ids WHERE i<500000)
            INSERT INTO orders SELECT '2026-01-02', i, CASE WHEN i%2=0 THEN 'EAST' ELSE 'WEST' END,
                CASE WHEN i%4=0 THEN 'ONLINE' ELSE 'STORE' END, 'PAID', 2, 1 FROM ids;
            UPDATE totals SET n=500000 WHERE d='2026-01-02';
        """)
    ex, definition, req = executor(sales), graph(), request()
    started = time.perf_counter()
    result = await ex.run(definition, req)
    elapsed = time.perf_counter() - started
    print(f"500k SQLite pushdown with daily controls and uniqueness: {elapsed:.3f}s")
    assert elapsed < 5
    assert result.replay_material["parent_support"] == {"orders": 500000}
    assert result.replay_material["aggregate_rows"] == 3
    assert result.replay_material["decision"]["row_limit_mode"] == "unbounded_pushdown"
    assert result.parent_operands == {"num": "250000", "den": "1000000"} and result.parent_total == "1/4"
    equal(result, await ex.run(definition, req, force_reference_engine=True))


@pytest.mark.parametrize("rounding,expected", [("HALF_EVEN", "0.1234"), ("HALF_UP", "0.1235")])
async def test_real_column_quantized_once_before_predicate(tmp_path, rounding, expected):
    sales = source(tmp_path, rows=[(1, "EAST", "ONLINE", "PAID", 0.12345, 1)], data_type="REAL")
    ex = executor(sales)
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(graph(), request(), force_reference_engine=ref)
        assert err.value.code == "binary_precision"  # live metadata, even if physical_types was omitted
    policy = NumericPolicy(mode="bounded_decimal", decimal_scale=4, rounding=rounding)
    definition = graph(numeric=policy)
    definition.operands["num"].where = PredicateExpr.model_validate(leaf("amount", "gt", "0.12344"))
    result = await ex.run(definition, request())
    equal(result, await ex.run(definition, request(), force_reference_engine=True))
    assert Fraction(result.parent_operands["den"]) == Decimal(expected)
    assert result.parent_total == ("1" if rounding == "HALF_UP" else "0")
    assert result.assurance.numeric_mode == "bounded_decimal"
    with pytest.raises(ValidationError):
        PredicateExpr.model_validate(leaf("amount", "gt", 0.12345))


@pytest.mark.parametrize("changed", [False, True])
async def test_sqlite_descriptor_is_released_after_success_or_in_place_change(tmp_path, changed):
    sales = source(tmp_path)
    with pytest.raises(engine.SnapshotTampered) if changed else nullcontext():
        async with tally_readonly.batch(sales, 5) as batch:
            descriptor = batch.conn.info["tally_file"].fd
            st = os.fstat(descriptor)
            assert batch.file_identity == (st.st_dev, st.st_ino)
            assert os.path.samestat(st, os.stat(sales.database))
            assert (await batch.conn.exec_driver_sql("SELECT count(*) FROM orders")).scalar_one() == len(FACTS)
            if changed:
                with closing(sqlite3.connect(sales.database, timeout=0)) as writer:
                    writer.execute("UPDATE totals SET n=99")
                    with pytest.raises(sqlite3.OperationalError) as locked:
                        writer.commit()
                    assert locked.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    writer.rollback()
                # A non-SQLite writer can still change the file in place.
                with open(sales.database, "ab") as raw:
                    raw.write(b"\x00")
                with pytest.raises(engine.SnapshotTampered):
                    batch.checked_connection(sales.id, "sqlite")
    with pytest.raises(OSError):
        os.fstat(descriptor)


@pytest.mark.parametrize("journal", ["DELETE", "MEMORY"])
@pytest.mark.parametrize("second_reader", ["live", "upload", "failed_hash"])
async def test_overlapping_readers_retain_the_first_sqlite_lock(tmp_path, journal, second_reader):
    sales = source(tmp_path, rows=[FACTS[0]])
    with closing(sqlite3.connect(sales.database)) as db:
        db.executescript("CREATE TABLE padding(data BLOB); UPDATE totals SET n=99 WHERE n=1;")
    other = sales
    if second_reader != "live":
        sha = hashlib.sha256((tmp_path / "sales.db").read_bytes()).hexdigest()
        other = table_versions.SourceView(id="upload", name="Upload", database=sales.database,
                                         snapshot_id="snap", expected_sha256=sha if second_reader == "upload" else "0"*64)

    async def read_again():
        with pytest.raises(engine.SnapshotTampered) if second_reader == "failed_hash" else nullcontext():
            async with tally_readonly.batch(other, 5) as second:
                assert first.file_identity == second.file_identity
                assert second.conn.info["tally_file"].fd == fd

    async with tally_readonly.batch(sales, 10) as first:
        fd = first.conn.info["tally_file"].fd
        await asyncio.to_thread(asyncio.run, read_again())
        # The first reader has touched only sqlite_master. The control page
        # is still uncached when another process tries to spill the update.
        with spilled_control(sales.database, journal, "UPDATE totals SET n=1 WHERE n=99"):
            count = await first.conn.exec_driver_sql("SELECT n FROM totals WHERE d=?", (FRIDAY,))
            assert count.scalar_one() == 99
        assert os.path.samestat(os.fstat(fd), os.stat(sales.database))
    with pytest.raises(OSError):
        os.fstat(fd)


async def test_raced_open_defers_duplicate_close_to_the_actual_inode(tmp_path, monkeypatch):
    sales = source(tmp_path, rows=[FACTS[0]])
    with closing(sqlite3.connect(sales.database)) as db:
        db.executescript("CREATE TABLE padding(data BLOB); UPDATE totals SET n=99 WHERE n=1;")
    other = tmp_path / "other.db"
    other.touch()
    extra = table_versions.SourceView(id="other", name="Other", database=str(other), origin="manual", immutable=False)
    original = os.open
    duplicates = []

    def raced_open(path, flags, *args, **kwargs):
        if path == str(other.resolve()):
            assert flags & os.O_NOFOLLOW
            fd = original(sales.database, flags, *args, **kwargs)
            duplicates.append(fd)
            return fd
        return original(path, flags, *args, **kwargs)

    async with tally_readonly.batch(sales, 10) as first:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", raced_open)
            with pytest.raises(engine.SnapshotTampered):
                async with tally_readonly.batch(extra, 5):
                    pytest.fail("raced descriptor admitted")
        duplicate, = duplicates
        assert os.path.samestat(os.fstat(duplicate), os.stat(sales.database))
        with spilled_control(sales.database, "MEMORY", "UPDATE totals SET n=1 WHERE n=99"):
            count = await first.conn.exec_driver_sql("SELECT n FROM totals WHERE d=?", (FRIDAY,))
            assert count.scalar_one() == 99
    with pytest.raises(OSError):
        os.fstat(duplicate)


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm", ".hardlink"])
@pytest.mark.parametrize("after_lock", [False, True])
async def test_canonical_sidecars_and_link_count_checked_on_both_sides_of_lock(
        tmp_path, monkeypatch, suffix, after_lock):
    sales = source(tmp_path)
    real = tmp_path / "sales.db"
    alias = tmp_path / "link.db"
    alias.symlink_to(real)
    sales.database = str(alias)
    extra = tmp_path / (real.name + suffix)
    setup = tally_readonly._setup
    acquired = []

    def introduce():
        if suffix == ".hardlink":
            extra.hardlink_to(real)
        else:
            extra.touch()

    async def observe_setup(*args):
        await setup(*args)
        acquired.append(True)
        if after_lock:
            introduce()

    monkeypatch.setattr(tally_readonly, "_setup", observe_setup)
    if not after_lock:
        introduce()
    with pytest.raises(engine.SnapshotTampered):
        async with tally_readonly.batch(sales, 5):
            pytest.fail("unsafe connection reached the reader")
    assert bool(acquired) == after_lock


async def test_crashed_writer_cannot_hide_a_hot_journal_at_a_hard_link(tmp_path):
    sales = source(tmp_path, rows=[FACTS[0]])
    writer = tmp_path / "sales.db"
    with closing(sqlite3.connect(writer)) as db:
        db.executescript("CREATE TABLE padding(data BLOB); UPDATE totals SET n=99 WHERE n=1;")
    crash_control(writer, "UPDATE totals SET n=1 WHERE n=99")
    with closing(sqlite3.connect(writer.as_uri() + "?mode=ro", uri=True)) as db:
        with pytest.raises(sqlite3.OperationalError) as hot:
            db.execute("SELECT n FROM totals")
        assert hot.value.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK
    with pytest.raises(Refusal) as direct:
        await executor(sales).run(graph(), request())
    assert direct.value.code == "snapshot_changed"
    alias = tmp_path / "reader.db"
    alias.hardlink_to(writer)
    sales.database = str(alias)
    assert not os.path.exists(str(alias) + "-journal")
    with pytest.raises(Refusal) as hidden:
        await executor(sales).run(graph(), request())
    assert hidden.value.code == "snapshot_changed"
    alias.unlink()
    with closing(sqlite3.connect(writer)) as db:
        assert db.execute("SELECT n FROM totals WHERE d=?", (FRIDAY,)).fetchone() == (99,)


@pytest.mark.parametrize("journal", ["DELETE", "MEMORY"])
async def test_live_descriptor_refuses_spilled_control_pages(tmp_path, journal):
    sales = source(tmp_path, rows=[FACTS[0]])
    writer = tmp_path / "sales.db"
    with closing(sqlite3.connect(writer)) as db:
        db.executescript("CREATE TABLE padding(data BLOB); UPDATE totals SET n=99 WHERE n=1;")
    if journal == "DELETE":
        # The writer's rollback journal is invisible at the read alias.
        alias = tmp_path / "reader.db"
        alias.hardlink_to(writer)
        sales.database = str(alias)
    ex = executor(sales)
    with spilled_control(writer, journal, "UPDATE totals SET n=1 WHERE n=99"):
        assert not os.path.exists(sales.database + "-journal")
        # Confirm that the dirty page actually reached disk before the read.
        with closing(sqlite3.connect(writer.as_uri() + "?mode=ro&immutable=1", uri=True)) as bypass:
            assert bypass.execute("SELECT n FROM totals WHERE d=?", (FRIDAY,)).fetchone() == (1,)
        with pytest.raises(Refusal) as locked:
            await ex.run(graph(), request(timeout_s=1))
        if journal == "DELETE":
            assert locked.value.code == "snapshot_changed"
        else:
            assert locked.value.code in {"read_timeout", "read_unavailable"}
    if journal == "DELETE":
        alias.unlink()
        sales.database = str(writer)
        ex = executor(sales)
    with closing(sqlite3.connect(writer)) as db:
        assert db.execute("SELECT n FROM totals WHERE d=?", (FRIDAY,)).fetchone() == (99,)
    with pytest.raises(Refusal) as mismatch:
        await ex.run(graph(), request())
    assert mismatch.value.code == "control_mismatch"


async def test_only_hash_verified_upload_uses_immutable_descriptor(tmp_path, monkeypatch):
    sales = source(tmp_path)
    sales.immutable = True  # A manual source flag alone must never disable locking.
    ref, roster = independent(tmp_path)
    opened = {}
    connect = tally_readonly._TallySQLiteConnection.__init__

    def observe(connection, database, *args, **kwargs):
        uri = urlsplit(database)
        assert kwargs["uri"] is True and uri.path.startswith("/dev/fd/")
        st = os.fstat(int(uri.path.split("/")[-1]))
        opened[st.st_dev, st.st_ino] = parse_qs(uri.query)
        connect(connection, database, *args, **kwargs)

    monkeypatch.setattr(tally_readonly._TallySQLiteConnection, "__init__", observe)
    result = await executor(sales, roster).run(graph(roster=ref), request(requested_assurance="L3"))
    assert result.assurance.achieved_level == "L3"
    assert opened == {
        engine._fingerprint(sales.database)[:2]: {"mode": ["ro"]},
        engine._fingerprint(roster.database)[:2]: {"mode": ["ro"], "immutable": ["1"]},
    }


async def test_descriptor_reads_refuse_wal_header_and_uncheckpointed_control_changes(tmp_path):
    sales = source(tmp_path)
    ex = executor(sales)
    path = tmp_path / "sales.db"
    wal = tmp_path / "sales.db-wal"

    async def refused():
        with pytest.raises(Refusal) as error:
            await ex.run(graph(), request())
        assert error.value.code == "snapshot_changed"

    wal.touch()
    assert path.read_bytes()[18:20] == b"\x01\x01"
    await refused()
    wal.unlink()
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("UPDATE totals SET n=99")
        writer.commit()
        assert wal.stat().st_size > 0
        await refused()
    assert not wal.exists() and path.read_bytes()[18:20] == b"\x02\x02"
    await refused()
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    with pytest.raises(Refusal) as mismatch:
        await ex.run(graph(), request())
    assert mismatch.value.code == "control_mismatch"


async def test_dated_control_must_be_a_distinct_physical_relation_across_source_ids(tmp_path):
    sales = source(tmp_path, rows=[FACTS[0]])
    alias = tmp_path / "alias.db"
    alias.symlink_to(sales.database)
    other = table_versions.SourceView(id="alias", name="Alias", origin="manual", database=str(alias),
                                      immutable=False)
    ex = executor(sales, other)
    for control in (CONTROL, WATERMARK):
        valid = await ex.run(graph(controls=[dict(control, source_id="alias")]), request())
        assert valid.assurance.achieved_level == "L2"
    # The sole row's tenant is 1, so even the fraudulent count would match exactly.
    invalid = dict(CONTROL, source_id="alias", control_table="orders", control_day_column="day",
                   control_count_column="tenant")
    with pytest.raises(Refusal) as err:
        await ex.run(graph(controls=[invalid]), request())
    assert err.value.code == "invalid_control"
    roster, _ = independent(tmp_path, [1])
    roster.update(table="orders", day_column="day", key_columns=["id"])
    pinned = table_versions.SourceView(id="expected", name="Roster", database=str(alias), snapshot_id="snap-01",
                                       expected_sha256=hashlib.sha256(alias.read_bytes()).hexdigest())
    with pytest.raises(Refusal) as err:
        await executor(sales, pinned).run(graph(controls=[], roster=roster), request(requested_assurance="L3"))
    assert err.value.code == "invalid_control"


@pytest.mark.parametrize("proof", ["daily", "nested", "watermark", "roster"])
async def test_controls_must_be_base_tables_on_the_checked_session(tmp_path, proof):
    sales = source(tmp_path, rows=[FACTS[0]])
    with sqlite3.connect(sales.database) as db:
        db.executescript("""
            CREATE VIEW daily AS SELECT day AS d, tenant AS n FROM orders;
            CREATE VIEW nested AS SELECT * FROM daily;
            CREATE VIEW marks AS SELECT '2026-01-03T00:00:00Z' AS watermark,
                '2026-01-03T01:00:00Z' AS closed_at FROM orders;
        """)
    roster, snapshot = independent(tmp_path, [1])
    if proof == "roster":
        with sqlite3.connect(snapshot.database) as db:
            db.execute("CREATE VIEW expected AS SELECT * FROM roster")
        snapshot.expected_sha256 = hashlib.sha256((tmp_path / "obligations.db").read_bytes()).hexdigest()
        roster["table"] = "expected"
        definition = graph(controls=[], roster=roster)
        ex = executor(sales, snapshot)
    else:
        control = dict(WATERMARK, table="marks") if proof == "watermark" else dict(CONTROL, control_table=proof)
        definition = graph(controls=[control])
        ex = executor(sales)
    with pytest.raises(Refusal) as denied:
        await ex.run(definition, request(requested_assurance="L3" if proof == "roster" else "L2"))
    assert denied.value.code == "invalid_control"


async def test_effective_fact_view_cannot_hide_its_control_dependency(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.executescript("""
            CREATE VIEW inner_orders AS SELECT o.* FROM orders o JOIN totals t ON t.d=o.day;
            CREATE VIEW effective_orders AS SELECT * FROM inner_orders;
        """)
    definition = graph()
    definition.binding.facts["orders"].table = "effective_orders"
    with pytest.raises(Refusal) as denied:
        await executor(sales).run(definition, request())
    assert denied.value.code == "invalid_control"


async def test_effective_fact_view_cannot_rename_the_day_to_certify_a_watermark(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("CREATE VIEW effective_orders AS SELECT day AS order_day, * FROM orders")
    definition = graph(controls=[dict(fact_id="orders", source_id="sales", table="orders", watermark_column="day")])
    binding = definition.binding.facts["orders"]
    binding.table = "effective_orders"
    binding.day_column = binding.term_columns["day"] = "order_day"
    with pytest.raises(Refusal) as denied:
        await executor(sales).run(definition, request())
    assert denied.value.code == "invalid_control"


async def test_l1_explore_only_and_l2_closed_watermark(tmp_path):
    sales = source(tmp_path)
    ex = executor(sales)
    draft = graph(controls=[], draft=True)
    one = await ex.run(draft, request(requested_assurance="L1"))
    assert one.assurance.achieved_level == "L1" and one.assurance.claim_limits
    with pytest.raises(Refusal, match="探索"):
        await ex.run(draft, request(purpose="report", requested_assurance="L1"))
    with pytest.raises(Refusal, match="完整度"):
        await ex.run(draft, request())
    two = await ex.run(graph(controls=[WATERMARK]), request())
    assert two.assurance.achieved_level == "L2" and two.assurance.control_digest
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE batches SET closed_at='2026-01-03T00:59:59.999999999Z'")
    with pytest.raises(Refusal, match="水位"):
        await ex.run(graph(controls=[WATERMARK]), request())
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE totals SET n=4 WHERE d=?", (FRIDAY,))
    with pytest.raises(Refusal, match="逐日"):
        await ex.run(graph(), request())  # compares six raw keys, not the four selected by P


async def test_independent_roster_weekend_requires_explicit_zero_obligations(tmp_path):
    sales = source(tmp_path)
    ref, snapshot = independent(tmp_path)
    ex = executor(sales, snapshot)
    definition = graph(roster=ref)
    req = request(period=dict(start=FRIDAY, end="2026-01-05"), requested_assurance="L3")
    result = await ex.run(definition, req)
    equal(result, await ex.run(definition, req, force_reference_engine=True))
    assert result.assurance.achieved_level == "L3" and result.assurance.claim_limits
    assert result.assurance.verified_empty_days == [date(2026, 1, 3), date(2026, 1, 4)]
    assert not result.assurance.missing_days
    assert table_versions.tally_v2_snapshots(definition.wire()) == {"snap-01"}
    for changed in (graph(roster=ref, controls=[]), graph(roster=ref)):
        if changed.assurance.batch_controls:
            changed.assurance.allow_empty_days = False
        with pytest.raises(Refusal) as error:
            await ex.run(changed, req)
        assert error.value.details["assurance"]["missing_days"] == ["2026-01-03", "2026-01-04"]
    with pytest.raises(Refusal, match="摘要"):
        await ex.run(graph(roster=dict(ref, content_digest="x" * 64)), req)


@pytest.mark.parametrize("ids,extra_rows,issue", [
    ([1, 2, 3, 4, 5, 6, 7], [], "missing_keys_count"),
    ([1, 2, 3, 4, 6], [], "extra_keys_count"),
    ([1, 2, 3, 4, 5, 6], [FACTS[4]], "duplicate_keys_count"),
    ([1, 2, 3, 4, 5, 5, 6], [], "duplicate_keys_count"),
])
async def test_l3_checks_both_directions_and_duplicates_before_filters(tmp_path, ids, extra_rows, issue):
    sales = source(tmp_path, rows=FACTS + extra_rows)
    ref, snapshot = independent(tmp_path, ids)
    with pytest.raises(Refusal) as err:
        await executor(sales, snapshot).run(graph(roster=ref, controls=[]), request(requested_assurance="L3"))
    assert err.value.code == "population_gap"
    assert err.value.details["assurance"][issue] == 1
    assert err.value.details["assurance"]["achieved_level"] != "L3"


async def test_two_facts_align_only_after_per_fact_aggregation(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.executescript("""
            CREATE TABLE costs(day DATE, id INTEGER, region TEXT, channel TEXT, status TEXT,
                               amount INTEGER, tenant INTEGER);
            INSERT INTO costs SELECT * FROM orders WHERE id IN (1, 2, 3);
            UPDATE costs SET amount=2;
        """)
    data = graph(controls=[], draft=True).wire()
    data["facts"]["costs"] = dict(data["facts"]["orders"], fact_id="costs")
    data["binding"]["facts"]["costs"] = dict(data["binding"]["facts"]["orders"], fact_id="costs", table="costs")
    data["operands"]["den"]["fact_id"] = "costs"
    definition, req = DefinitionGraph.model_validate(data), request(requested_assurance="L1")
    logical = build_logical_plan(definition, req)
    align, = [n for n in logical.nodes.values() if isinstance(n, AlignNode)]
    assert len(align.input_ids) == 2 and all(isinstance(logical.nodes[i], AggregateNode) for i in align.input_ids)
    ex = executor(sales)
    result = await ex.run(definition, req)
    equal(result, await ex.run(definition, req, force_reference_engine=True))
    assert result.parent_operands == {"num": "60", "den": "6"}
    assert [row["operands"]["den"] for row in result.full_partitions] == ["4", "2"]
    assert result.replay_material["parent_support"] == {"orders": 4, "costs": 3}


async def test_join_multiplicity_checked_before_population(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("INSERT INTO locations VALUES ('WEST','EAST')")
    with pytest.raises(Refusal) as err:
        await executor(sales).run(graph(joins=True), request())
    assert err.value.code == "join_fanout"


async def test_parameter_or_logical_tampering_cannot_reach_dispatch(tmp_path, monkeypatch):
    ex = executor(source(tmp_path))
    definition, req = graph(), request()
    logical = ex.build_logical_plan(definition, req, release_fingerprint="a" * 32)
    plan = ex.compile_physical_plan(definition, logical, actor_domain=ex.actor_domain,
                                    source_pins=ex.source_pins, dialect="sqlite")
    monkeypatch.setattr("app.data.tally_readonly.batch", lambda *_: pytest.fail("opened connection"))
    plan.statements[0].params[0].value = "2020-01-01"
    with pytest.raises(Refusal) as err:
        await ex.execute(definition, plan)
    assert err.value.code == "projection_changed"
    logical.nodes["aggregate_0"].accumulators[0].filter_expr = None
    with pytest.raises(Refusal) as err:
        ex.compile_physical_plan(definition, logical, actor_domain=ex.actor_domain,
                                 source_pins=ex.source_pins, dialect="sqlite")
    assert err.value.code == "invalid_plan"


async def test_sum_min_max_avg_distinct_conditional_counts_and_null_guard(tmp_path):
    sales = source(tmp_path)
    data = graph().wire()
    data["operands"] = {
        name: dict(operand_id=name, label=name, op=name, fact_id="orders",
                   measure_term="channel" if name == "distinct" else None if name == "count" else "amount",
                   missing="skip" if name == "distinct" else "reject",
                   where=dict(op="not", children=[leaf("channel", "eq", "STORE")]) if name == "count" else None)
        for name in ("count", "distinct", "sum", "min", "max", "avg")}
    data.update(formulas=dict(all_ops=dict(node_id="all_ops", label="All", op="add", inputs=list(data["operands"]))),
                policy={}, output="all_ops")
    definition = DefinitionGraph.model_validate(data)
    ex, req = executor(sales), request(display=None)
    result = await ex.run(definition, req)
    equal(result, await ex.run(definition, req, force_reference_engine=True))
    assert result.parent_operands == dict(sum="100", min="10", max="50", avg="25", count="2", distinct="2")
    assert result.full_partitions[0]["avg"] == "75/2"
    assert [r["count"] for r in result.full_partitions] == ["1", "1"]


async def test_managed_entrypoint_pins_scope_query_budget_and_reference_side(tmp_path):
    sales = source(tmp_path)

    class Session:
        async def get(self, model, sid, **kw):
            assert sid == sales.id
            return sales

    req = request(period=dict(start="2026-01-04", end="2026-01-05"), reference_period=PERIOD)
    result = await execute_request(Session(), ACTOR, graph(), req, side="reference")
    assert result.parent_total == "3/5" and result.replay_material["period"] == PERIOD
    with pytest.raises(Refusal) as error:
        await execute_request(Session(), ACTOR, graph(), request(query_budget=1))
    assert error.value.code == "query_budget"
    with pytest.raises(Refusal) as error:
        await execute_request(Session(), ACTOR, graph(), req, source_pins={"sales": "changed"})
    assert error.value.code == "source_changed"


def test_native_wire_types():
    from datetime import time as clock

    guid = uuid4()
    assert database._wire(guid, "UUID", "postgres") == str(guid)
    assert database._wire(123, "INT4", "postgres") == 123
    assert database._wire(123, "INT8", "postgres") == 123
    assert database._wire("X ", "BPCHAR", "postgres") == "X "
    assert database._wire(clock(1, 2, 3), "TIME", "postgres") == "01:02:03"


async def test_mysql_view_privileges_checked_as_views_and_sqlite_views_are_opt_in(tmp_path):
    from app.tally.tse.projection import Relation

    async def reflect(*args):
        return {"amount": {"type": "INT8"}}

    async def permissions(*args):
        return [("amount", "select,update", None, "VIEW")]

    conn, mysql = SimpleNamespace(execute=permissions, run_sync=reflect), SimpleNamespace(kind="mysql")
    await database._metadata(conn, mysql, Relation(None, "orders", {"amount": "INT8"}, True, False, frozenset()),
                             {"amount"})
    with pytest.raises(Refusal, match="权限"):
        await database._metadata(conn, mysql, Relation(None, "orders", {"amount": "INT8"}, False, False, frozenset()),
                                 {"amount"})
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("CREATE VIEW effective_orders AS SELECT * FROM orders")
    ex, definition = executor(sales), graph()
    binding = definition.binding.facts["orders"]
    binding.table = "effective_orders"
    assert (await ex.run(definition, request())).parent_total == "3/5"
    binding.allow_views = False
    with pytest.raises(Refusal) as denied:
        await ex.run(definition, request())
    assert denied.value.code == "view_policy"
    definition.facts["orders"].revision_mode = "effective_view"
    binding.effective_view_proof = "upstream reconciled"
    assert (await ex.run(definition, request())).parent_total == "3/5"


async def test_malformed_day_cannot_disappear_outside_p(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("INSERT INTO orders VALUES ('not-a-day', 7, 'WEST', 'ONLINE', 'VOID', 10, 1)")
    with pytest.raises(Refusal) as err:
        await executor(sales).run(graph(), request())
    assert err.value.code == "bad_business_date"


async def test_immutable_roster_pin_digest_rechecked_at_dispatch(tmp_path):
    sales = source(tmp_path)
    ref, snapshot = independent(tmp_path)
    ex = executor(sales, snapshot)
    with sqlite3.connect(snapshot.database) as db:
        db.execute("DELETE FROM roster WHERE k='5'")
    with pytest.raises(Refusal) as failed:
        await ex.run(graph(roster=ref), request())
    assert failed.value.code == "snapshot_changed"


async def test_empty_day_is_not_a_missing_sum_or_an_implicit_zero(tmp_path):
    sales = source(tmp_path, rows=[])
    ref, snapshot = independent(tmp_path, ids=[])
    definition = graph(roster=ref).wire()
    definition.update(operands={"den": definition["operands"]["den"]}, policy={}, formulas={}, output="den")
    definition = DefinitionGraph.model_validate(definition)
    ex = executor(sales, snapshot)
    for ref_engine in (True, False):
        result = await ex.run(definition, request(), force_reference_engine=ref_engine)
        assert result.parent_total == "0" and not result.full_partitions
        assert result.assurance.verified_empty_days == [date.fromisoformat(FRIDAY)]
        assert result.assurance.achieved_level == "L3"


async def test_simple_watermark_and_unrelated_batch_cannot_certify_later_mark(tmp_path):
    sales = source(tmp_path)
    control = dict(WATERMARK)
    del control["watermark_closed_at_col"]
    control["max_lateness_minutes"] = 0
    ex = executor(sales)
    assert (await ex.run(graph(controls=[control]), request())).assurance.achieved_level == "L2"
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE batches SET closed_at=NULL")
        db.execute("INSERT INTO batches VALUES ('2026-01-02T09:00:00Z','2026-01-03T06:00:00Z')")
    with pytest.raises(Refusal) as error:
        await ex.run(graph(controls=[WATERMARK]), request())
    assert error.value.code == "open_watermark"


async def test_latest_rev_and_nanosecond_as_of_before_qualification(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.executescript("""
            ALTER TABLE orders ADD COLUMN revision INTEGER DEFAULT 1;
            ALTER TABLE orders ADD COLUMN known TEXT DEFAULT '2026-01-02T12:00:00Z';
            INSERT INTO orders VALUES ('2026-01-02', 1,'EAST','STORE','PAID',30,1,2,'2026-01-02T12:00:00.000000001Z');
        """)
    data = graph().wire()
    data["facts"]["orders"]["revision_mode"] = "latest"
    data["binding"]["facts"]["orders"].update(known_at_column="known", revision_column="revision")
    definition, ex = DefinitionGraph.model_validate(data), executor(sales)
    at_cut = request(as_of="2026-01-02T12:00:00Z")
    before = await ex.run(definition, at_cut)
    equal(before, await ex.run(definition, at_cut, force_reference_engine=True))
    assert before.parent_total == "3/5"
    after = await ex.run(definition, request())
    assert after.parent_operands == {"num": "10", "den": "80"}


async def test_prompt_and_pins_cannot_bypass_masks_or_scope(tmp_path):
    sales = source(tmp_path)
    sales.options["mask_columns"] = ["amount"]
    with pytest.raises(Refusal) as masked:
        await executor(sales).run(graph(), request())
    assert masked.value.code == "masked_input"
    sales.options.clear()
    ex = executor(sales)
    sales.enabled = False
    with pytest.raises(Refusal) as disabled:
        await ex.run(graph(), request())
    assert disabled.value.code == "readonly_unavailable"


# Adversarial regression cases. Positive paths and single mutations use the same
# graph, read transaction and controls as the flagship above.
@pytest.mark.parametrize("bad,policy,code", [
    (0.25, None, "binary_precision"),
    (float("inf"), dict(mode="bounded_decimal", decimal_scale=4), "not_numeric"),
    (float("-inf"), dict(mode="bounded_decimal", decimal_scale=4), "not_numeric"),
    ("NaN", None, "not_numeric"),
])
@pytest.mark.parametrize("excluded", ["population", "operand"])
async def test_pre_population_numeric_validation(tmp_path, bad, policy, code, excluded):
    sales = source(tmp_path)
    definition = graph(numeric=policy)
    if excluded == "operand":
        definition.operands["den"].where = PredicateExpr.model_validate(leaf("channel", "eq", "ONLINE"))
    ex = executor(sales)
    await ex.run(definition, request())
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET amount=? WHERE id=?", (bad, 5 if excluded == "population" else 2))
    for ref in (True, False):
        with pytest.raises(Refusal) as rejected:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert rejected.value.code == code
        assert rejected.value.details["assurance"]["achieved_level"] == "L1"


@pytest.mark.parametrize("value,violations", [
    ("NaN", 1), ("Infinity", 1), ("-Infinity", 1), ("1e-120", 0), ("1e-121", 1), ("9" * 129, 1),
])
def test_postgres_numeric_proof_checks_ingest_bounds_before_population(tmp_path, value, violations):
    definition = graph()
    definition.binding.facts["orders"].physical_types["amount"] = "NUMERIC"
    branch, = branches(build_logical_plan(definition, request()))
    builder = FactSQL(definition, branch, "postgres")
    proof = builder.source(proof=True).select(*builder.validation_counts())
    stmt = builder.statement(proof, "sales", ["assurance"])
    parsed = sqlglot.parse_one(stmt.sql, read="postgres")
    params = {p.name: p.value for p in stmt.params}
    assert not parsed.find(exp.Literal)
    assert {"NaN", "Infinity", "-Infinity"} <= set(params.values())
    assert {"PAID", "STORE"}.isdisjoint(params.values())
    # Exercise the generated proof on a portable test table. SCALE is the
    # PostgreSQL NUMERIC operation missing from SQLite.
    with sqlite3.connect(source(tmp_path, data_type="TEXT").database) as db:
        db.create_function("scale", 1, lambda x: max(0, -Decimal(str(x)).as_tuple().exponent))
        assert db.execute(stmt.sql, params).fetchone() == (0, 0)
        db.execute("UPDATE orders SET amount=? WHERE status='VOID'", (value,))
        assert db.execute(stmt.sql, params).fetchone() == (violations, 0)


def _joined_numeric_graph(op):
    data = graph(joins=True).wire()
    data["glossary"]["terms"]["threshold"] = dict(
        term_id="threshold", display_name="Threshold", kind="attribute", value_kind="number")
    data["binding"]["relations"]["location"]["exposed_terms"]["threshold"] = "threshold"
    data["operands"]["num"]["where"] = leaf("threshold", op, *([9007199254740992] if op == "eq" else []))
    return DefinitionGraph.model_validate(data)


@pytest.mark.parametrize("dialect", ["mysql", "postgres", "oracle", "sqlite"])
@pytest.mark.parametrize("op", ["eq", "present"])
def test_untyped_joined_numbers_stream_before_predicates(dialect, op):
    plan = _compile(_joined_numeric_graph(op), dialect)
    assert plan.decision.engine == "hybrid_streaming"
    assert "joined" in plan.decision.fallback_reason
    statement, = plan.statements
    parsed = sqlglot.parse_one(statement.sql, read=dialect)
    assert parsed.find(exp.Join) and not parsed.find(exp.Sum)
    assert not any(c.name == "threshold" for c in parsed.args["where"].find_all(exp.Column))
    assert 9007199254740992 not in {p.value for p in statement.params}


async def test_joined_numeric_text_never_uses_double_comparison_or_bypasses_present(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE locations ADD COLUMN threshold TEXT DEFAULT '7'")
        db.execute("UPDATE locations SET threshold='9007199254740993' WHERE code='EAST'")
        db.execute("INSERT INTO locations VALUES ('VOID','WEST','1')")
        db.execute("UPDATE orders SET region='VOID' WHERE status='VOID'")
    ex = executor(sales)
    for ref in (False, True):
        result = await ex.run(_joined_numeric_graph("eq"), request(), force_reference_engine=ref)
        assert result.parent_operands == {"num": "0", "den": "100"}
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE locations SET threshold='bad-data' WHERE code='VOID'")
    for ref in (False, True):
        with pytest.raises(Refusal) as rejected:
            await ex.run(_joined_numeric_graph("present"), request(), force_reference_engine=ref)
        assert rejected.value.code == "not_numeric"


@pytest.mark.parametrize("declared", [False, True])
async def test_numeric_text_discovered_at_dispatch_uses_exact_pre_filter_ingest(tmp_path, declared):
    sales = source(tmp_path, data_type="TEXT")
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET amount='1/3' WHERE id=1")
    definition = graph()
    if declared:
        definition.binding.facts["orders"].physical_types["amount"] = "TEXT"
    ex = executor(sales)
    result = await ex.run(definition, request())
    decision = result.replay_material["decision"]
    assert decision["engine"] == "hybrid_streaming" and "text" in decision["fallback_reason"]
    ref = await ex.run(definition, request(), force_reference_engine=True)
    assert result.parent_operands == ref.parent_operands == {"num": "31/3", "den": "151/3"}
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET amount='1e-121' WHERE status='VOID'")
    with pytest.raises(Refusal) as rejected:
        await ex.run(definition, request())
    assert rejected.value.code == "not_numeric"


@pytest.mark.parametrize("path", ["join", "roster"])
async def test_pre_filter_validation_also_covers_joined_and_roster_stages(tmp_path, path):
    sales = source(tmp_path)
    roster, snapshot = independent(tmp_path)
    if path == "join":
        data = graph(joins=True).wire()
        data["binding"]["relations"]["location"]["exposed_terms"]["amount"] = "price"
        del data["binding"]["facts"]["orders"]["term_columns"]["amount"]
        definition = DefinitionGraph.model_validate(data)
        ex = executor(sales)
        with sqlite3.connect(sales.database) as db:
            db.execute("ALTER TABLE locations ADD COLUMN price INTEGER DEFAULT 1")
            db.execute("INSERT INTO locations VALUES ('VOID_LOCATION','WEST',0.25)")
            db.execute("UPDATE orders SET region='VOID_LOCATION' WHERE status='VOID'")
    else:
        definition = graph(roster=roster)
        ex = executor(sales, snapshot)
        with sqlite3.connect(sales.database) as db:
            db.execute("UPDATE orders SET amount=0.25 WHERE status='VOID'")
    for ref in (False, True):
        with pytest.raises(Refusal) as rejected:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert rejected.value.code == "binary_precision"


def _boolean_graph(physical=None):
    data = graph().wire()
    data["glossary"]["terms"]["flag"] = dict(term_id="flag", kind="attribute", value_kind="boolean", display_name="Flag")
    binding = data["binding"]["facts"]["orders"]
    binding["term_columns"]["flag"] = "active"
    if physical:
        binding["physical_types"] = {"active": physical}
    data["operands"]["num"]["where"] = leaf("flag", "eq", False)
    return DefinitionGraph.model_validate(data)


def _compile(definition, dialect):
    return compile_physical_plan(definition, build_logical_plan(definition, request()), dialect=dialect,
                                 actor_domain="finance", source_pins={"sales": "sales-pin"})


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
@pytest.mark.parametrize("physical,kind,value", [
    ("TEXT", "text", "false"), ("VARCHAR(20)", "text", "false"),
    ("INT4", "int", 0), ("TINYINT(1)", "int", 0), ("BOOLEAN", "boolean", False),
])
def test_native_boolean_type_safety(dialect, physical, kind, value):
    plan = _compile(_boolean_graph(physical), dialect)
    assert plan.decision.engine == "sql_pushdown"
    stmt, = plan.statements
    parsed = sqlglot.parse_one(stmt.sql, read=dialect)
    parameters = {p.name: p for p in stmt.params}
    if dialect == "mysql":
        # A native prepared statement assigns each occurrence a distinct slot.
        # ONLY_FULL_GROUP_BY must see identical SELECT/GROUP BY expressions.
        assert not parsed.args["group"].find(exp.Placeholder)
    tests = [eq for eq in parsed.find_all(exp.EQ)
             if any(c.name == "active" for c in eq.this.find_all(exp.Column))]
    assert tests
    for test in tests:
        param = parameters[test.expression.name]
        assert param.kind == kind and type(param.value) is type(value) and param.value == value
        if kind == "text":
            assert test.this.find(exp.Lower)


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
@pytest.mark.parametrize("physical", [None, "BIT", "UUID"])
def test_unknown_boolean_binding_requires_explicit_reference(dialect, physical):
    plan = _compile(_boolean_graph(physical), dialect)
    assert plan.decision.engine == "hybrid_streaming" and "boolean" in plan.decision.fallback_reason
    assert "SUM(" not in plan.statements[0].sql


async def test_boolean_text_flags_case_insensitive_without_implicit_numeric_coercion(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN active TEXT")
        db.execute("UPDATE orders SET active=CASE WHEN id=1 THEN 'FaLSe' WHEN id=3 THEN NULL ELSE 'TRUE' END")
    ex, definition = executor(sales), _boolean_graph("TEXT")
    result = await ex.run(definition, request())
    equal(result, await ex.run(definition, request(), force_reference_engine=True))
    assert result.parent_operands["num"] == "50"
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET active='0' WHERE id=5")
    for ref in (False, True):
        with pytest.raises(Refusal) as invalid:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert invalid.value.code == "boolean_type"


def _revised(mode, *, roster=None):
    data = graph(roster=roster, controls=[] if roster else [CONTROL]).wire()
    data["facts"]["orders"]["revision_mode"] = mode
    data["binding"]["facts"]["orders"].update(revision_column="revision")
    if mode == "latest":
        data["binding"]["facts"]["orders"].update(cancelled_column="cancelled")
    return DefinitionGraph.model_validate(data)


@pytest.mark.parametrize("level", ["L2", "L3"])
async def test_latest_tie_survives_cancellation_only_to_refuse_it(tmp_path, level):
    sales = source(tmp_path)
    roster, snapshot = independent(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN revision INTEGER DEFAULT 1")
        db.execute("ALTER TABLE orders ADD COLUMN cancelled INTEGER DEFAULT 0")
        db.execute("UPDATE orders SET revision=2 WHERE id=5")
        db.execute("INSERT INTO orders VALUES (?,5,'WEST','ONLINE','VOID',999,1,1,1)", (FRIDAY,))
    ex = executor(sales, snapshot) if level == "L3" else executor(sales)
    definition = _revised("latest", roster=roster if level == "L3" else None)
    assert (await ex.run(definition, request())).assurance.achieved_level == level
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET revision=2 WHERE cancelled=1")
    for ref in (False, True):
        with pytest.raises(Refusal) as rejected:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert rejected.value.code == "revision_conflict"
        receipt = rejected.value.details["assurance"]
        assert receipt["achieved_level"] == "L1" and receipt["duplicate_keys_count"] == 1


def _text_key_graph(sales, kind, ids, *, roster=None, numeric=None):
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN business_key TEXT")
        db.executemany("UPDATE orders SET business_key=? WHERE id=?", [(v, i+1) for i, v in enumerate(ids)])
    data = graph(roster=roster, controls=[] if roster else [CONTROL], numeric=numeric).wire()
    data["glossary"]["terms"]["id"]["value_kind"] = kind
    data["binding"]["facts"]["orders"]["term_columns"]["id"] = "business_key"
    return DefinitionGraph.model_validate(data)


@pytest.mark.parametrize("kind", ["identity", "code", "text", "number"])
@pytest.mark.parametrize("level", ["L2", "L3"])
async def test_grain_and_roster_obey_the_group_key_domain(tmp_path, kind, level):
    sales = source(tmp_path, rows=FACTS[:2])
    roster, snapshot = independent(tmp_path, ["01", "1"])
    definition = _text_key_graph(sales, kind, ["01", "1"], roster=roster if level == "L3" else None)
    ex = executor(sales, snapshot) if level == "L3" else executor(sales)
    req = request(groups=["id"], display=None)
    if kind == "number":
        for ref in (False, True):
            with pytest.raises(Refusal) as duplicate:
                await ex.run(definition, req, force_reference_engine=ref)
            assert duplicate.value.details["assurance"]["duplicate_keys_count"] == (2 if level == "L3" else 1)
    else:
        result = await ex.run(definition, req)
        equal(result, await ex.run(definition, req, force_reference_engine=True))
        assert [row["id"] for row in result.full_partitions] == ["01", "1"]


@pytest.mark.parametrize("kind", ["number", "identity"])
async def test_l3_anti_join_canonicalizes_but_seals_original_roster(tmp_path, kind):
    sales = source(tmp_path, rows=FACTS[:2])
    roster, snapshot = independent(tmp_path, ["02", "10"])
    definition = _text_key_graph(sales, kind, ["2", "10"], roster=roster)
    ex, req = executor(sales, snapshot), request(groups=["id"], display=None)
    if kind == "number":
        result = await ex.run(definition, req)
        equal(result, await ex.run(definition, req, force_reference_engine=True))
        assert result.assurance.achieved_level == "L3"
        assert [row["id"] for row in result.full_partitions] == ["10", "2"]
    else:
        with pytest.raises(Refusal) as err:
            await ex.run(definition, req)
        receipt = err.value.details["assurance"]
        assert receipt["missing_keys_count"] == receipt["extra_keys_count"] == 1


@pytest.mark.parametrize("kind,expected", [("number", ["1"]), ("code", ["01", "1"])])
async def test_physical_grouping_uses_logical_key_equivalence(tmp_path, kind, expected):
    sales = source(tmp_path, rows=FACTS[:2])
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET region=CASE WHEN id=1 THEN '01' ELSE '1' END")
    data = graph().wire()
    data["glossary"]["terms"]["region"]["value_kind"] = kind
    ex, definition, req = executor(sales), DefinitionGraph.model_validate(data), request(display=None)
    result = await ex.run(definition, req)
    equal(result, await ex.run(definition, req, force_reference_engine=True))
    assert [row["region"] for row in result.full_partitions] == expected


async def test_l3_numeric_keys_share_ingest_rounding_with_grouping(tmp_path):
    sales = source(tmp_path, rows=FACTS[:2])
    roster, snapshot = independent(tmp_path, ["01.23440", "10.0000"])
    definition = _text_key_graph(sales, "number", ["1.23444", "10"], roster=roster,
                                 numeric=dict(mode="bounded_decimal", decimal_scale=4))
    ex, req = executor(sales, snapshot), request(groups=["id"], display=None)
    result = await ex.run(definition, req)
    equal(result, await ex.run(definition, req, force_reference_engine=True))
    assert {row["id"] for row in result.full_partitions} == {"1543/1250", "10"}
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET business_key='1.23443' WHERE id=2")
    with pytest.raises(Refusal) as rejected:
        await ex.run(definition, req)
    assert rejected.value.details["assurance"]["duplicate_keys_count"] == 1


async def test_roster_obligation_overrules_a_zero_control_on_a_missing_day(tmp_path):
    sales = source(tmp_path)
    roster, snapshot = independent(tmp_path)
    with sqlite3.connect(snapshot.database) as db:
        db.execute("INSERT INTO roster VALUES ('2026-01-03', '7')")
    with open(snapshot.database, "rb") as handle:
        snapshot.expected_sha256 = roster["content_digest"] = hashlib.file_digest(handle, "sha256").hexdigest()
    weekend = request(period=dict(start=FRIDAY, end="2026-01-05"))
    with pytest.raises(Refusal) as error:
        await executor(sales, snapshot).run(graph(roster=roster), weekend)
    receipt = error.value.details["assurance"]
    assert receipt["verified_empty_days"] == ["2026-01-04"]
    assert receipt["missing_days"] == ["2026-01-03"]
    assert receipt["missing_keys_count"] == 1


@pytest.mark.parametrize("table", [None, "orders", "main.orders"])
async def test_fact_day_cannot_certify_its_own_closure(tmp_path, table):
    ex = executor(source(tmp_path))
    self_control = dict(fact_id="orders", source_id="sales", table=table, watermark_column="day")
    with pytest.raises(Refusal) as err:
        await ex.run(graph(controls=[self_control]), request())
    assert err.value.code == "invalid_control"


@pytest.mark.parametrize("table", [None, "orders", "public.orders"])
@pytest.mark.parametrize("address", ["::1", "127.0.0.2", None, "10.0.0.7"])
async def test_postgres_source_alias_cannot_certify_the_same_physical_day(table, address, monkeypatch):
    control = dict(fact_id="orders", source_id="alias", table=table, watermark_column="day")
    definition = graph(controls=[control])
    branch, = branches(build_logical_plan(definition, request()))
    builder = FactSQL(definition, branch, "postgres")

    def batch(source_id, driver, host):
        async def execute(query, params):
            sql = str(query)
            assert "host(inet_server_addr())" in sql and "pg_postmaster_start_time()" in sql
            assert "current_database()" in sql and "current_schema()" in sql
            assert "pg_catalog.pg_class" in sql and "pg_catalog.pg_database" in sql
            assert params["name"] == "orders"
            oid = 202 if params["schema"] == "audit" else 101
            assert "c.relkind" in sql
            return SimpleNamespace(one=lambda: (datetime(2026, 1, 1, tzinfo=UTC), 5432, 42, oid, host, "r"))

        source = table_versions.SourceView(id=source_id, name=source_id, kind=driver, host=host, origin="manual",
                                          database="sales", username=source_id)
        return SimpleNamespace(source=source, checked_connection=lambda *_: SimpleNamespace(execute=execute))

    batches = {"sales": batch("sales", "postgres", "127.0.0.1"),
               "alias": batch("alias", "postgresql", address)}
    dispatch = SimpleNamespace(batches=batches)
    resolved = await database._relation_identity(batches["alias"], "postgres", None, "orders")
    assert resolved.host == ("10.0.0.7" if address == "10.0.0.7" else "localhost")

    async def should_not_read(*args, **kwargs):
        pytest.fail("a second data source ID cannot establish independence")

    monkeypatch.setattr(database, "verify_table", should_not_read)
    with pytest.raises(Refusal) as error:
        await assurance._watermark(dispatch, builder, definition.assurance.batch_controls[0], assurance.Evidence())
    assert error.value.code == "invalid_control"
    assert not await database.same_relation(batches["sales"], "orders", batches["alias"], "audit.orders")


async def test_mysql_watermark_identity_uses_server_uuid_and_resolved_database():
    def batch(server):
        async def execute(query, params):
            sql = str(query)
            assert "@@server_uuid" in sql and "@@hostname" not in sql
            assert "information_schema.TABLES" in sql and "TABLE_TYPE" in sql
            return SimpleNamespace(one=lambda: (server, 3306, params["schema"] or "sales", "BASE TABLE"))

        return SimpleNamespace(source=SimpleNamespace(id=server, kind="mysql"),
                               checked_connection=lambda *_: SimpleNamespace(execute=execute))

    server, other = str(uuid4()), str(uuid4())
    assert await database.same_relation(batch(server), "orders", batch(server), "sales.orders")
    assert not await database.same_relation(batch(server), "orders", batch(other), "orders")
    assert not await database.same_relation(batch(server), "orders", batch(server), "batches")


@pytest.mark.parametrize(("dialect", "kind"), [
    ("postgres", "v"), ("postgres", "m"), ("postgres", "f"), ("mysql", "VIEW"),
    ("oracle", "VIEW"), ("oracle", "MATERIALIZED VIEW"), ("oracle", "SYNONYM"),
])
async def test_catalog_non_base_controls_fail_closed(dialect, kind):
    looked_up = []

    async def execute(query, params):
        sql = str(query)
        name = params["name"].lower()
        looked_up.append(name)
        if dialect == "postgres":
            assert "pg_catalog.pg_class" in sql and "c.relkind" in sql
            row = (datetime.now(UTC), 5432, 42, 100, "::1", "r" if name == "orders" else kind)
        elif dialect == "mysql":
            assert "information_schema.TABLES" in sql and "TABLE_TYPE" in sql
            row = ("server", 3306, "sales", "BASE TABLE" if name == "orders" else kind)
        else:
            assert "ALL_OBJECTS" in sql and "OBJECT_TYPE" in sql
            row = ("server", "SALES", "TABLE" if name == "orders" else kind)
        return SimpleNamespace(one=lambda: row)

    batch = SimpleNamespace(source=SimpleNamespace(id="sales", kind=dialect),
                            checked_connection=lambda *_: SimpleNamespace(execute=execute))
    with pytest.raises(Refusal) as error:
        await database.same_relation(batch, "orders", batch, "daily")
    assert looked_up == ["orders", "daily"] and error.value.code == "invalid_control"


@pytest.mark.parametrize("failure", ["unavailable", "missing_oid"])
async def test_unresolved_watermark_identity_fails_closed(failure):
    async def execute(query, params):
        if failure == "unavailable":
            raise RuntimeError("catalog unavailable")
        return SimpleNamespace(one=lambda: (datetime.now(UTC), 5432, 42, None, "::1", "r"))

    batch = SimpleNamespace(source=SimpleNamespace(id="sales", kind="postgres"),
                            checked_connection=lambda *_: SimpleNamespace(execute=execute))
    with pytest.raises(Refusal) as error:
        await database.same_relation(batch, "orders", batch, "orders")
    assert error.value.code == "invalid_control"


async def test_fractional_postgres_grain_and_sqlite_roster_share_numeric_order(tmp_path):
    # In canonical text order 1/2 precedes 1/4. Native NUMERIC reverses this.
    values = [Decimal("-1.5"), Decimal("0.25"), Decimal("0.5"), Decimal("1"), Decimal("1.25"), Decimal("10")]
    sales = source(tmp_path)
    roster, snapshot = independent(tmp_path, ["-3/2", "1/4", "1/2", "1", "5/4", "10"])
    definition = _text_key_graph(sales, "number", list(map(str, values)), roster=roster)
    definition.binding.facts["orders"].physical_types["business_key"] = "NUMERIC(20,4)"
    branch, = branches(build_logical_plan(definition, request()))
    builder = FactSQL(definition, branch, "postgres")
    statement = assurance._fact_key_statement(builder)
    order = sqlglot.parse_one(statement.sql, read="postgres").args["order"]
    assert not order.find(exp.Cast)

    async def rows():
        for value in values:
            yield (date.fromisoformat(FRIDAY), value)

    observed = assurance._ordered(rows(), period=branch.scan.period, evidence=assurance.Evidence(), builder=builder)
    assert [key[1] async for key in observed] == list(map(Fraction, values))
    definition.binding.facts["orders"].physical_types.clear()
    result = await executor(sales, snapshot).run(definition, request())
    assert result.assurance.achieved_level == "L3"


async def test_dedicated_closure_on_fact_must_cover_the_exclusive_end(tmp_path):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN closed TEXT DEFAULT '2026-01-03T00:00:00Z'")
    control = dict(fact_id="orders", source_id="sales", watermark_column="closed")
    ex, definition = executor(sales), graph(controls=[control])
    assert (await ex.run(definition, request())).assurance.achieved_level == "L2"
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET closed='2026-01-02T23:59:59.999999999Z'")
    with pytest.raises(Refusal) as err:
        await ex.run(definition, request())
    assert err.value.code == "open_watermark"


@pytest.mark.parametrize("as_of,closure", [
    (None, "2999-01-01T00:00:00Z"),
    ("2026-01-03T01:00:00Z", "2026-01-03T01:00:00.000000001Z"),
])
async def test_watermark_must_be_known_at_dispatch_or_explicit_as_of(tmp_path, as_of, closure):
    sales = source(tmp_path)
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN knowledge TEXT DEFAULT '2026-01-02T12:00:00Z'")
    definition = graph(controls=[WATERMARK])
    definition.binding.facts["orders"].known_at_column = "knowledge"
    ex = executor(sales)
    assert (await ex.run(definition, request(as_of=as_of))).assurance.achieved_level == "L2"
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE batches SET closed_at=?", (closure,))
    with pytest.raises(Refusal) as err:
        await ex.run(definition, request(as_of=as_of))
    assert err.value.code == "open_watermark"


@pytest.mark.parametrize("scale", [14, 15, 17, 18])
async def test_high_decimal_scale_falls_back_before_sqlite_integer_overflow(tmp_path, scale):
    sales = source(tmp_path, rows=[(1, "EAST", "ONLINE", "PAID", 98765.125, 1)], data_type="REAL")
    definition = graph(numeric=dict(mode="bounded_decimal", decimal_scale=scale))
    ex = executor(sales)
    result = await ex.run(definition, request())
    decision = result.replay_material["decision"]
    assert decision["engine"] == "hybrid_streaming" and "scale" in decision["fallback_reason"]
    reference = await ex.run(definition, request(), force_reference_engine=True)
    assert result.parent_operands == reference.parent_operands == dict(num="790121/8", den="790121/8")


@pytest.mark.parametrize("broken", [0, 1, 3, 2.5, None])
async def test_increments_require_gap_free_positive_sequence_before_p(tmp_path, broken):
    sales = source(tmp_path)
    definition = _revised("increments")
    with sqlite3.connect(sales.database) as db:
        db.execute("ALTER TABLE orders ADD COLUMN revision INTEGER DEFAULT 1")
        db.execute("INSERT INTO orders VALUES (?,5,'WEST','ONLINE','VOID',999,1,2)", (FRIDAY,))
        db.execute("UPDATE totals SET n=7 WHERE d=?", (FRIDAY,))
    ex = executor(sales)
    assert (await ex.run(definition, request())).assurance.achieved_level == "L2"
    with sqlite3.connect(sales.database) as db:
        db.execute("UPDATE orders SET revision=? WHERE revision=2", (broken,))
    for ref in (False, True):
        with pytest.raises(Refusal) as err:
            await ex.run(definition, request(), force_reference_engine=ref)
        assert err.value.code == "revision_sequence"


def test_increments_cannot_claim_l3_from_one_key_per_grain(tmp_path):
    ref, _ = independent(tmp_path)
    with pytest.raises(Refusal) as err:
        build_logical_plan(_revised("increments", roster=ref), request())
    assert err.value.code == "roster_grain"


@pytest.mark.parametrize("level", ["L2", "L3"])
async def test_failed_dated_control_retains_confirmed_and_unexplained_empty_days(tmp_path, level):
    sales = source(tmp_path)
    roster, snapshot = independent(tmp_path)
    ex = executor(sales, snapshot) if level == "L3" else executor(sales)
    definition = graph(roster=roster if level == "L3" else None)
    weekend = request(period=dict(start=FRIDAY, end="2026-01-05"))
    assert len((await ex.run(definition, weekend)).assurance.verified_empty_days) == 2
    with sqlite3.connect(sales.database) as db:
        db.execute("DELETE FROM totals WHERE d='2026-01-04'")
    with pytest.raises(Refusal) as err:
        await ex.run(definition, weekend)
    receipt = err.value.details["assurance"]
    assert receipt["verified_empty_days"] == ["2026-01-03"]
    assert receipt["missing_days"] == ["2026-01-04"]
    assert receipt["achieved_level"] == "L1"


@pytest.mark.parametrize("physical,family", [
    ("INT2", "number"), ("INT4", "number"), ("INT8", "number"), ("UUID", "text"),
    ("BPCHAR(8)", "text"), ("CHARACTER(24)", "text"), ("MONEY", "number"), ("TIME(6)", "text"),
    ("DEC(16,4)", "number"), ("FIXED(12,2) UNSIGNED", "number"),
])
def test_storage_aliases_match_tsm(physical, family):
    assert database.storage(physical) == family
    if family == "number":
        assert database._wire(Decimal("1.25"), physical, "postgres") == "1.25"


@pytest.mark.parametrize("declared,reflected", [
    ("INT2", "SMALLINT"), ("INT4", "INTEGER"), ("INT8", "BIGINT"), ("BPCHAR(7)", "CHAR(7)"),
    ("CHARACTER(7)", "CHAR(7)"), ("DEC(12,4)", "DECIMAL(12, 4)"), ("FIXED(12,4)", "DECIMAL(12,4)"),
])
def test_storage_aliases_verify_without_losing_declared_width(declared, reflected):
    assert database._normalized(declared) == database._normalized(reflected)
    assert database._normalized(declared) != database._normalized("DECIMAL(12,2)")


@pytest.mark.parametrize("reference", [False, True])
def test_postgres_money_decodes_as_numeric_before_sql_or_reference_math(reference):
    definition = graph()
    definition.binding.facts["orders"].physical_types["amount"] = "MONEY"
    plan = compile_physical_plan(definition, build_logical_plan(definition, request()), dialect="postgres",
                                 actor_domain="finance", source_pins={"sales": "v"}, force_reference_engine=reference)
    query = sqlglot.parse_one(plan.statements[0].sql, read="postgres")
    assert any(c.this.name == "amount" and c.to.is_type(exp.DataType.Type.DECIMAL)
               for c in query.find_all(exp.Cast))


@pytest.mark.parametrize("rounding,expected", [("HALF_UP", "-1.235"), ("HALF_EVEN", "-1.234")])
def test_decimal_ties_ignore_process_decimal_traps(rounding, expected):
    from decimal import Inexact, Rounded, localcontext
    from app.tally.tse.aggregate import ingest_numeric

    policy = NumericPolicy(mode="bounded_decimal", decimal_scale=3, rounding=rounding)
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert ingest_numeric(-1.2345, policy) == Fraction(expected)
        assert ingest_numeric("1/3", policy) == Fraction("0.333")
