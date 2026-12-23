"""Uploaded worksheet names remain physical sources, even inside generated subqueries."""
from io import BytesIO
import sqlite3

from openpyxl import Workbook
import pytest

from app.data.semantic_metrics import compile_metric_sql
from app.db.models import DataSource
from app.modeling.measures import compile_measure
from tests.test_measure_journeys import api
from tests.test_modeling_onboarding import XLSX_MIME, iso_env  # noqa: F401


@pytest.mark.parametrize("sheet_name,title,kind,unit,values,totals", [
    ("observations", "观测鸟种数", "distinct_count", "种",
     ("白鹭", "白鹭", "绿头鸭", "白鹭", "绿头鸭", "黑鹳"), (2, 3)),
    ("ranked", "仓库期末库存", "last", "件", (10, 15, 20, 18, 11, 40), (35, 51)),
    ("ObSeRvAtIoNs", "平均配送用时", "average", "分钟", (25, 15, 20, 32, 15, 25), (20, 24)),
])
async def test_worksheet_name_survives_verification_publication_and_replay(
        iso_env, sheet_name, title, kind, unit, values, totals):
    _, client, _ = iso_env
    book = Workbook()
    sheet = book.active
    sheet.title = sheet_name
    sheet.append(["recorded_on", "area", "reading"])
    for i, value in enumerate(values):
        sheet.append([f"2026-0{4 + i // 3}-0{1 + i % 3}", ("A", "A", "B")[i % 3], value])
    data = BytesIO()
    book.save(data)
    uploaded = await api(client, "POST", "/api/datasources/upload", data={"name": "monthly_records"},
                         files={"file": ("monthly.xlsx", data.getvalue(), XLSX_MIME)})
    ws = await api(client, "POST", "/api/modeling/workspaces", json={"name": title})
    path = "/api/modeling/workspaces/" + ws["id"]
    await api(client, "PATCH", path, json={"source_ids": [uploaded["source"]["id"]],
                                           "business_settings": {"domain_pack": "generic"}})
    await api(client, "POST", path + "/documents", json={"title": title, "raw_text": f"按月核对{title}。"})
    refs = [{"period": p, "expected_value": v} for p, v in zip(("2026-04", "2026-05"), totals)]
    await api(client, "POST", path + "/documents", json={
        "title": "独立月报", "doc_role": "reference_answer", "raw_text": "核对月报",
        "structured_tables": [{"sheet": "月报", "columns": list(refs[0]), "rows": refs}],
    })
    await api(client, "PUT", path + "/field-mappings", json={
        "fact_table_name": sheet_name, "date_column": "recorded_on", "object_column": "area",
        "numerator_column": "reading", "metric_kind": kind, "metric_grain": "month", "metric_unit": unit,
    })
    await api(client, "POST", path + "/verify", json={})
    mapped = await api(client, "GET", path)
    metric, = [m for m in mapped["candidates"] if m["kind"] == "metric"]
    assert metric["verification_status"] == "verified", metric["verification_report"]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": mapped["revision"], "selected_candidate_keys": [key], "request_id": title,
    })
    report = await api(client, "POST", "/api/monitoring/checks?background=false", json={
        "metric_key": key, "mode": "diagnose", "scope": {}, "base_period": "2026-04",
        "target_period": "2026-05", "investigation_mode": "deterministic",
    })
    assert report["status"] == "completed" and report["trust_level"] == "verified_trusted"
    assert (report["base_value"], report["target_value"]) == totals


def snapshot(table, calendar=None):
    blueprint = {"fact_table": table, "date_column": "recorded_on", "dim_columns": ["area"],
                 "measure": {"kind": "last", "column": "reading"},
                 "dimensions": [{"key": "area", "column": "area", "label": "区域"}]}
    rules = {}
    if calendar:
        blueprint["calendar"] = {"table": calendar, "source_day": "src_day", "period": "fiscal_day"}
        rules["cross_day_attribution"] = "calendar_lookup"
    return compile_measure(blueprint, rules)


@pytest.mark.parametrize("fact,calendar", [
    ("ObServations", "RANKED"), ("RaNkEd", "OBSERVATIONS"), ("observations", "_al_observations"),
])
def test_calendar_references_and_fact_references_are_both_unambiguous(fact, calendar):
    metric = dict(snapshot(fact, calendar), key="month_end", name="月末结余", default_time_grain="month")
    sql, _ = compile_metric_sql(metric, source=DataSource(name="test", kind="sqlite"),
                                group_by_date=True, time_grain="month")
    with sqlite3.connect(":memory:") as conn:
        conn.execute(f"CREATE TABLE {fact}(recorded_on TEXT, area TEXT, reading REAL)")
        conn.execute(f"INSERT INTO {fact} VALUES ('2026-04-30', 'N', 1), ('2026-05-01', 'N', 3)")
        conn.execute(f"CREATE TABLE {calendar}(src_day TEXT, fiscal_day TEXT)")
        conn.execute(f"INSERT INTO {calendar} VALUES ('2026-04-30', '2026-05-01'), ('2026-05-01', '2026-05-02')")
        assert conn.execute(sql).fetchall() == [("2026-05", 3)]


def test_non_colliding_template_remains_byte_identical_for_definition_snapshots():
    assert snapshot("stock")["sql_template"] == (
        "WITH observations AS (SELECT f.recorded_on AS recorded_on, f.area, f.reading FROM stock f)"
        ", ranked AS (SELECT observations.*, ROW_NUMBER() OVER (PARTITION BY area, {{period_bucket}} "
        "ORDER BY recorded_on DESC) AS _al_rank, COUNT(*) OVER (PARTITION BY area, recorded_on) AS _al_at_time "
        "FROM observations WHERE 1=1 {{and_where}}) SELECT {{select_dims}} "
        "CASE WHEN MAX(_al_at_time) = 1 AND COUNT(reading) = COUNT(*) THEN SUM(reading) END AS value "
        "FROM ranked WHERE _al_rank = 1 {{group_by}} {{order_by}}"
    )
