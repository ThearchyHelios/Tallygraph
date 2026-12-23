"""An independent metric changes only after the owner checks the old and new ledger totals."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3

import pytest

from app.chat import meaning
from app.data import catalog, metric_maintenance as maintenance
from app.data.semantic_metrics import (
    MetricConflict, MetricInvalid, create_metric, preview_metric_change, update_metric,
)
from app.ledger.business_definition import metric_definition
from app.tools.metrics import run_metric_query
from app.tools.registry import ToolContext
from tests.fixtures.sources import sqlite_source
from tests.test_ledger_nlchange import _acting
from tests.test_modeling_onboarding import iso_env  # noqa: F401

DAY = "2026-12-20"
SALES = ("retail", "门店实收金额", "元", "SUM(amount)", "")
RESPONSE = ("support", "工单处理时长", "分钟", 'SUM("amount")', "eligible = 1")
ACTIVITY = ("subscriptions", "会员活跃情况", "人", "COUNT(visitor)", "eligible = 1")


async def prepare(iso_env, scene=SALES, *, confirmed=True, date_column="biz_day"):
    session, _, tmp = iso_env
    industry, title, unit, expression, population = scene
    path = tmp / "records.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE facts (biz_day TEXT, amount INTEGER, visitor TEXT, eligible INTEGER)")
        db.executemany("INSERT INTO facts VALUES (?,?,?,?)", [
            (DAY, 30, "m1", 1), (DAY + " 23:59:59", 23, "m1", 1),
            (DAY, 800, "m2", 0), ("2026-12-21", 71, "m3", 1),
        ])
    sid = await sqlite_source(industry, path, schema=True)
    note = catalog.make_item("eligible = 1", "human", "confirmed" if confirmed else "proposed")
    await catalog.write_entry(session, sid, "facts", {"valid_filter": note}, if_version=0, actor="editor")
    row, source = await create_metric(session, {
        "key": "monthly", "name": title, "unit": unit, "source_id": sid, "table_name": "facts",
        "sql_expression": expression, "filter_sql": population, "date_column": date_column, "status": "enabled",
        "aliases": ["月度核对"], "description": "业务台账",
    }, actor="editor")
    await session.commit()
    return row, source


async def ask(row):
    scope = dict(start=DAY, end=DAY, grain="total", metric_id=row.id, metric_version=row.version, metric_key=row.key)
    ctx = ToolContext(run_options={meaning.OPTION: scope})
    return json.loads(await run_metric_query(ctx, row.key))["rows"]


@pytest.mark.parametrize("scene,key,change,old,new,title", [
    (SALES, "population", "valid", 853, 53, "仅计入目录确认的有效记录"),
    (RESPONSE, "aggregation", "average", 53, 26.5, "算术平均值"),
    (ACTIVITY, "aggregation", "distinct_count", 2, 1, "去重计数"),
], ids=["retail", "support", "subscriptions"])
async def test_review_change_ask_and_restore_with_fresh_ledger(iso_env, scene, key, change, old, new, title):
    session, _, _ = iso_env
    row, _ = await prepare(iso_env, scene)
    choices = await maintenance.options(session, row)
    before = next(item["value"] for item in choices[key] if item["current"])
    assert {"value": change, "label": title, "current": False} in choices[key]
    assert await ask(row) == [[old]]

    for version, target, previous, expected in [(2, change, old, new), (3, before, new, old)]:
        changes = {key: target}
        trial = dict(date_from=DAY, date_to=DAY, expected_value=str(expected))
        review = await maintenance.preview(session, row, changes, trial)
        assert review["previous_value"] == previous and review["new_value"] == expected
        assert review["change_impact"] == {"watches": 0, "metrics": 0, "plans": 0}
        exposed = json.dumps([choices, review])
        assert not any(word in exposed for word in ("workspace_id", "eligible", "amount", "visitor", "SELECT"))
        assert row.version == version - 1
        updated = await maintenance.apply(session, row, changes, {**trial, "review_id": review["review_id"]},
                                          actor="owner")
        await session.commit()
        assert updated.version == version and updated.updated_by == "owner"
        assert updated.aliases == ["月度核对"] and updated.description == "业务台账"
        assert await ask(updated) == [[expected]]
        definition = await metric_definition(session, updated)
        current = next(item["label"] for item in choices[key] if item["value"] == target)
        assert definition["inclusion" if key == "population" else "calculation"] == current


async def test_unused_metric_still_requires_correct_ledger_fresh_review_and_version(iso_env):
    session, _, tmp = iso_env
    row, _ = await prepare(iso_env)
    trial = dict(date_from=DAY, date_to=DAY, expected_value="53")
    changes = {"population": "valid"}
    with pytest.raises(MetricConflict):
        await preview_metric_change(session, row.id, {"filter_sql": "eligible = 1", "expected_version": 1}, trial)
    with pytest.raises(MetricInvalid, match="不一致"):
        await maintenance.preview(session, row, changes, {**trial, "expected_value": "853"})
    with pytest.raises(MetricInvalid, match="起止日期"):
        await maintenance.preview(session, row, changes, {**trial, "date_to": ""})
    with pytest.raises(MetricConflict):
        await maintenance.apply(session, row, changes, trial, actor="editor")
    review = await maintenance.preview(session, row, changes, trial)
    confirmed = {**trial, "review_id": review["review_id"]}
    with closing(sqlite3.connect(tmp / "records.db")) as db, db:
        # The proposed total is unchanged, but the old ledger differs now.
        db.execute("UPDATE facts SET amount=799 WHERE eligible=0")
    with pytest.raises(MetricConflict):
        await maintenance.apply(session, row, changes, confirmed, actor="editor")
    assert row.version == 1 and not row.filter_sql
    review = await maintenance.preview(session, row, changes, trial)
    assert review["previous_value"] == 852
    await update_metric(session, row.id, {"name": "门店实收"})
    with pytest.raises(MetricConflict):
        await maintenance.apply(session, row, changes, {**trial, "review_id": review["review_id"]}, actor="editor")
    assert row.version == 2 and not row.filter_sql


async def test_only_verified_predicates_and_proven_single_field_rules(iso_env):
    session, _, _ = iso_env
    row, source = await prepare(iso_env, confirmed=False)
    assert set(await maintenance.options(session, row)) == {"aggregation"}
    for changes in [{}, {"population": "valid"}, {"aggregation": "sum"}, {"aggregation": "distinct_count"},
                    {"aggregation": "AVG(amount)"}, {"filter_sql": "eligible=1"}]:
        with pytest.raises(MetricInvalid):
            await maintenance.preview(session, row, changes, {})
    row.filter_sql = "eligible = 1"
    assert not await maintenance.options(session, row)
    row.filter_sql = ""
    for rule in ["SUM(amount) / COUNT(*)", "SUM(CASE WHEN eligible = 1 THEN amount END)", "COUNT(*)",
                 "COUNT(DISTINCT visitor, amount)", "SUM(DISTINCT amount)"]:
        row.sql_expression = rule
        assert not await maintenance.options(session, row)
    row.sql_expression = "SUM(amount)"
    for field, value in [("filter_sql", "eligible = 0"), ("calc_mode", "sql_template"), ("status", "draft"),
                         ("owner_workspace_id", "published")]:
        previous = getattr(row, field)
        setattr(row, field, value)
        assert not await maintenance.options(session, row)
        setattr(row, field, previous)
    source.enabled = False
    assert not await maintenance.options(session, row)


async def test_restricted_readers_masking_and_row_permissions_apply_to_both_totals(iso_env):
    session, _, _ = iso_env
    row, source = await prepare(iso_env)
    trial = dict(date_from=DAY, date_to=DAY, expected_value="53")
    changes = {"population": "valid"}
    with _acting("reader"):
        assert not await maintenance.options(session, row)
        with pytest.raises(MetricConflict):
            await maintenance.preview(session, row, changes, trial)
    source.options = {"mask_columns": ["amount"]}
    assert not await maintenance.options(session, row)
    source.options = {"mask_columns": ["eligible"]}
    assert "population" not in await maintenance.options(session, row)
    with pytest.raises(MetricInvalid):
        await maintenance.preview(session, row, changes, trial)
    source.options = {"rls_policies": [{"table": "facts", "column": "visitor", "allow_values": ["m1"],
                                       "enforce_all": True}]}
    await session.commit()
    with _acting("editor", "builder"):
        choices = await maintenance.options(session, row)
        assert choices["population"][0]["label"] == "当前权限范围内的全部记录"
        review = await maintenance.preview(session, row, changes, trial)
        assert review["previous_value"] == review["new_value"] == 53


async def test_row_count_only_allows_population_without_guessing_a_subject(iso_env):
    session, _, _ = iso_env
    row, _ = await prepare(iso_env, ("support", "收到工单数", "件", "COUNT(*)", ""), date_column="")
    assert set(await maintenance.options(session, row)) == {"population"}
    with pytest.raises(MetricInvalid, match="全量"):
        await maintenance.preview(session, row, {"population": "valid"}, {"expected_value": 3, "date_from": DAY})
    review = await maintenance.preview(session, row, {"population": "valid"}, {"expected_value": 3})
    assert (review["previous_value"], review["new_value"]) == (4, 3)


async def test_an_approval_becomes_stale_if_a_watch_starts_using_the_metric(iso_env):
    from tests.test_plan_worker import watch

    session, client, _ = iso_env
    row, _ = await prepare(iso_env)
    changes = {"population": "valid"}
    trial = dict(date_from=DAY, date_to=DAY, expected_value="53")
    first = await maintenance.preview(session, row, changes, trial)
    await watch(client, row.key)
    with pytest.raises(MetricConflict, match="使用情况"):
        await maintenance.apply(session, row, changes, {**trial, "review_id": first["review_id"]}, actor="owner")
    revised = await maintenance.preview(session, row, changes, trial)
    assert revised["review_id"] != first["review_id"]
    assert revised["change_impact"]["watches"] == 1
    await maintenance.apply(session, row, changes, {**trial, "review_id": revised["review_id"]}, actor="owner")
    await session.rollback()
    await session.refresh(row)
    assert row.version == 1 and not row.filter_sql


async def test_restore_context_detects_changes_to_the_meaning_of_valid_even_after_removing_filter(iso_env):
    session, _, _ = iso_env
    row, source = await prepare(iso_env, RESPONSE)
    digest = await maintenance.rule_context(session, row)
    changes = {"population": "all"}
    trial = dict(date_from=DAY, date_to=DAY, expected_value="853")
    review = await maintenance.preview(session, row, changes, trial)
    await maintenance.apply(session, row, changes, {**trial, "review_id": review["review_id"]}, actor="editor")
    await session.commit()
    assert digest == await maintenance.rule_context(session, row)
    note = catalog.make_item("eligible = 0", "human", "confirmed")
    await catalog.write_entry(session, source.id, "facts", {"valid_filter": note}, if_version=1, actor="owner")
    assert "population" in await maintenance.options(session, row)
    revised = await maintenance.rule_context(session, row)
    assert revised != digest
    source.options = {"mask_columns": ["eligible"]}
    assert await maintenance.rule_context(session, row) != revised


async def test_approval_does_not_make_an_invalid_condition_or_numeric_subject_safe(iso_env):
    session, _, _ = iso_env
    row, source = await prepare(iso_env)
    for version, predicate in enumerate(("1 = 1", "missing_flag = 1", "SUM(amount) > 0", "eligible"), 1):
        note = catalog.make_item(predicate, "human", "confirmed")
        await catalog.write_entry(session, source.id, "facts", {"valid_filter": note},
                                  if_version=version, actor="editor")
        assert "population" not in await maintenance.options(session, row)
    row.sql_expression = "SUM(visitor)"
    assert not await maintenance.options(session, row)
