"""Synthetic, offline integration from bound projection through eligibility and replay."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.data import tally_readonly as ro
from app.db.models import DataSource, SourceSnapshot
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import service
from app.tally.tse import aggregate, calendar, database, facts, materials, planning, qualified, reader
from app.tally.tse.request import Request
from app.tally.tsm import graph
from app.tally.tsm.binding import BindingRevision, Calendar, Definition, FactBinding
from app.tally.tsm.model import Measure

ACTOR = SimpleNamespace(username="member", role="user", groups=())
ZONE = "America/New_York"
SPRING = Period(start="2024-03-10", end="2024-03-11")
FALL = Period(start="2024-11-03", end="2024-11-04")


class Source:
    """Only the host catalog is in memory. The SQLite source is a real, separate read-only connection."""
    def __init__(self, tmp_path, ddl, *, upload=False):
        self.file = tmp_path / "synthetic.sqlite"
        with sqlite3.connect(self.file) as db:
            db.executescript(ddl)
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
            schema = {"tables": {name: {"columns": [{"name": k, "type": t} for k, t in
                       db.execute("SELECT name,type FROM pragma_table_xinfo(?)", (name,))]} for name in names}}
        db.close()
        self.row = DataSource(id="s", name="synthetic", enabled=True, readonly=True, kind="sqlite",
                              database=str(self.file), schema_cache=schema, options={},
                              origin="upload" if upload else "manual", current_snapshot_id="v" if upload else None)
        self.snap = SimpleNamespace(id="v", source_id="s", db_path=str(self.file), schema_cache=schema,
                                    retired_at=None, created_at=None, db_sha256=hashlib.sha256(self.file.read_bytes()).hexdigest())
        self.events = []

    async def get(self, model, key, **kwargs):
        return {(DataSource, "s"): self.row, (SourceSnapshot, "v"): self.snap}.get((model, key))

    async def begin(self, *args, **event):
        self.events.append(event)

    async def received(self, *args, **event):
        self.events.append(event)

    async def read(self, links, *, metadata=None, periods=(SPRING,), budget=10, projection=None, actor=ACTOR):
        info = metadata or await reader.describe_sources(self, links, actor)
        return await reader.read(self, links, info["vector"], actor, periods=iter(periods), action="action",
                                 meter=self, timeout=5, row_budget=budget, projection=projection)


def scoped(*, mode="instant", zone=ZONE, physical="TIMESTAMP", amount="INTEGER", control="DATE"):
    tables = {
        "a": {"source_id": "s", "table": "a", "snapshot_id": "v",
              "columns": {"at_time": physical, "k": "TEXT", "v": amount, "spare": "TEXT"}},
        "b": {"source_id": "s", "table": "b", "snapshot_id": "v",
              "columns": {"d": control, "k": "TEXT"}}}
    proposal = {"name": "M", "unit": "", "axes": {"spare": "Axis"},
                "fact": {"table": "a", "keys": ["k"], "day": "at_time", "date_kind": mode},
                "roster": {"table": "b", "keys": ["k"], "day": "d"},
                "variants": [{"quote": "M", "meaning": "M", "left": {"op": "sum", "field": "v"}}]}
    state = {"tables": tables, "object": "m", "proposal": proposal, "zone": zone}
    return graph.compile_rule(SimpleNamespace(state=state, id="generic", revision=1), 0, "test")


async def planned(src, d, periods=(SPRING,)):
    opts = {"reference": {"kind": "actual", "period": periods[1]}} if len(periods) == 2 else {}
    q = Request(release_id="r", period=periods[0], **opts)
    bound = planning.bind(d, q, "explore")
    links = d.program.links() if isinstance(d, graph.Scoped) else d.binding.implementations[0].facts
    info = await reader.describe_sources(src, links, ACTOR)
    needs = service.demands(bound)
    plan = planning.plan(bound, needs, {"native": info}, context={})
    assert plan["status"] == "ready"
    selected = plan["choices"][0]
    metadata = {"native": json.loads(json.dumps(selected["source"]))}
    assert planning.plan(bound, needs, metadata, context={}) == plan
    return bound, selected, links


@pytest.mark.parametrize("mode,start,allowed", [
    ("reject", "2024-02-01", False), ("calendar_month", "2024-02-01", True),
    ("calendar_month", "2024-02-02", False), ("daily_rate", "2024-02-02", True),
])
def test_comparison_offer_checks_the_published_window_policy(mode, start, allowed):
    d = scoped()
    d.model.policy.unequal_months = mode
    q = Request(release_id="r", period=Period(start=start, end="2024-03-01"), operations=["C04"],
                reference={"kind": "actual", "period": Period(start="2024-01-01", end="2024-02-01")})
    bound = planning.bind(d, q, "explore")
    need = next(n for n in service.demands(bound) if n["operation"] == "C04")
    offer = materials.offer(bound, d.binding.implementations[0], need, [], "")
    assert (not offer["issue"]) == allowed


async def test_pinned_timestamp_real_projection_qualification_and_replay(tmp_path):
    src = Source(tmp_path, """
        CREATE TABLE a(at_time TIMESTAMP, k TEXT, v INTEGER, spare TEXT);
        CREATE TABLE b(d DATE, k TEXT);
        INSERT INTO a VALUES
          ('2024-03-10T04:59:59.999999Z','x',10,'u'),
          ('2024-03-10T05:00:00Z','x',1,'u'),
          ('2024-03-11T03:59:59.999999Z','y',4,'u'),
          ('2024-03-11T04:00:00Z','x',30,'u'),
          ('2024-11-03T01:30:00-04:00','x',2,'u'),
          ('2024-11-03T01:30:00-05:00','z',5,'u');
        INSERT INTO b VALUES ('2024-03-10','x'), ('2024-03-10','y'),
          ('2024-11-03','x'), ('2024-11-03','z'), ('2024-12-01','x');
    """, upload=True)
    d = graph.decode(scoped().wire())
    bound, choice, links = await planned(src, d, (SPRING, FALL))
    raw, receipts = await src.read(links, metadata=choice["source"], budget=8,
                                   periods=bound.periods.values(), projection=d.program.links(choice["projection"]))
    assert len(receipts) == 1 and receipts[0]["row_count"] == 8 and len(src.events) == 2
    assert all(set(i["row"]) == {"at_time", "k", "v"} for i in raw["base"])
    points, materials, issue = qualified.compute(bound, [], raw)
    assert issue is None
    receipts = {r["query_id"]: r for r in json.loads(json.dumps(receipts))}
    for side, total, hours in [("target", "5", 23), ("reference", "7", 25)]:
        clock = bound.windows[side]
        assert clock["seconds"] == hours * 3600
        assert points[side]["parent"]["value"] == total
        stored = json.loads(json.dumps(materials[side]))
        assert qualified.replay(d, bound.request, stored, clock, receipts) == points[side]
        stored["raw"]["base"][0]["row"]["at_time"] = "2024-03-10T05:01:00Z"
        stored["raw_hash"] = digest(stored["raw"])  # a modified material cannot replace the receipt
        with pytest.raises(Refusal, match="回执"):
            qualified.replay(d, bound.request, stored, clock, receipts)


@pytest.mark.parametrize("settings", [
    {"zone": None}, {"mode": "business_date"}, {"physical": "TIMESTAMP(6) WITHOUT TIME ZONE"},
    {"mode": "local_time", "physical": "TIMESTAMPTZ"}, {"control": "TIMESTAMP"},
    {"physical": "TIMESTAMP(9)"}, {"physical": "UNKNOWN"}
])
def test_timestamp_requires_explicit_lossless_mapping_and_calendar(settings):
    with pytest.raises(Refusal):
        scoped(**settings)


@pytest.mark.parametrize("raw,mode", [
    ("2024-03-10T02:30:00", "local_time"), ("2024-11-03T01:30:00", "local_time"),
    ("2024-03-10T02:30:00", "instant"), ("2024-11-03T01:30:00-04:00", "local_time"),
    ("2024-03-10", "local_time"), ("2024-03-10T03:00:00.0000000009Z", "instant")
])
def test_no_guessed_offset_or_precision(raw, mode):
    with pytest.raises(Refusal):
        calendar.locate(raw, mode, Calendar(zone=ZONE))


def test_nanosecond_tail_floors_before_midnight():
    day, at = calendar.locate("2024-03-10T23:59:59.999999999Z", "instant", Calendar(zone="UTC"))
    assert day == date(2024, 3, 10)
    assert at.isoformat() == "2024-03-10T23:59:59.999999+00:00"


def test_cutoff_exceptions_and_interior_dst():
    with pytest.raises(Refusal, match="跳时"):
        calendar.resolve(Period(start="2024-03-09", end="2024-03-12"), Calendar(zone=ZONE, cutoff="02:15"))
    cal = Calendar(zone=ZONE, cutoff="06:00", exceptions={"2024-03-10": "07:00"})
    assert calendar.locate("2024-03-10T10:59:59.999999Z", "instant", cal)[0] == date(2024, 3, 9)
    assert calendar.locate("2024-03-10T11:00:00Z", "instant", cal)[0] == date(2024, 3, 10)
    with pytest.raises(ValidationError):
        BindingRevision(basis="test", implementations=[{"kind": "tables", "facts": {"f": {
            "source_id": "s", "table": "a", "date_column": "d", "date_kind": "local_time"}}}])


@pytest.mark.parametrize("physical", ["REAL", "DOUBLE PRECISION", "FLOAT", "FLOAT(24)", "BINARY_FLOAT", "FLOAT8"])
def test_float_has_a_reason_and_remedy(physical):
    with pytest.raises(Refusal, match="DECIMAL") as error:
        scoped(amount=physical)
    assert error.value.code == "binary_precision"
    with pytest.raises(Refusal, match="DECIMAL"):
        aggregate.reduce_state([{"values": {"v": 0.125}}], "v", Measure(label="m", fact="a"), allow_float=True)
    assert database._wire(Decimal("0.123456789123456789"), "DECIMAL(20,18)", "postgres") == "0.123456789123456789"


def model(revision, *, clock="business_date"):
    link = {"source_id": "s", "table": "items", "date_column": "d", "date_kind": clock,
            "key": ["k", "part"], "fields": {"amount": "v"}, "roles": {"axis": {"column": "spare"}}}
    if revision == "latest":
        link.update(revision="version", known_at="known", cancelled="cancelled")
    return Definition.model_validate({
        "model": {"object_id": "x", "name": "X", "owner": "test", "basis": "test", "population": "all",
                  "dimensions": {"axis": {"entity": "a", "label": "A", "role": "axis"}},
                  "facts": {"f": {"label": "F", "grain": "k, part", "revision": revision}},
                  "measures": {"amount": {"label": "amount", "fact": "f"}}, "output": "amount"},
        "binding": {"basis": "test", "calendar": {"zone": ZONE}, "implementations": [{
            "kind": "tables", "facts": {"f": link}}]}})


async def test_window_selects_entire_candidate_chains_before_asof_and_revision(tmp_path):
    src = Source(tmp_path, """
        CREATE TABLE items(d TEXT, k TEXT, part INTEGER, version INTEGER, known TEXT,
                           cancelled INTEGER, v INTEGER, spare TEXT);
        INSERT INTO items VALUES
          ('2024-03-10','A',1,1,'2024-03-10T01:00Z',0,10,'u'),
          ('2024-04-01','A',1,2,'2024-03-11T01:00Z',0,20,'u'),
          ('2024-04-01','B',1,1,'2024-03-10T01:00Z',0,23,'u'),
          ('2024-03-10','B',1,2,'2024-03-11T01:00Z',0,4,'u'),
          ('2024-03-10','C',1,1,'2024-03-10T01:00Z',0,30,'u'),
          ('2024-04-01','C',1,2,'2024-03-11T01:00Z',1,0,'u'),
          ('2024-04-01','A',2,1,'2024-03-10T01:00Z',0,9,'u'),
          ('2024-04-01','D',1,1,'2024-03-10T01:00Z',0,9,'u');
    """)
    d = model("latest")
    bound, choice, links = await planned(src, d)
    raw, receipts = await src.read(links, metadata=choice["source"], budget=6)
    assert receipts[0]["row_count"] == 6
    assert {r["row"]["k"] for r in raw["f"]} == {"A", "B", "C"}
    assert all("spare" not in r["row"] and r["row"]["part"] == 1 for r in raw["f"])
    planned_read = SimpleNamespace(bound=bound, choice=choice)
    point, materials, issue = service._read_tables(planned_read, d.binding.implementations[0], raw)
    assert issue is None and point["target"]["parent"]["value"] == "4"
    original = json.loads(json.dumps(materials["target"]))
    assert aggregate.aggregate(d.model, original["facts"], original["clock"], []) == point["target"]
    old = facts.materialize(d.model, "f", links["f"], raw["f"], d.binding.calendar,
                            as_of=datetime(2024, 3, 10, 22, tzinfo=UTC), windows=bound.windows, filters=[], groups=[])
    assert sorted(r["values"]["amount"] for r in old["target"]) == [10, 30]
    with pytest.raises(Refusal, match="截断"):
        await src.read(links, metadata=choice["source"], budget=5)
    with pytest.raises(Refusal, match="派发期间"):
        await src.read(links, metadata=choice["source"], periods=(FALL,))


@pytest.mark.parametrize("second,error", [
    ("'2024-04-01','x',1", "duplicate_fact"), ("'2024-03-10','x',1", "duplicate_fact"),
    ("'2024-03-10',NULL,1", "missing_identity"), ("'2024-03-10','x',NULL", "missing_identity")
])
async def test_global_identity_proof_includes_other_dates_and_null_keys(tmp_path, second, error):
    src = Source(tmp_path, f"""
        CREATE TABLE items(d TEXT, k TEXT, part INTEGER, v INTEGER, spare TEXT);
        INSERT INTO items VALUES ('2024-03-10','x',1,2,'u'),({second},2,'u'),('2025-04-01','y',1,2,'u');
    """)
    d = model("unique")
    bound, choice, links = await planned(src, d)
    raw, receipt = await src.read(links, metadata=choice["source"], budget=2)
    assert receipt[0]["row_count"] == 2
    with pytest.raises(Refusal) as fail:
        service._read_tables(SimpleNamespace(bound=bound, choice=choice), d.binding.implementations[0], raw)
    assert fail.value.code == error


@pytest.mark.parametrize("defect,expected", [("duplicate", "population_gap"), ("missing", "population_gap"),
                                            ("float", "binary_precision"), ("fold", "ambiguous_time")])
async def test_driver_or_eligibility_rejects_unknown_and_incomplete(tmp_path, defect, expected):
    extra = {"duplicate": "INSERT INTO b VALUES ('2024-11-03','x');",
             "missing": "INSERT INTO b VALUES ('2024-11-03','y');",
             "float": "UPDATE a SET v=0.1;", "fold": "UPDATE a SET at_time='2024-11-03T01:00:00';"}
    src = Source(tmp_path, """
        CREATE TABLE a(at_time TIMESTAMP, k TEXT, v INTEGER, spare TEXT);
        CREATE TABLE b(d DATE, k TEXT);
        INSERT INTO a VALUES ('2024-11-03T04:00:00','x',1,'u');
        INSERT INTO b VALUES ('2024-11-03','x');
    """ + extra[defect], upload=True)
    d = scoped(mode="local_time")
    bound, choice, links = await planned(src, d, (FALL,))
    with pytest.raises(Refusal) as fail:
        raw, _ = await src.read(links, metadata=choice["source"], periods=(FALL,), projection=d.program.links([]))
        qualified.compute(bound, [], raw)
    assert fail.value.code == expected


SIMPLE = """
    CREATE TABLE items(d TEXT, k TEXT, v INTEGER, who TEXT);
    INSERT INTO items VALUES ('2024-03-10','x',1,'a'), ('2024-03-10','y',2,'b');
"""


def simple():
    return {"f": FactBinding(source_id="s", table="items", date_column="d", fields={"amount": "v"})}


async def test_local_connection_is_readonly_and_metadata_fails_closed(tmp_path):
    src = Source(tmp_path, SIMPLE)
    async with ro.connection(src.row, 2) as conn:
        assert (await conn.exec_driver_sql("PRAGMA query_only")).scalar_one() == 1
        with pytest.raises(DBAPIError):
            await conn.exec_driver_sql("INSERT INTO items VALUES ('2024-03-10','z',3,'b')")
    with sqlite3.connect(src.file) as db:
        db.execute("ALTER TABLE items RENAME COLUMN v TO changed")
    db.close()
    with pytest.raises(Refusal) as fail:
        await src.read(simple())
    assert fail.value.code == "schema_changed"


async def test_scope_mask_and_bound_values_are_checked_before_and_during_read(tmp_path):
    src = Source(tmp_path, SIMPLE)
    links = simple()
    src.row.options = {"rls_policies": [{"table": "items", "column": "who", "group_map": {"grp": ["b"]},
                                         "user_map": {"member": ["a"]}}]}
    meta = await reader.describe_sources(src, links, ACTOR)
    raw, receipts = await src.read(links, metadata=meta)
    assert [r["row"] for r in raw["f"]] == [{"v": 1, "d": "2024-03-10"}]
    assert "who" not in str(receipts)
    with pytest.raises(Refusal, match="范围"):
        await src.read(links, metadata=meta, actor=SimpleNamespace(role="user", username="u", groups=("grp",)))
    with pytest.raises(Refusal, match="行权限"):
        await src.read({"f": links["f"].model_copy(update={"key": ["k"]})})
    src.row.options = {"mask_columns": ["items.V"]}
    with pytest.raises(Refusal, match="遮罩"):
        await src.read(links)
    assert len(src.events) == 2


@pytest.mark.parametrize("change", ["disabled", "write", "unknown", "timeout", "unverified_policy", "driver"])
async def test_unavailable_capability_never_dispatches(tmp_path, change):
    src = Source(tmp_path, SIMPLE)
    if change == "disabled":
        src.row.enabled = False
    if change == "write":
        src.row.readonly = False
    if change == "unknown":
        src.row.kind = "unknown"
    if change == "timeout":
        src.row.options = {"query_timeout_s": "0"}
    if change == "unverified_policy":
        src.row.options = {"rls_policies": [{"table": "items"}]}
    if change == "driver":
        src.row.kind = "postgres"
        src.row.options = {"init_command": "unknown"}
    with pytest.raises(Refusal):
        await src.read(simple())
    assert src.events == []


async def test_snapshot_checksum_and_metadata_float_refusal(tmp_path):
    src = Source(tmp_path, SIMPLE, upload=True)
    src.snap.db_sha256 = "0" * 64
    with pytest.raises(Refusal, match="完整性"):
        await src.read(simple())
    src.snap.schema_cache["tables"]["items"]["columns"][2]["type"] = "FLOAT"
    with pytest.raises(Refusal, match="DECIMAL"):
        await src.read(simple())


async def test_native_date_binding_is_pinned_even_when_columns_are_unchanged(tmp_path):
    src = Source(tmp_path, SIMPLE)
    links = simple()
    meta = await reader.describe_sources(src, links, ACTOR)
    links["f"].key = ["v"]
    with pytest.raises(Refusal) as fail:
        await src.read(links, metadata=meta)
    assert fail.value.code == "schema_changed" and not src.events


class DialectSession:
    """Offline call transcript only. This fake has no network or engine."""
    def __init__(self, kind, refuse=None):
        self.kind = kind
        self.dialect = SimpleNamespace(is_mariadb=kind == "mariadb")
        self.calls = []
        self.refuse = refuse
        self.ms = None

    async def exec_driver_sql(self, sql):
        self.calls.append(sql)
        if self.refuse and self.refuse in sql:
            raise RuntimeError("unavailable")
        if sql.startswith("SET LOCAL statement_timeout") or sql.startswith("SET SESSION max_execution_time"):
            self.ms = int(sql.split()[-1])
        if sql.startswith("SET SESSION max_statement_time"):
            self.ms = round(float(sql.split()[-1]) * 1000)
        return self

    def one(self):
        return ("on", "UTC", self.ms) if self.kind in ro.POSTGRES else (1, "+00:00", self.ms)


@pytest.mark.parametrize("kind", ["postgres", "postgresql", "mysql", "mariadb"])
async def test_native_guards_require_success_and_readback(kind):
    import time
    deadline = time.monotonic() + 5
    session = DialectSession(kind)
    await ro._setup(session, kind, deadline)
    assert any("READ ONLY" in c for c in session.calls)
    assert 0 < session.ms <= 5000
    session.one = lambda: (0, "+00:00", session.ms)
    with pytest.raises(ro.ReadUnavailable):
        await ro._setup(session, kind, deadline)
    for command in ("READ ONLY", "statement_timeout" if kind in ro.POSTGRES else "max_"):
        with pytest.raises(RuntimeError):
            await ro._setup(DialectSession(kind, command), kind, deadline)


async def test_oracle_timeout_and_readonly_cannot_be_skipped(monkeypatch):
    import time
    raw = SimpleNamespace(call_timeout=None)

    async def driver(conn):
        return raw

    monkeypatch.setattr(ro.engine, "_driver", driver)
    conn = DialectSession("oracle")
    await ro._setup(conn, "oracle", time.monotonic() + 5)
    assert 0 < raw.call_timeout <= 5000 and conn.calls == ["SET TRANSACTION READ ONLY"]
    with pytest.raises(RuntimeError):
        await ro._setup(DialectSession("oracle", "READ ONLY"), "oracle", time.monotonic() + 5)
    with pytest.raises(TimeoutError):
        await ro._setup(conn, "oracle", time.monotonic() - 1)


@pytest.mark.parametrize("kind,physical,mode,left,right", [
    ("postgresql", "TIMESTAMP(6) WITH TIME ZONE", "instant", "05:00:00+00:00", "04:00:00+00:00"),
    ("postgres", "TIMESTAMP WITHOUT TIME ZONE", "local_time", "10 00:00:00", "11 00:00:00"),
    ("mysql", "TIMESTAMP", "instant", "10 05:00:00", "11 04:00:00"),
    ("mariadb", "DATETIME", "local_time", "10 00:00:00", "11 00:00:00"),
    ("oracle", "DATE", "local_time", "10 00:00:00", "11 00:00:00")
])
def test_native_compiler_has_typed_dst_edges_and_whole_key_closure(kind, physical, mode, left, right):
    d = model("unique", clock=mode)
    links = d.binding.implementations[0].facts
    cols = {"d": physical, "k": "TEXT", "part": "INTEGER", "v": "INTEGER", "spare": "TEXT"}
    schema = {"tables": {"items": {"columns": [{"name": n, "type": t} for n, t in cols.items()]}}}
    src = SimpleNamespace(kind=kind, options={}, schema_cache=schema)
    reader.verify_schema(schema, src, links["f"])
    sql, layout = reader.compile_projection(src, links, [SPRING])
    assert left in sql and right in sql and " IN (SELECT " in sql and "SELECT *" not in sql
    assert set(layout[0][1]) == set(cols)


async def test_unproved_native_permissions_block_business_read():
    from app.tally.tse.projection import Relation
    rel = Relation("public", "items", {"d": "DATE"}, False, False, frozenset())

    async def reflect(*args):
        return {"d": {"type": "DATE"}}

    async def denied(*args):
        return [("d", False, False, False)]

    async def partial(*args):
        return [("d", True, True, False)]

    for rights in (denied, partial):
        conn = SimpleNamespace(execute=rights, run_sync=reflect)
        with pytest.raises(Refusal) as fail:
            await database._metadata(conn, SimpleNamespace(kind="postgres"), rel, {"d"})
        assert fail.value.status == 403


async def test_timeout_cannot_fall_back_to_general_engine(tmp_path, monkeypatch):
    src = Source(tmp_path, SIMPLE)

    async def timeout(*args):
        raise TimeoutError

    async def unsafe(*args, **kw):
        pytest.fail("general SQL path")

    monkeypatch.setattr(ro, "_setup", timeout)
    monkeypatch.setattr(ro.engine, "run_query", unsafe)
    with pytest.raises(Refusal) as fail:
        await src.read(simple())
    assert fail.value.code == "read_timeout"


async def test_service_dispatch_seal_and_offline_replay(tmp_path, monkeypatch):
    """A signed L2 release reads both sides of the spring clock cut in one union."""
    from app.api.deps import Principal
    from app.db.base import SessionLocal, new_id
    from app.db.models_tally import TallyAction, TallyRecord
    from app.tally.host import governance, learning, learn_registration, trials
    from tests.test_tally_m1_registration import packet_command

    src = Source(tmp_path, """
        CREATE TABLE a(at_time TIMESTAMP, k TEXT, v INTEGER, spare TEXT);
        CREATE TABLE b(d DATE, n INTEGER);
        INSERT INTO a VALUES ('2024-03-10T05:00:00Z','x',7,'u'),('2024-03-11T04:00:00Z','x',2,'u');
        INSERT INTO b VALUES ('2024-03-10',1),('2024-03-11',1);
    """)
    src.row.id = src.row.name = new_id()
    principal = Principal(username=None, mode="off", via="off")
    text = "按当地业务日汇总金额"
    proposal = dict(name="M", unit="元", axes={"spare": "Axis"},
                    fact=dict(table="T1", day="at_time", keys=["k"], date_kind="instant"),
                    variants=[dict(meaning=text, quote=text, left=dict(op="sum", field="v"))])
    async with SessionLocal() as s:
        s.add(src.row)
        await s.commit()
        study = await learning.begin_manual(s, principal, learning.ManualStudy(
            sources=[dict(source_id=src.row.id, table=t) for t in ("a", "b")],
            materials=text, zone=ZONE, proposal=proposal))
        packet = await learn_registration.build_review_packet(s, principal, study["id"],
            learn_registration.PacketRequest(revision=1, variant_index=0, period=SPRING,
                                             batch=dict(table="T2", day="d", count="n")))
        signed = await learn_registration.register_v2(s, principal, packet_command(packet))
        assert not signed["progress"]["can_submit"]
        trial = await trials.trial(s, principal, study["id"], trials.Trial(revision=2, request_id=new_id()))
        assert trial["progress"]["can_submit"]
        draft = await trials.decide(s, principal, study["id"], trials.Decision(
            revision=3, index=0, independent=False, basis=text, request_id=new_id()))
        for step in ("model", "binding"):
            await governance.review(s, principal, draft.id, step=step, reason=text, fingerprint=draft.fingerprint)
        release = await governance.publish(s, principal, draft.id)
        q = Request(release_id=release.row.id, period=SPRING, row_budget=2)
        prepared = await service.prepare(s, principal, q)
        result = await service.execute(s, principal, q, plan_id=prepared.plan["plan_id"], key=new_id())
    async with SessionLocal() as s:
        analysis = await s.get(TallyRecord, result)
        action = await s.get(TallyAction, analysis.action_id)
        assert action.state == "committed" and action.consumed == {"queries": 1, "rows": 2}
        point = await s.get(TallyRecord, analysis.body["endpoints"]["target"])
        assert point.body["endpoint"]["parent"]["value"] == "7"
        assert point.body["receipts"][0]["windows"].keys() == {"base", "batch"}

        async def no_new_query(*args, **kwargs):
            pytest.fail("replay issued a source read")

        monkeypatch.setattr(database, "execute", no_new_query)
        assert (await service.verify(s, principal, result))["verified"] is True


async def test_materialized_clock_replays_cutoff_and_cross_window_revision(tmp_path):
    src = Source(tmp_path, """
        CREATE TABLE items(d TIMESTAMP, k TEXT, part INTEGER, version INTEGER, known TEXT,
                           cancelled INTEGER, v INTEGER, spare TEXT);
        INSERT INTO items VALUES
          ('2024-03-10T10:00:00Z','x',1,1,'2024-03-10T10:00Z',0,10,'u'),
          ('2024-03-11T10:00:00Z','x',1,2,'2024-03-11T12:00Z',0,20,'u'),
          ('2024-03-11T09:59:59.999999Z','y',1,1,'2024-03-11T10:00Z',0,5,'u'),
          ('2024-03-10T09:59:59.999999Z','z',1,1,'2024-03-10T10:00Z',0,30,'u');
    """)
    data = model("latest", clock="instant").wire()
    data["binding"]["calendar"].update(cutoff="07:00:00", exceptions={"2024-03-10": "06:00", "2024-03-11": "06:00"})
    d = Definition.model_validate(data)
    bound, choice, links = await planned(src, d)
    raw, receipt = await src.read(links, metadata=choice["source"], budget=3)
    assert receipt[0]["row_count"] == 3
    points, material, issue = service._read_tables(SimpleNamespace(bound=bound, choice=choice),
                                                   d.binding.implementations[0], raw)
    assert issue is None and points["target"]["parent"]["value"] == "5"
    original = json.loads(json.dumps(material["target"]))
    assert aggregate.aggregate(d.model, original["facts"], original["clock"], []) == points["target"]
    original["facts"]["f"][0]["source_clock"]["value"] = "2024-03-11T10:00:00Z"
    with pytest.raises(Refusal) as error:
        aggregate.aggregate(d.model, original["facts"], original["clock"], [])
    assert error.value.code == "clock_drift"


@pytest.mark.parametrize("field", ["enabled", "schema"])
async def test_revalidate_after_dispatch_checkpoint(tmp_path, monkeypatch, field):
    src = Source(tmp_path, SIMPLE)

    async def drift(*args, **kwargs):
        if field == "enabled":
            src.row.enabled = False
        else:
            src.row.schema_cache["tables"]["items"]["columns"][2]["type"] = "NUMERIC"

    async def forbidden(*args, **kwargs):
        pytest.fail("opened a connection with stale authority")

    monkeypatch.setattr(src, "begin", drift)
    monkeypatch.setattr(database, "execute", forbidden)
    with pytest.raises(Refusal) as error:
        await src.read(simple())
    assert error.value.code == ("source_changed" if field == "enabled" else "schema_changed")


async def test_physical_roster_alias_cannot_supply_independence(tmp_path):
    src = Source(tmp_path, """
        CREATE TABLE a(at_time TIMESTAMP, k TEXT, v INTEGER, spare TEXT, d DATE);
    """, upload=True)
    d = scoped()
    d.program.sources["b"].table = "a"
    with pytest.raises(Refusal) as fail:
        await reader.describe_sources(src, d.program.links(), ACTOR)
    assert fail.value.code == "no_control" and not src.events


def test_postgres_union_nulls_are_typed_from_validated_fields():
    src = SimpleNamespace(kind="postgres", options={}, schema_cache={"tables": {"items": {
        "columns": [{"name": "d", "type": "DATE"}, {"name": "v", "type": "NUMERIC(20, 2)"}]}}})
    links = {key: simple()["f"] for key in ("a", "b", "c")}
    sql, layout = reader.compile_projection(src, links, [FALL])
    assert len(layout) == 3 and "CAST(NULL AS NUMERIC(20, 2))" in sql
    src.schema_cache["tables"]["items"]["columns"][1]["type"] = "NUMERIC(20, 2) OTHER"
    with pytest.raises(Refusal):
        reader.compile_projection(src, links, [FALL])


async def test_unwindowed_projection_keeps_non_date_first_slot_but_never_binds_it_as_day(tmp_path):
    from app.tally.tsm.binding import Tables
    src = Source(tmp_path, SIMPLE, upload=True)
    links = {"part": FactBinding(source_id="s", snapshot_id="v", table="items", date_column="v",
                                 fields={"c0": "v", "c1": "k"})}
    raw, _ = await src.read(links, periods=())
    assert [item["row"] for item in raw["part"]] == [{"v": 1, "k": "x"}, {"v": 2, "k": "y"}]
    with pytest.raises(Refusal, match="日期"):
        await reader.describe_tables(src, Tables(facts=links), ACTOR)
    with pytest.raises(Refusal, match="日期"):
        await src.read(links)
    assert len(src.events) == 2
