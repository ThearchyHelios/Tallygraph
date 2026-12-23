"""A split interval has one identity even when its segments span dates."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db.models import DataSource
from app.modeling.compiler import compile_executable_metric_from_rules
from app.monitoring.quality import ReconciliationSpec


async def test_malformed_dates_are_flagged_without_aborting_the_probe():
    from sqlalchemy import text

    from app.db.base import SessionLocal
    from app.semantics.periods import invalid_assignment_day

    async with SessionLocal() as session:
        dialect = session.get_bind().dialect.name
        invalid = invalid_assignment_day("stamp", dialect)
        failed = await session.execute(text(f"""
            WITH samples(stamp, bad) AS (VALUES
                ('2028-02-29 02:30', FALSE), ('2028-02-29T23:59:01', FALSE), ('2000-02-29', FALSE),
                ('1900-02-29', TRUE), ('2027-02-29', TRUE), ('2028-04-31', TRUE), ('2028-14-01', TRUE),
                ('2028-02-29 broken', TRUE), ('2028-02-29 26:17', TRUE), ('2028-2-9', TRUE), (NULL, TRUE))
            SELECT stamp FROM samples WHERE ({invalid}) <> bad
        """))
        assert failed.all() == []


def blueprint():
    return {
        "fact_table": "records", "date_column": "bucket",
        "start_ts_column": "opened", "end_ts_column": "closed",
        "numerator_col": "qty", "denominator_col": "ceiling",
        "denominator_is_capacity_ceiling": True,
        "dim_columns": ["region", "station", "slot"], "object_join_cols": ["region", "station"],
        "subgrain_col": "slot",
        "dimensions": [{"key": x, "column": x} for x in ("region", "station", "slot")],
    }


def test_interval_identity_uses_parent_and_whole_interval_across_month(tmp_path: Path):
    db = tmp_path / "case.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE records(bucket TEXT, region TEXT, station TEXT, slot TEXT, opened TEXT, closed TEXT, qty INT, ceiling INT)")
        rows = [
            ("2027-01-31", "A", "X", "N", "2027-01-31 20:00", "2027-01-31 22:00", 11, 100),
            ("2027-01-31", "A", "X", "N", "2027-01-31 22:00", "2027-02-01 04:00", 19, 100),
            ("2027-01-31", "A", "X", "N", "2027-02-01 04:00", "2027-02-01 07:00", 22, 100),
            ("2027-02-01", "A", "X", "N", "2027-02-01 20:00", "2027-02-02 04:00", 30, 100),
            ("2027-02-01", "A", "X", "N", "2027-02-02 04:00", "2027-02-02 07:00", 17, 100),
            ("2027-02-01", "B", "X", "N", "2027-02-01 16:00", "2027-02-01 23:00", 44, 100),
        ]
        conn.executemany("INSERT INTO records VALUES(?,?,?,?,?,?,?,?)", reversed(rows))
        for rule, dates in (("shift_start_date", ["2027-01-31", "2027-02-01"]),
                            ("shift_end_date", ["2027-02-01", "2027-02-02"])):
            compiled = compile_executable_metric_from_rules(blueprint(), {"cross_day_attribution": rule})
            sql = (compiled["sql_template"].replace("{{select_dims}}", "bucket, region, ")
                   .replace("{{group_by}}", "GROUP BY bucket, region")
                   .replace("{{and_where}}", "").replace("{{order_by}}", ""))
            expected = {(dates[0], "A", 52), (dates[1], "A", 47), ("2027-02-01", "B", 44)}
            assert set(conn.execute(sql)) == expected
            from app.monitoring.reconcile import fact_period_source
            spec = ReconciliationSpec.from_mapping(compiled["reconcile_spec"])
            assert ReconciliationSpec.from_mapping(spec.to_dict()) == spec
            table, period = fact_period_source(DataSource(kind="sqlite", database=str(db)), spec)
            assert set(conn.execute(f"SELECT {period}, region, SUM(qty) FROM {table} f GROUP BY 1,2")) == expected


@pytest.mark.parametrize(("rule", "missing"), [
    ("shift_end_date", "end_ts_column"), ("shift_start_date", "start_ts_column"),
    ("factory_calendar", "calendar"), ("unknown", "strategy"),
])
def test_missing_time_role_cannot_apply_an_unrequested_date(rule, missing):
    bp = blueprint()
    bp.pop(missing, None)
    compiled = compile_executable_metric_from_rules(bp, {"cross_day_attribution": rule})
    assert compiled["unmapped_rules"]
    assert compiled["issues"][0]["severity"] == "blocking"
    assert missing in compiled["issues"][0]["missing_bindings"]


def test_registration_is_not_interchangeable_with_occurrence():
    bp = blueprint()
    bp["deduction"] = {"table": "adjustments", "amount_col": "qty", "occurrence_date_col": "d",
                       "join_pairs": [("region", "region"), ("station", "station")]}
    bad = compile_executable_metric_from_rules(bp, {"deduction_date_rule": "registration_date"})
    assert bad["unmapped_rules"]
    assert bad["issues"][0]["missing_bindings"] == ["registration_date_col"]
    bp["deduction"]["registration_date_col"] = "recorded"
    good = compile_executable_metric_from_rules(bp, {"deduction_date_rule": "registration_date"})
    assert not good["unmapped_rules"]
    assert good["reconcile_spec"]["deduction_period_column"] == "recorded"
    assert "d.recorded" in good["sql_template"]


@pytest.mark.asyncio
async def test_boundary_verification_and_runtime_both_block_missing_or_conflicting_time(tmp_path):
    from app.modeling.verifier import _check_interval_boundaries
    from app.monitoring.quality import PeriodCalculation
    from app.monitoring.reconcile import _probe_reconciliation_spec_for_period

    db = tmp_path / "edge.sqlite"
    source = DataSource(id="period-source", kind="sqlite", name="synthetic", database=str(db), readonly=True)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE records(bucket TEXT, region TEXT, station TEXT, slot TEXT, opened TEXT, closed TEXT, qty INT, ceiling INT)")
        conn.executemany("INSERT INTO records VALUES(?,?,?,?,?,?,?,?)", [
            ("2027-01-31", "A", "X", "N", "2027-01-31 20:00", "2027-02-01 00:00", 42, 100),
            ("2027-01-31", "A", "X", "N", "2027-02-01 00:00", "2027-02-01 07:00", 13, 100),
        ])
    spec = compile_executable_metric_from_rules(blueprint(), {"cross_day_attribution": "shift_start_date"})["reconcile_spec"]
    out = await _check_interval_boundaries(source, spec, ["2027-01-30"])
    assert out["status"] == "passed", out
    assert out["split_date_count"] == out["outside_reference_periods"] == 1
    end_spec = compile_executable_metric_from_rules(blueprint(), {"cross_day_attribution": "shift_end_date"})["reconcile_spec"]
    for bad in ("2027-02-29 07:00", "2027-02-01 broken", "2027/02/01 07:00"):
        # A bad segment can be masked by MAX() or move the interval out of both
        # chosen dates. The independent check must still notice it in this scope.
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE records SET closed=? WHERE qty=13", (bad,))
        out = await _check_interval_boundaries(source, end_spec, ["2027-02-01"])
        assert out["status"] == "failed" and out["conflicts"] == 1, out
        checks = []
        await _probe_reconciliation_spec_for_period(
            source, ReconciliationSpec.from_mapping(end_spec), period="2027-02-01", grain="day", scope={},
            calc=PeriodCalculation("2027-02-01"), checks=checks, missing_items=[],
        )
        assert any(c.code == "interval_time_conflict" and c.blocking for c in checks)
    for stamp in (None, "", "2027-02-01 01:00"):
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE records SET opened=? WHERE qty=42", (stamp,))
        out = await _check_interval_boundaries(source, spec, ["2027-01-30"])
        assert out["status"] == "failed" and out["conflicts"] == 1
        checks = []
        await _probe_reconciliation_spec_for_period(
            source, ReconciliationSpec.from_mapping(spec), period="2027-01-31", grain="day", scope={},
            calc=PeriodCalculation("2027-01-31"), checks=checks, missing_items=[],
        )
        assert any(c.code == "interval_time_conflict" and c.blocking for c in checks)
