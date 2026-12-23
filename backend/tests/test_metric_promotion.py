"""从已核对的独立指标创建工作流，按业务表单多次换期、选区、核对已发布结果。"""
from __future__ import annotations

from contextlib import closing
import sqlite3
import uuid

import pytest
from sqlalchemy import delete, select

from app.apps.forms import input_schema
from app.data.entities import create_entity
from app.data.semantic_interchange import _caliber_sql
from app.data.semantic_metrics import MetricInvalid, create_metric, to_caliber_card_spec, update_metric
from app.db.base import SessionLocal
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_ontology import CanonicalEntity
from app.engine.runner import run_manager
from tests import ledger_samples as S
from tests.publication_samples import publish
from tests.test_ledger_nlchange import _auto_asset, cleanup_own_rows, client, engine_up  # noqa: F401


@pytest.fixture
async def sales_source(engine_up, tmp_path):
    with closing(sqlite3.connect(tmp_path / "querycore.db")) as db, db:
        db.execute("CREATE TABLE activity (at_time TEXT, area TEXT, paid INTEGER, party TEXT, valid INTEGER)")
        db.executemany("INSERT INTO activity VALUES (?, ?, ?, ?, ?)", [
            ("2026-08-31 23:59:59", "华东", 500, "other", 1),
            ("2026-09-01", "华东", 20, "a", 1),
            ("2026-09-30 23:59:59.999", "华东", 15, "a", 1),
            ("2026-09-11", "华东", 800, "b", 0),
            ("2026-09-21", "华西", 60, "b", 1),
            ("2026-10-01 00:00:00", "华东", 77, "c", 1),
        ])
    async with SessionLocal() as session:
        sid = await session.scalar(select(DataSource.id).where(DataSource.name == S.CURRENT["source"]))
    try:
        yield sid
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(SemanticMetric).where(SemanticMetric.source_id == sid))
            await session.commit()


@pytest.mark.parametrize("name,unit,expr,expected", [
    ("实收金额", "元", "SUM(paid)", [35, 60, 95, 77]),
    ("已解决工单数", "件", "COUNT(*)", [2, 1, 3, 1]),
    ("活跃会员数", "人", "COUNT(DISTINCT party)", [1, 1, 2, 1]),
])
async def test_promoted_card_answers_period_and_region_changes(client, sales_source, name, unit, expr, expected):
    key = "value_" + uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        row, _ = await create_metric(session, dict(
            key=key, name=name, unit=unit, source_id=sales_source, table_name="activity", sql_expression=expr,
            date_column="at_time", filter_sql="valid = 1",
            dimensions=[dict(key="region", label="区域", column="area")]))
        await session.commit()
        metric_id = row.id
    response = await client.post(f"/api/semantic-metrics/{metric_id}/promote-caliber")
    assert response.status_code == 200, response.text
    draft = response.json()["caliber_draft"]
    form = input_schema(draft["entry_fields"])
    assert form["required"] == ["date_from", "date_to"]
    assert form["properties"]["date_to"]["format"] == "date"
    assert form["properties"]["region"]["title"] == "区域"
    asset = await _auto_asset(graph=draft["graph_draft"])
    await publish(client, asset)
    results, previews = [], []
    for first, last, region in [
        ("2026-09-01", "2026-09-30", "华东"), ("2026-09-01", "2026-09-30", "华西"),
        ("2026-09-01", "2026-09-30", None), ("2026-10-01", "2026-10-01", "华东"),
    ]:
        inputs = {"date_from": first, "date_to": last}
        if region:
            inputs["region"] = region
        preview = await client.post("/api/semantic-metrics/preview", json={
            "metric_id": metric_id, "date_from": first, "date_to": last, "filters": {"region": region} if region else {},
        })
        assert preview.status_code == 200, preview.text
        previews.append(preview.json()["rows"][0][0])
        res = await client.post("/api/ledger/querycore", json={
            "workflow_id": asset["workflow_id"], "card_id": "caliber", "metric_ids": [key], "inputs": inputs})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"], body
        item, = body["metrics"]
        assert item["id"] == key and item["unit"] == unit
        results.append(item["value"])
    assert results == expected
    assert previews == expected


async def test_promoted_template_preserves_origin_aliases_and_business_codes(client, sales_source):
    key = "value_" + uuid.uuid4().hex[:8]
    entity_key = "district_" + uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        await create_entity(session, dict(key=entity_key, label="地区", members=[
            dict(value="east", label="东区", aliases=["东部区域"], source_codes={S.CURRENT["source"]: "华东"}),
        ], bindings=[dict(source_name=S.CURRENT["source"], table_name="activity", column_name="area")]))
        row, _ = await create_metric(session, dict(
            key=key, name="成交人数", unit="人", source_id=sales_source, calc_mode="sql_template",
            sql_template="SELECT {{select_dims}} COUNT(DISTINCT a.party) AS " + key
                         + " FROM activity a {{where}} {{group_by}}",
            date_column="a.at_time", filter_sql="a.valid = 1 OR a.valid = 2",
            dimensions=[dict(key="region", column="a.area", label="地区", entity_key=entity_key)]))
        row, _ = await update_metric(session, row.id, {"aliases": ["成交客户数"], "expected_version": 1})
        await session.commit()
        metric_id = row.id
    try:
        response = await client.post(f"/api/semantic-metrics/{metric_id}/promote-caliber")
        assert response.status_code == 200, response.text
        draft = response.json()["caliber_draft"]
        graph = draft["graph_draft"]
        card = next(n["data"]["config"] for n in graph["nodes"] if n["id"] == "caliber")
        assert card["caliber_version"] == "v2"
        assert card["metrics"][0]["synonyms"] == ["成交客户数"]
        assert card["semantic_metric_source"] == {
            "id": metric_id, "key": key, "version": 2, "source_id": sales_source,
            "date_bounds": "inclusive", "date_from": "date_from", "date_to": "date_to",
        }
        assert response.json()["caliber_spec"]["semantic_metric_source"] == card["semantic_metric_source"]
        # 执行完整的四节点图，确认用户最终收到的数值也来自该口径。
        started = await run_manager.start(graph=graph, input_payload={
            "date_from": "2026-09-01", "date_to": "2026-09-30", "region": "东部区域",
        })
        run = await S.wait(started.id)
        assert run.status == "succeeded", run.error
        assert int(run.output[key]) == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(CanonicalEntity).where(CanonicalEntity.key == entity_key))
            await session.commit()


@pytest.mark.parametrize("template,extra,reason", [
    ("SELECT SUM(paid) AS {key} FROM activity", {"date_column": "at_time"}, "筛选"),
    ("SELECT SUM(paid) AS {key} FROM activity", {"filter_sql": "valid = 1"}, "筛选"),
    ("SELECT paid AS {key} FROM activity", {}, "单行"),
    ("SELECT COUNT(*) AS cnt FROM activity", {}, "同名列"),
    ("SELECT COUNT(*) AS {key} FROM activity LIMIT 1", {}, "LIMIT"),
    ("SELECT COUNT(*) AS {key} FROM activity", {"status": "disabled"}, "启用"),
])
async def test_promotion_refuses_to_drop_filter_or_disguise_a_detail_row(client, sales_source, template, extra, reason):
    key = "value_" + uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        row, _ = await create_metric(session, dict(
            key=key, name="业务数", source_id=sales_source, calc_mode="sql_template",
            sql_template=template.format(key=key), **extra))
        await session.commit()
        metric_id = row.id
    response = await client.post(f"/api/semantic-metrics/{metric_id}/promote-caliber")
    assert response.status_code == 422, response.text
    assert reason in response.text and "caliber_draft" not in response.json()


async def test_period_average_counts_calendar_days_including_days_without_activity(client, sales_source):
    key = "daily_" + uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        row, _ = await create_metric(session, dict(
            key=key, name="日均支付金额", source_id=sales_source, calc_mode="sql_template",
            sql_template="SELECT {{select_dims}} SUM(paid) * 1.0 / {{period_days}} AS " + key
                         + " FROM activity WHERE {{date_from}} <= {{date_to}} {{and_where}} {{group_by}}",
            date_column="at_time", filter_sql="valid = 1"))
        await session.commit()
        metric_id = row.id
    response = await client.post(f"/api/semantic-metrics/{metric_id}/promote-caliber")
    assert response.status_code == 200, response.text
    graph = response.json()["caliber_draft"]["graph_draft"]
    for end, average in [("2026-09-10", 2.0), ("2026-09-30", 95 / 30)]:
        started = await run_manager.start(graph=graph, input_payload={"date_from": "2026-09-01", "date_to": end})
        run = await S.wait(started.id)
        assert run.status == "succeeded", run.error
        assert float(run.output[key]) == pytest.approx(average)


@pytest.mark.parametrize("kind", ["sqlite", "postgresql", "mysql", "starrocks", "oracle"])
def test_card_dialects_keep_input_slots_and_exclude_contribution_only_filters(kind):
    source = DataSource(name="analytics", kind=kind, database="test")
    spec = to_caliber_card_spec(dict(key="paid_total", name="已付金额", table_name="activity",
                                     date_column="at_time", sql_expression="SUM(paid)",
                                     dimensions=[dict(key="person", column="party", contribution_only=True),
                                                 dict(key="region", column="area")]))
    sql = _caliber_sql(source, spec, [])
    assert [f["name"] for f in spec["entry_fields"]] == ["date_from", "date_to", "region"]
    assert "input.date_from" in sql and "input.date_to" in sql and "input.region" in sql
    assert "input.person" not in sql
    with pytest.raises(MetricInvalid, match="重名"):
        to_caliber_card_spec({**spec, "dimensions": [dict(key="date_to", column="area")]})


@pytest.mark.parametrize("name,expr,expected", [
    ("门店实收金额", "SUM(paid)", 95),
    ("已办结工单", "COUNT(*)", 3),
    ("活跃订阅人数", "COUNT(DISTINCT party)", 2),
])
async def test_ask_for_a_month_after_publication_uses_the_inclusive_form(client, sales_source, name, expr, expected):
    from tests.test_chat_clarification import _ask, _assert_asked
    from app.db.models import Run

    key = "measure_" + uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        row, _ = await create_metric(session, dict(
            key=key, name=name, source_id=sales_source, table_name="activity", sql_expression=expr,
            date_column="at_time", filter_sql="valid = 1",
            dimensions=[dict(key="region", label="区域", column="area")]))
        await session.commit()
    draft = (await client.post(f"/api/semantic-metrics/{row.id}/promote-caliber")).json()["caliber_draft"]
    asset = await _auto_asset(graph=draft["graph_draft"])
    await publish(client, asset)
    cid = (await client.post("/api/conversations", json={"kind": "chat", "title": name})).json()["id"]
    first = await _ask(client, cid, [sales_source], f"2026年9月{name}是多少？")
    await _assert_asked(first)
    answer = await _ask(client, cid, [sales_source], "第一个")
    assert answer["run_id"], answer["answer"]
    async with SessionLocal() as session:
        run = await session.get(Run, answer["run_id"])
        assert run.origin["service"] == "querycore"
        assert run.input["date_from"] == "2026-09-01" and run.input["date_to"] == "2026-09-30"
        assert str(expected) in answer["answer"]
