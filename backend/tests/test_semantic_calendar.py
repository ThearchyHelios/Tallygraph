"""The same source date can map to different business dates in different scopes."""
import sqlite3
import pytest

from app.db.models import DataSource
from app.modeling.compiler import compile_executable_metric_from_rules
from app.modeling.verifier import _check_interval_boundaries
from app.monitoring.quality import PeriodCalculation, ReconciliationSpec
from app.monitoring.reconcile import _probe_reconciliation_spec_for_period, fact_period_source


def make_plan():
    return {"fact_table": "records", "date_column": "bucket", "dim_columns": ["area", "unit", "part"],
            "object_join_cols": ["area", "unit"], "subgrain_col": "part",
            "numerator_col": "qty", "denominator_col": "qty_limit", "denominator_is_capacity_ceiling": True,
            "calendar": {"table": "dates", "source_day": "origin", "period": "assigned_day", "scope": {"area": "site"}}}


@pytest.mark.asyncio
async def test_scoped_calendar_and_missing_or_duplicate_keys(tmp_path):
    db = tmp_path / "calendar.sqlite"
    source = DataSource(id="cal", kind="sqlite", name="fixture", database=str(db), readonly=True)
    result = compile_executable_metric_from_rules(make_plan(), {"cross_day_attribution": "calendar_lookup"})
    assert result["issues"] == []
    spec = ReconciliationSpec.from_mapping(result["reconcile_spec"])
    assert ReconciliationSpec.from_mapping(spec.to_dict()) == spec
    fact, assigned = fact_period_source(source, spec)
    sql = (result["sql_template"].replace("{{select_dims}}", "bucket, area, ")
           .replace("{{group_by}}", "GROUP BY bucket, area").replace("{{and_where}}", "").replace("{{order_by}}", ""))
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE records(bucket, area, unit, part, qty, qty_limit)")
        conn.execute("CREATE TABLE dates(origin, site, assigned_day)")
        conn.execute("INSERT INTO records VALUES('2026-12-31','A',1,1,12,100),('2026-12-31','A',1,1,30,100),"
                     "('2026-12-31','B',1,1,13,100)")
        conn.execute("INSERT INTO dates VALUES('2026-12-31','A','2027-01-01'),('2026-12-31','B','2026-12-30')")
        expected = {("2027-01-01", "A", 42), ("2026-12-30", "B", 13)}
        assert set(conn.execute(sql)) == expected
        assert set(conn.execute(f"SELECT {assigned}, area, SUM(qty) FROM {fact} r GROUP BY 1,2")) == expected
    report = await _check_interval_boundaries(source, spec.to_dict(), ["2026-12-30"])
    assert report["status"] == "passed" and report["row_count"] == 3, report
    for mutation in ["UPDATE dates SET assigned_day='2027-02-29' WHERE site='A'",
                     "INSERT INTO dates SELECT * FROM dates WHERE site='A'", "DELETE FROM dates WHERE site='A'"]:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE dates SET assigned_day='2027-01-01' WHERE site='A'")
            conn.execute(mutation)
        report = await _check_interval_boundaries(source, spec.to_dict(), ["2026-12-30"])
        assert report["status"] == "failed" and report["conflicts"] == 2, report
        checks = []
        await _probe_reconciliation_spec_for_period(
            source, spec, period="2027-01-01", grain="day", scope={"area": "A"},
            calc=PeriodCalculation("2027-01-01"), checks=checks, missing_items=[])
        assert any(c.code == "calendar_mapping_conflict" and c.blocking for c in checks)
        unaffected = []
        await _probe_reconciliation_spec_for_period(
            source, spec, period="2026-12-30", grain="day", scope={"area": "B"},
            calc=PeriodCalculation("2026-12-30"), checks=unaffected, missing_items=[])
        assert not any(c.code == "calendar_mapping_conflict" for c in unaffected)


@pytest.mark.parametrize("binding", [{"period": "x.invalid"}, {"scope": {"absent": "site"}}, {"source_day": "assigned_day"}])
def test_invalid_calendar_role_does_not_compile(binding):
    bp = make_plan()
    bp["calendar"].update(binding)
    result = compile_executable_metric_from_rules(bp, {"cross_day_attribution": "factory_calendar"})
    assert not result["sql_template"]
    assert result["issues"][0]["code"] == "CALENDAR_BINDING_REQUIRED"
