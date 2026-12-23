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


@pytest.mark.parametrize("industry,title", [
    ("orders", "区域实收"), ("claims", "已赔付金额"), ("school", "实缴学费"),
])
async def test_business_filters_and_settlement_period_survive_import(iso_env, industry, title):
    _, client, tmp = iso_env
    with sqlite3.connect(db := tmp / "records.db") as cx:
        cx.execute("CREATE TABLE facts (opened TEXT, paid_at TEXT, region TEXT, valid INTEGER, amount INTEGER, units INTEGER)")
        cx.executemany("INSERT INTO facts VALUES (?, ?, ?, ?, ?, ?)", [
            ("2026-05-01", "2026-05-20", "A", 0, 100, 1),
            ("2026-04-28", "2026-05-20", "B", 1, 20, 4),
            ("2026-05-15", "2026-05-16", "C", 1, 7, 1),
            ("2026-05-19", "2026-06-02", "A", 1, 12, 2),
        ])
    sid = await sqlite_source(industry, db, schema=True)
    model = {"name": "activity", "model": "ref('facts')", "defaults": {"agg_time_dimension": "opened"},
             "dimensions": [
                 {"name": "opened", "type": "time"},
                 {"name": "settled", "type": "time", "expr": "paid_at", "type_params": {"time_granularity": "month"}},
                 {"name": "area", "type": "categorical", "expr": "region"},
             ],
             "measures": [
                 {"name": "fee", "expr": "amount", "agg": "sum", "agg_time_dimension": "settled"},
                 {"name": "volume", "expr": "units", "agg": "sum", "agg_time_dimension": "settled"},
             ]}
    region = "region = 'A' OR region = 'B'"
    both = {"where_filters": [{"where_sql_template": region}, {"where_sql_template": "valid = 1"}]}
    items = [
        {"name": "net", "label": title, "type_params": {"measure": {"name": "fee", "filter": "valid = 1"}},
         "filter": region},
        {"name": "average", "type": "ratio", "type_params": {"numerator": "fee", "denominator": "volume"},
         "filter": both},
        {"name": "rest", "type": "derived", "type_params": {"expr": "charge - volume",
          "measures": [{"name": "fee", "alias": "charge"}, "volume"]},
         "filter": ["{{ Dimension('activity__area') }} IN ('A','B')", "valid = 1"]},
    ]
    body = {"source_id": sid, "format": "metricflow", "document": {"semantic_models": [model], "metrics": items}}
    for dry in (True, False):
        response = await client.post("/api/semantic-metrics/import-osi", json={**body, "dry_run": dry})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["skipped"] == []
        assert {m["key"] for m in result["created"]} == {"net", "average", "rest"}
        for m in result["created"]:
            assert (m["date_column"], m["default_time_grain"]) == ("paid_at", "month")
            selector = {"definition": m} if dry else {"metric_id": m["id"]}
            preview = await client.post("/api/semantic-metrics/preview", json={
                **selector, "date_from": "2026-05-01", "date_to": "2026-05-31",
            })
            assert preview.status_code == 200, preview.text
            assert preview.json()["rows"] == [[{"net": 20, "average": 5, "rest": 16}[m["key"]]]]


@pytest.mark.parametrize("case", [
    "unknown_filter", "partial_filter", "missing_date", "wrong_date_kind", "missing_default",
    "ambiguous_dates", "duplicate_date", "ratio_dates", "derived_dates", "shifted_input",
    "derived_literal", "unbound_column", "nested_filter", "malformed_date",
])
def test_unrepresentable_inputs_never_change_the_meaning_of_a_measure(case):
    from app.data.semantic_interchange import _extract_candidate_metric_defs

    dims = [{"name": "created", "type": "time"}, {"name": "settled", "type": "time"},
            {"name": "area", "type": "categorical"}]
    paid = {"name": "paid", "expr": "amount", "agg": "sum"}
    model = {"model": "ref('facts')", "defaults": {"agg_time_dimension": "created"},
             "dimensions": dims, "measures": [paid, {"name": "quantity", "agg": "sum", "expr": "units"}]}
    metric = {"name": "net", "type_params": {"measure": "paid"}}
    if case == "unknown_filter":
        metric["filter"] = {"conditions": ["valid = 1"]}
    elif case == "partial_filter":
        metric["filter"] = {"where_filters": [{"where_sql_template": "valid = 1"}, {"sql": "region = 'B'"}]}
    elif case in ("wrong_date_kind", "missing_date"):
        paid["agg_time_dimension"] = "area" if case == "wrong_date_kind" else "lost"
    elif case == "missing_default":
        model["defaults"]["agg_time_dimension"] = "lost"
    elif case == "ambiguous_dates":
        model["defaults"] = {}
    elif case == "duplicate_date":
        dims.append({"name": "created", "type": "time", "expr": "other"})
    elif case == "ratio_dates":
        paid["agg_time_dimension"] = "settled"
        metric.update(type="ratio", type_params={"numerator": "paid", "denominator": "quantity"})
    elif case == "malformed_date":
        dims[0]["type_params"] = {"time_granularity": "none"}
    else:
        ref = {"name": "paid"}
        if case == "derived_dates":
            paid["agg_time_dimension"] = "settled"
        elif case == "shifted_input":
            ref["offset_window"] = "1 month"
        elif case == "nested_filter":
            ref["filter"] = {"where_sql_template": "valid = 1"}
        expr = {"derived_literal": "CASE WHEN 'paid' = 'paid' THEN quantity END",
                "unbound_column": "paid - quantity + other"}.get(case, "paid - quantity")
        metric.update(type="derived", type_params={"expr": expr, "measures": [ref, "quantity"]})
    _, (candidate,) = _extract_candidate_metric_defs({"semantic_models": [model], "metrics": [metric]}, fmt="metricflow")
    assert candidate.get("_error"), candidate


def test_derived_division_never_truncates_or_mistakes_quoted_labels_for_measures():
    from app.data.semantic_interchange import _extract_candidate_metric_defs

    doc = {
        "semantic_models": [{"model": "ref('facts')", "measures": [
            {"name": name, "expr": name, "agg": "sum"} for name in ("cost", "orders")]}],
        "metrics": [{"name": "per_order", "type": "derived", "type_params": {
            "expr": "CASE WHEN 'orders' = 'orders' THEN cost / orders END", "measures": ["cost", "orders"],
        }}],
    }
    _, (metric,) = _extract_candidate_metric_defs(doc, fmt="metricflow")
    assert metric["date_column"] == "" and metric["default_time_grain"] == "none"
    assert "'orders'" in metric["sql_expression"]
    with sqlite3.connect(":memory:") as cx:
        for count, answer in [(3, 10 / 3), (0, None)]:
            value, = cx.execute(
                f"SELECT {metric['sql_expression']} FROM (SELECT 10 AS cost, ? AS orders)", (count,)
            ).fetchone()
            assert value == answer


async def test_bad_filter_or_missing_time_column_cannot_replace_a_working_definition(iso_env):
    _, client, tmp = iso_env
    with sqlite3.connect(db := tmp / "claims.db") as cx:
        cx.execute("CREATE TABLE cases (fee INTEGER, category TEXT)")
    sid = await sqlite_source("claim_review", db, schema=True)
    good = {"key": "fine", "label": "赔付", "table_name": "cases", "expression": "SUM(fee)",
            "filter": "category = 'approved  claim'"}
    path = "/api/semantic-metrics/import-osi"

    async def submit(metrics, dry=False):
        response = await client.post(path, json={"source_id": sid, "format": "osi", "overwrite": True,
                                               "dry_run": dry, "document": {"metrics": metrics}})
        assert response.status_code == 200, response.text
        return response.json()

    original, = (await submit([good]))["created"]
    for dry in (True, False):
        result = await submit([
            {**good, "filter": {"where_sql_template": ""}},
            {**good, "key": "never", "time_dimension": "unknown_date"},
            {**good, "key": "other"},
        ], dry)
        assert [row["key"] for row in result["created"]] == ["other"]
        assert not result["updated"]
        assert {err["key"] for err in result["skipped"]} == {"fine", "never"}
        current = (await client.get("/api/semantic-metrics/" + original["id"])).json()["metric"]
        assert current["filter_sql"] == good["filter"]
        assert current["version"] == original["version"]


async def test_import_preview_and_save_agree_on_protected_definitions(iso_env):
    from tests.test_attribution_plans import prepare
    from tests.test_measure_journeys import api

    _, client, _ = iso_env
    key, _ = await prepare(client, "门店零售额", "sum", "元")
    old = (await api(client, "GET", "/api/semantic-metrics/" + key))["metric"]
    item = {"key": key, "label": "改用均价", "table_name": "rows_table", "expression": "AVG(amount)"}
    for dry in (True, False):
        result = await api(client, "POST", "/api/semantic-metrics/import-osi", json={
            "source_id": old["source_id"], "format": "osi", "dry_run": dry,
            "document": {"metrics": [item, {**item, "key": "unit_price"}]},
        })
        assert [m["key"] for m in result["created"]] == ["unit_price"]
        assert not result["updated"]
        blocked, = result["skipped"]
        assert blocked["key"] == key and "建模" in blocked["reason"]
        assert (await api(client, "GET", "/api/semantic-metrics/" + key))["metric"] == old


def test_derived_inputs_can_share_the_only_unambiguous_date():
    from app.data.semantic_interchange import _extract_candidate_metric_defs

    doc = {"semantic_models": [{
        "model": "ref('transactions')",
        "dimensions": [{"name": "settled", "expr": "paid_at", "type": "time"}],
        "measures": [
            {"name": "revenue", "agg": "sum", "expr": "amount", "agg_time_dimension": "settled"},
            {"name": "orders", "agg": "count", "expr": "1"},
        ],
    }], "metrics": [
        {"name": "average_fee", "type": "ratio", "type_params": {"numerator": "revenue", "denominator": "orders"}},
        {"name": "fee", "type_params": {"measure": "revenue"}, "meta": {"date_column": "other"}},
    ]}
    _, (price, conflicting) = _extract_candidate_metric_defs(doc, fmt="metricflow")
    assert price["date_column"] == "paid_at"
    assert conflicting.get("_error"), conflicting
