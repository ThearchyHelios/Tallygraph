"""Bound questions must restrict the requested object even when a template supplies its own dates."""
from contextlib import closing
import json
import sqlite3

import pytest
from sqlalchemy import select

from app.chat import meaning, metric_choice, query_period
from app.db.base import new_id
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_metrics import SemanticMetric
from app.modeling.compiler import compile_executable_metric_from_rules
from app.tools.metrics import run_metric_query
from app.tools.registry import ToolContext
from tests.fixtures.sources import sqlite_source
from tests.test_ledger_nlchange import _acting
from tests.test_modeling_onboarding import iso_env  # noqa: F401


DAY = "2026-12-22"
DIM = {"key": "site", "column": "site", "label": "网点"}


async def _publish(iso_env, template, *, day="biz_day", dimension=DIM):
    session, client, tmp = iso_env
    path = tmp / "daily.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE facts (biz_day TEXT, site TEXT, qty INTEGER, base INTEGER)")
        db.execute("CREATE TABLE sites (site TEXT)")
        db.execute("CREATE TABLE refunds (biz_day TEXT, site TEXT, refund INTEGER)")
        db.executemany("INSERT INTO refunds VALUES (?,?,?)", [(DAY, "1050", 1), (DAY, "0050", 4)])
        db.executemany("INSERT INTO sites VALUES (?)", [("1050",), ("0050",), ("2025",)])
        db.executemany("INSERT INTO facts VALUES (?,?,?,?)", [
            (DAY, "1050", 4, 10), (DAY + " 23:59", "1050", 3, 10),
            (DAY, "0050", 8, 10), (DAY, "2025", 9, 10), ("2026-12-23", "1050", 1, 10),
        ])
    sid = await sqlite_source("units", path, schema=True)
    aid = new_id()
    session.add_all([
        App(id=aid, name="业绩", published_version=1, created_by="editor"),
        AppVersion(app_id=aid, version=1, spec={}, spec_hash="v", pins=[],
                   bindings={"slots": {"main": {"source_id": sid}}}),
        AppGrant(app_id=aid, principal_kind="user", principal="reader", role="use"),
    ])
    await session.commit()
    reply = await client.post("/api/semantic-metrics", json=dict(
        key="result", name="网点业绩", source_id=sid, table_name="facts", date_column=day,
        calc_mode="sql_template", sql_template=template, dimensions=[dimension], status="enabled",
    ))
    assert reply.status_code == 201, reply.text
    return await session.scalar(select(SemanticMetric).filter_by(key="result"))


async def _query(metric, code):
    day = DAY if metric.date_column else None
    filters = {"site": code}
    scope = metric_choice.bind(dict(start=day, end=day, grain="total", metric_filters=filters), metric)
    with _acting("reader"):
        return await run_metric_query(ToolContext(run_options={meaning.OPTION: scope}), metric.key, filters=filters)


async def test_correct_calendar_alone_never_authorizes_the_unfiltered_total(iso_env):
    metric = await _publish(iso_env, "SELECT SUM(qty) FROM facts WHERE date(biz_day) >= {{date_from}} "
                           "AND date(biz_day) <= {{date_to}}")
    answer = await _query(metric, "1050")
    assert "对象筛选" in answer and "1050" not in answer
    assert query_period.template_filters_problem(metric, {"site": "1050"})
    assert not query_period.template_filters_problem(metric, {})


@pytest.mark.parametrize("template", [
    "SELECT SUM(qty) FROM facts WHERE 1=1 OR (1=1 {{and_where}})",
    "SELECT SUM(qty) FROM facts f LEFT JOIN sites d ON d.site=f.site {{and_where}}",
])
async def test_filter_must_restrict_fact_rows_even_for_undated_metrics(iso_env, template):
    dim = {**DIM, "column": "f.site"} if "JOIN" in template else DIM
    metric = await _publish(iso_env, template, day="", dimension=dim)
    answer = await _query(metric, "1050")
    assert "对象筛选" in answer and "1050" not in answer


@pytest.mark.parametrize("adjusted", [False, True])
async def test_generated_ratio_preserves_scope_and_last_day_with_one_preaggregated_source(iso_env, adjusted):
    deduction = dict(table="refunds", amount_col="refund", occurrence_date_col="biz_day",
                     join_pairs=[("site", "site")])
    spec = compile_executable_metric_from_rules(dict(
        fact_table="facts", date_column="biz_day", dimensions=[DIM], dim_columns=["site"],
        object_join_cols=["site"], numerator_col="qty", denominator_col="base",
        deduction=deduction if adjusted else None,
    ), {"deduction_date_rule": "occurrence_date"} if adjusted else {})
    assert not spec["issues"]
    metric = await _publish(iso_env, spec["sql_template"], day=spec["date_column"], dimension=spec["dimensions"][0])
    for code, expected in (("1050", 30 if adjusted else 35), ("0050", 40 if adjusted else 80), ("2025", 90)):
        result = await _query(metric, code)
        assert result.startswith("{"), result
        assert json.loads(result)["rows"] == [[expected]]


async def test_joined_template_retains_qualified_fact_filter(iso_env):
    metric = await _publish(iso_env, "SELECT SUM(f.qty) FROM facts f JOIN sites d ON d.site=f.site {{where}}",
                            day="f.biz_day", dimension={**DIM, "column": "f.site"})
    result = await _query(metric, "1050")
    assert result.startswith("{"), result
    assert json.loads(result)["rows"] == [[7]]


def test_all_resolved_values_have_to_appear_as_mandatory_outer_predicates():
    def issue(condition):
        return query_period.period_mismatch(
            "SELECT SUM(qty) FROM facts WHERE " + condition, dialect="sqlite",
            date_column="", start=None, end=None, grain="total", registered_template=True,
            filter_predicates=["site = '0050'", "kind IN ('a', 'b')"],
        )
    assert not issue("kind IN ('a', 'b') AND (site = '0050')")
    for condition in ("site = '0050'", "kind IN ('a', 'b') AND site = '50'",
                      "site = '0050' AND (kind IN ('a', 'b') OR exempt = 1)"):
        failure = issue(condition)
        assert "对象筛选" in failure and "0050" not in failure


@pytest.mark.parametrize("projection", [
    "SELECT b.biz_day, b.qty, b.site FROM facts b WHERE b.biz_day < '2026-12-01'",
    "SELECT b.biz_day, b.qty, b.site FROM facts b LIMIT 5",
    "SELECT b.biz_day, b.qty, b.site FROM facts b JOIN refunds r ON b.biz_day < r.biz_day",
    "SELECT b.biz_day, b.qty, b.site FROM facts b LEFT JOIN refunds r ON r.biz_day = date(b.biz_day, '-1 day')",
    "SELECT b.biz_day, b.qty, b.site FROM facts b JOIN refunds r ON b.site = r.site AND r.biz_day = '2026-12-05'",
    "SELECT r.biz_day, b.qty, b.site FROM facts b LEFT JOIN refunds r ON b.site = r.site",
    "SELECT '2026-12-22' AS biz_day, b.qty, b.site FROM facts b",
])
def test_preaggregated_sources_still_cannot_shift_or_clip_the_window(projection):
    sql = (f"WITH groups AS ({projection}) SELECT SUM(qty) FROM groups "
           "WHERE biz_day >= '2026-12-22' AND biz_day < '2026-12-23'")
    assert query_period.period_mismatch(sql, dialect="sqlite", date_column="biz_day", start=DAY,
                                        end=DAY, grain="total", registered_template=True)
