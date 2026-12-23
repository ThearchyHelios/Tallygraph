"""Importers must not replace a business definition with a different aggregation."""
import sqlite3

import pytest

from app.data.semantic_interchange import _measure_to_sql
from app.data.semantic_metrics import MetricInvalid
from tests.fixtures.sources import sqlite_source
from tests.test_modeling_onboarding import iso_env


@pytest.mark.parametrize("aggregation", ["median", "percentile", "distinct_unknown", "", None])
def test_unsupported_measure_never_turns_into_a_mean_or_total(aggregation):
    with pytest.raises(MetricInvalid):
        _measure_to_sql({"name": "wait", "agg": aggregation, "expr": "amount"})


@pytest.mark.parametrize("industry,agg,title", [
    ("shop", "sum", "实收金额"), ("service", "average", "平均响应时间"),
    ("library", "count_distinct", "借阅人数"),
])
async def test_skip_only_unrepresentable_metrics_during_preview_create_and_overwrite(iso_env, industry, agg, title):
    _, client, tmp = iso_env
    with sqlite3.connect(db := tmp / "source.db") as cx:
        cx.execute("CREATE TABLE facts (amount INTEGER)")
        cx.executemany("INSERT INTO facts VALUES (?)", [(1,), (2,), (100,), (2,)])
    sid = await sqlite_source(industry, db, schema=True)
    ms = [{"name": k, "expr": "amount", "agg": a} for k, a in
          (("valid", agg), ("unavailable", "median"), ("other", "mode"))]
    document = {"semantic_models": [{"name": "data", "model": "ref('facts')", "measures": ms}],
                "metrics": [
                    {"name": "approved", "label": title, "type": "simple", "type_params": {"measure": "valid"}},
                    {"name": "unsupported", "type": "simple", "type_params": {"measure": "unavailable"}},
                    {"name": "relative", "type": "ratio", "type_params": {"numerator": "other", "denominator": "valid"}},
                    {"name": "missing", "type": "simple", "type_params": {"measure": "absent"}},
                    {"name": "unresolved", "type": "derived", "type_params": {"expr": "absent", "measures": ["absent"]}},
                    {"name": "future", "type": "custom"},
                    {"name": "running", "type": "cumulative", "type_params": {"measure": "valid"}},
                ]}

    async def load(dry=False):
        r = await client.post("/api/semantic-metrics/import-osi",
                              json={"source_id": sid, "document": document, "format": "metricflow", "dry_run": dry})
        assert r.status_code == 200, r.text
        return r.json()

    for dry in (True, False):
        result = await load(dry)
        assert [v["key"] for v in result["created"]] == ["approved"]
        assert len(result["skipped"]) == 6 and all(x["reason"] for x in result["skipped"])
        card = result["created"][0]
        with sqlite3.connect(db) as cx:
            value = cx.execute("SELECT " + card["sql_expression"] + " FROM facts").fetchone()[0]
        assert value == {"shop": 105, "service": 26.25, "library": 3}[industry]
    ms[0]["agg"] = "median"
    refused = await load()
    assert refused["updated"] == [] and len(refused["skipped"]) == 7
    found = await client.get("/api/semantic-metrics/" + card["id"])
    assert found.json()["metric"]["version"] == card["version"]
    assert found.json()["metric"]["sql_expression"] == card["sql_expression"]


def test_derived_measures_require_unambiguous_operands_on_one_table():
    from app.data.semantic_interchange import _extract_candidate_metric_defs

    def model(table, names):
        return {"model": f"ref('{table}')", "measures": [
            {"name": name, "expr": name, "agg": "sum"} for name in names]}

    doc = {"semantic_models": [model("groups", ["size", "total"]), model("orders", ["amount", "qty", "total"])],
           "metrics": [
               {"name": "price", "type": "ratio", "type_params": {"numerator": "amount", "denominator": "qty"}},
               {"name": "bad", "type": "ratio", "type_params": {"numerator": "amount", "denominator": "size"}},
               {"name": "margin", "type": "derived", "type_params": {
                   "expr": "amount - qty", "measures": ["amount", "qty"]}},
               {"name": "collision", "type_params": {"measure": "total"}},
           ]}
    _, (price, bad, margin, collision) = _extract_candidate_metric_defs(doc, fmt="metricflow")
    assert price["table_name"] == margin["table_name"] == "orders"
    assert "跨表" in bad["_error"] and "重名" in collision["_error"]
    with sqlite3.connect(":memory:") as cx:
        result = cx.execute(f"SELECT {price['sql_expression']}, {margin['sql_expression']} "
                            "FROM (SELECT 10 AS amount, 3 AS qty)").fetchone()
        assert result == (10 / 3, 7)
