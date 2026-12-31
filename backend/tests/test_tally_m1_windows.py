"""Synthetic calendar windows and the managed, transaction-bound projection interface."""
from copy import deepcopy
from datetime import date
import sqlite3
from types import SimpleNamespace

import pytest

from app.data import engine, tally_readonly as ro
from app.data.guard import QueryLimits, SqlRejected
from app.tally.contracts import Period, Refusal, digest
from app.tally.host import learn_completeness
from app.tally.tse import calendar, database, qualified
from app.tally.tse.projection import compile_bound
from app.tally.tsm import predicates
from app.tally.tsm.binding import Calendar, FactBinding
from app.tally.tsm.graph import compile_rule


DAY = {"start": "2024-03-10", "end": "2024-03-11", "days": 1}
ZONE = "America/New_York"


def inputs(*, detail="business_date", control="business_date", physical="TEXT"):
    tables, raw, relations = {}, {}, {}
    for table, role, mode in (("a", "base", detail), ("b", "expected", control)):
        columns = {"key": "TEXT", "x": "INTEGER", "day": physical if mode == "business_date" else "TIMESTAMP"}
        tables[table] = dict(source_id="s", snapshot_id="v", table=table, columns=columns)
        relations[role] = dict(table=table, day="day", date_kind=mode, keys=["key"])
        value = {"business_date": DAY["start"], "instant": "2024-03-10T05:00:00Z",
                 "local_time": "2024-03-10T00:00:00"}[mode]
        row = dict(day=value, key="key")
        if role == "base":
            row["x"] = 3
        raw[role] = [dict(query_id=role, index=0, row=row)]
    proposal = dict(name="Amount", unit="", axes={}, fact=relations["base"], roster=relations["expected"],
                    variants=[dict(meaning="Amount", quote="Amount", left=dict(op="sum", field="x"))])
    state = dict(tables=tables, proposal=proposal, object="amount", zone=ZONE)
    return compile_rule(SimpleNamespace(id="m", revision=1, state=state), 0, "test"), raw


def full_clock(d):
    return calendar.resolve(Period(start=DAY["start"], end=DAY["end"]), d.binding.calendar)


def _daily_proof():
    # Exercise the physical binding and count comparison only. No study or
    # registration is created and no authentication or signing is performed.
    period = {"start": DAY["start"], "end": DAY["end"]}
    observation = dict(period=period, decision=dict(batch=dict(table="control", day="dt", count="n")))
    state = dict(proposal=dict(fact=dict(table="data")), observation=observation, tables={
        "data": dict(source_id="detail", snapshot_id="a"),
        "control": dict(source_id="independent", table="totals", snapshot_id="b",
                        columns={"dt": "DATE", "n": "INTEGER"}),
    })
    link = learn_completeness.batch_link(state)
    rows = [dict(row=dict(dt=DAY["start"], n=1))]
    keys = [(DAY["start"], "one")]
    control = qualified._control_total(link, rows, keys, DAY)
    return state, dict(complete=False, observed_keys=digest(keys), batch=control)


@pytest.mark.parametrize("field,wrong", [
    ("snapshot", "old"), ("table", "alternative"), ("day", "other_date"),
    ("count", "raw_count"), ("control", ""), ("matched", 1), ("received", True),
    ("days", 2), ("received", 0),
])
def test_daily_count_must_belong_to_the_exact_control(field, wrong):
    state, proof = _daily_proof()
    obs = state["observation"]
    feedback = dict(period=obs["period"])
    assert learn_completeness._matched_control(state, obs, feedback, proof)
    proof["batch"][field] = wrong
    assert not learn_completeness._matched_control(state, obs, feedback, proof)


def test_equal_daily_count_does_not_prove_member_identity_or_observation_authority():
    state, proof = _daily_proof()
    assert proof["batch"]["matched"] and not proof["complete"]
    state["trial"] = dict(feedback=dict(period=state["observation"]["period"],
                                        results=[dict(value="3", proof=proof, level="L3")]))
    task = SimpleNamespace(state=state, learning_head="head", observation_verified=False)
    assert learn_completeness.levels(task, {"ready": False}) == ["L1"]
    task.in_flight = True
    assert learn_completeness.levels(task, {"ready": False}) == []
    d, raw = inputs()
    raw["expected"][0]["row"]["key"] = "someone_else"
    with pytest.raises(Refusal) as error:
        qualified.qualify(d, raw, DAY)
    assert error.value.code == "population_gap"


def test_missing_day_cannot_be_inferred_from_matching_period_total():
    state, _ = _daily_proof()
    batch = learn_completeness.batch_link(state)
    window = dict(DAY, end="2024-03-12", days=2)
    records = [dict(row=dict(dt=DAY["start"], n=1))]
    members = [(DAY["start"], "one")]
    assert not qualified._control_total(batch, records, members, window)["matched"]
    records.append(dict(row=dict(dt=DAY["end"], n=0)))
    assert qualified._control_total(batch, records, members, window)["matched"]
    with pytest.raises(Refusal) as error:
        qualified._control_total(batch, [*records, records[0]], members, window)
    assert error.value.code == "invalid_control"


@pytest.mark.parametrize("physical", ["DATE", "TEXT"])
def test_business_dates_retain_the_same_day_keys_and_membership_with_both_window_shapes(physical):
    d, raw = inputs(physical=physical)
    if physical == "DATE":
        raw["base"][0]["row"]["day"] = date.fromisoformat(DAY["start"])
    for items in raw.values():
        # The exclusive upper bound must never create an extra obligation or participant.
        extra = deepcopy(items[0])
        extra["row"]["day"], extra["index"] = DAY["end"], 1
        items.append(extra)
    clock = full_clock(d)
    assert clock["seconds"] == 23 * 3600
    compact = dict(DAY)
    rows, proof, states = qualified.qualify(d, raw, compact)
    full_rows, full_proof, full_states = qualified.qualify(d, raw, clock)
    assert rows == full_rows and states == full_states
    assert proof["keys"] == full_proof["keys"] and proof["expected"] == proof["participants"] == 1
    assert rows[0]["day"] == DAY["start"] and compact == DAY
    assert qualified.reduce(d, compact, rows, proof, [])["parent"]["value"] == "3"


@pytest.mark.parametrize("change", [
    {"start": "2024-03-10T00:00:00"}, {"start": "20240310"}, {"start": "2024-02-30"},
    {"start": DAY["end"]}, {"end": "2024-03-09"}, {"days": True}, {"days": 1.0}, {"days": 2},
    {"days": "1"}, {"days": 0}, {"zone": ZONE}, {"zone": "No/Such_Zone"}, {"seconds": 82800},
    {"from": "2024-03-10T00:00:00-04:00"}, {"cutoff": "00:00:00"}, {"extra": None},
])
def test_compact_window_has_exactly_three_canonical_fields(change):
    d, raw = inputs()
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, {**DAY, **change})
    assert exc.value.code == "window_drift"


@pytest.mark.parametrize("field", ["start", "end", "days", "zone", "from", "until", "closed", "exceptions"])
def test_missing_window_fields_cannot_be_inferred(field):
    d, raw = inputs()
    window = dict(DAY) if field in DAY else full_clock(d)
    del window[field]
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, window)
    assert exc.value.code == "window_drift"


def test_compact_window_counts_business_days_across_a_fall_back():
    d, raw = inputs()
    window = dict(start="2024-11-02", end="2024-11-04", days=2)
    for items in raw.values():
        items[0]["row"]["day"] = window["start"]
        second = deepcopy(items[0])
        second["row"]["day"], second["index"] = "2024-11-03", 1
        items.append(second)
    clock = calendar.resolve(Period(start=window["start"], end=window["end"]), d.binding.calendar)
    assert clock["seconds"] == 49 * 3600
    rows, proof, _ = qualified.qualify(d, raw, window)
    assert [r["day"] for r in rows] == ["2024-11-02", "2024-11-03"]
    assert proof["keys"] == qualified.qualify(d, raw, clock)[1]["keys"]
    d.binding.calendar = Calendar(zone=ZONE, cutoff="01:30")
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, window)
    assert exc.value.code == "ambiguous_time"


@pytest.mark.parametrize("change", [
    {"from": "2024-03-10T00:00:00-04:00"}, {"until": "2024-03-11T00:00:00-05:00"},
    {"zone": "Unknown/Zone"}, {"zone": "America/Toronto"}, {"seconds": 86400},
    {"cutoff": "01:00:00"}, {"exceptions": {"2024-03-10": "03:00:00"}}, {"closed": True},
])
def test_full_clock_preserves_all_boundary_checks(change):
    d, raw = inputs()
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, {**full_clock(d), **change})
    assert exc.value.code == "window_drift"


@pytest.mark.parametrize("side", ["detail", "control"])
@pytest.mark.parametrize("kind", ["instant", "local_time"])
def test_timestamp_on_either_relation_requires_a_full_clock(side, kind):
    d, raw = inputs(**{side: kind})
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, DAY)
    assert exc.value.code == "window_drift"
    assert qualified.qualify(d, raw, full_clock(d))[1]["complete"]


@pytest.mark.parametrize("name", ["base", "expected"])
def test_timestamp_cannot_hide_in_a_date_column(name):
    d, raw = inputs()
    raw[name][0]["row"]["day"] = "2024-03-10T00:00:00-05:00"
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, DAY)
    assert exc.value.code == "invalid_date"


def test_compact_window_cannot_bypass_calendar_or_roster_checks():
    d, raw = inputs()
    d.binding.calendar = Calendar(zone=ZONE, cutoff="02:30")
    with pytest.raises(Refusal, match="跳时"):
        qualified.qualify(d, raw, DAY)
    d.binding.calendar = Calendar(zone=ZONE, require_closed=True, closed_through="2024-03-09")
    with pytest.raises(Refusal, match="闭账"):
        qualified.qualify(d, raw, DAY)
    d.binding.calendar = Calendar(zone=ZONE).model_copy(update={"zone": "Unknown/Zone"})
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, DAY)
    assert exc.value.code == "window_drift"
    d.binding.calendar = Calendar(zone=ZONE)
    raw["expected"] = []
    with pytest.raises(Refusal) as exc:
        qualified.qualify(d, raw, DAY)
    assert exc.value.code == "population_gap"


@pytest.fixture
def read_inputs(tmp_path):
    path = tmp_path / "window.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t(day DATE, unused TEXT)")
        conn.execute("INSERT INTO t VALUES ('2024-03-10', 'unused')")
    conn.close()
    source = SimpleNamespace(id="s", kind="sqlite", database=str(path), enabled=True, readonly=True, origin="manual",
                             options={}, schema_cache={"tables": {"t": {"columns": [{"name": "day", "type": "DATE"}]}}})
    branches = {"a": FactBinding(source_id="s", table="t", date_column="day")}
    periods = (Period(start=DAY["start"], end=DAY["end"]),)
    principal = SimpleNamespace(role="user", username="u", groups=())
    limits = QueryLimits(timeout_seconds=3, max_rows=2)
    plan = compile_bound(source, branches, periods, principal)
    return source, branches, periods, principal, limits, digest([plan.sql, plan.params])


@pytest.mark.parametrize("precision", [6, 7, 8, 9])
@pytest.mark.parametrize("zone,mode", [
    ("", "local_time"), (" WITH TIME ZONE", "instant"), (" WITHOUT TIME ZONE", "local_time"),
])
def test_native_timestamp_precision_matches_semantic_storage(read_inputs, precision, zone, mode):
    physical = f"TIMESTAMP({precision}){zone}"
    source, branches, *_ = read_inputs
    source.schema_cache["tables"]["t"]["columns"][0]["type"] = physical
    link = branches["a"]
    link.date_kind = mode
    link._calendar = Calendar(zone="UTC")
    if precision > 6:
        for lookup in (predicates.storage, database.storage):
            with pytest.raises(Refusal) as error:
                lookup(physical)
            assert error.value.code == "physical_type"
        with pytest.raises(Refusal, match="类型"):
            database.verify_schema(source.schema_cache, source, link)
        return
    assert database.storage(physical) == predicates.storage(physical) == "timestamp"
    assert database.verify_schema(source.schema_cache, source, link)
    link.date_kind = "business_date"
    with pytest.raises(Refusal):
        database.verify_schema(source.schema_cache, source, link)


async def test_managed_dispatch_only_on_the_verified_transaction(read_inputs, monkeypatch):
    source, _, _, actor, limits, _ = read_inputs
    original = engine.run_query
    dispatched = []

    async def observe(current, statement, **kw):
        assert current is source and kw == {"principal": actor, "limits": limits}
        assert type(statement) is database.BoundRead
        assert (await statement.conn.exec_driver_sql("PRAGMA query_only")).scalar_one() == 1
        dispatched.append(statement)
        result = await original(current, statement, **kw)
        with pytest.raises(Refusal, match="事务"):
            await original(current, statement, **kw)
        return result

    monkeypatch.setattr(engine, "run_query", observe)
    result = await database.execute(*read_inputs)
    assert len(dispatched) == 1 and result.rows == [[0, DAY["start"]]]
    assert "unused" not in result.sql
    with pytest.raises(Refusal, match="事务"):
        await original(source, dispatched[0], limits=limits, principal=actor)


async def test_replacement_transaction_and_unknown_plan_cannot_read(read_inputs):
    source, branches, periods, actor, limits, fingerprint = read_inputs
    async with ro.connection(source, limits.timeout_seconds) as conn:
        read = database.BoundRead(conn, branches, periods, fingerprint, 0)
        await conn.rollback()
        await conn.exec_driver_sql("BEGIN")
        with pytest.raises(Refusal, match="事务"):
            await engine.run_query(source, read, limits=limits, principal=actor)
    with pytest.raises(SqlRejected):
        await engine.run_query(source, SimpleNamespace(sql="SELECT 1"), limits=limits, principal=actor)


async def test_changed_plan_is_rejected_before_connection(read_inputs, monkeypatch):
    def must_not_open(*args, **kwargs):
        pytest.fail("opened a connection for a different plan")

    monkeypatch.setattr(ro, "connection", must_not_open)
    with pytest.raises(Refusal) as error:
        await database.execute(*read_inputs[:-1], "different")
    assert error.value.code == "projection_changed"


def test_nanosecond_floor_does_not_cross_midnight_or_discard_offset():
    cal = Calendar(zone="Asia/Shanghai")
    day, at = calendar.locate("2026-01-02T15:59:59.999999999Z", "instant", cal)
    assert day == date(2026, 1, 2) and at.microsecond == 999999
    assert calendar.locate("2026-01-03T00:00:00.000000001+08:00", "instant", cal)[0] == date(2026, 1, 3)
    with pytest.raises(Refusal, match="纳秒"):
        calendar.locate("2026-01-03T00:00:00.0000000001Z", "instant", cal)
