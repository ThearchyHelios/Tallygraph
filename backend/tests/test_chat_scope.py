"""问数必须把用户确定的日期与粒度带到实际工具和最终证据。"""
from datetime import date, datetime, timezone
from types import SimpleNamespace

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import job, meaning
from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models import Artifact, ConversationTurn, Run
from app.providers import mock_model
from tests.fixtures.sources import drop_source
from tests.test_direct_ask_and_metrics import _create_park_fixture, _engine_lifecycle, client  # noqa: F401


def test_request_received_after_local_midnight_stays_in_its_business_week():
    anchor = datetime(2026, 11, 15, 16, 0, tzinfo=timezone.utc)
    day = meaning.business_day(int(anchor.timestamp() * 1000))
    assert day == date(2026, 11, 16)
    assert meaning.bounds(meaning.question_period("上周订单合计", day)) == {
        "grain": "total", "start": "2026-11-09", "end": "2026-11-15",
    }
    assert not meaning.bounds(meaning.question_period("上周订单同比减少了多少？", day))


def test_date_is_checked_against_the_referenced_catalog_table():
    from app.data.catalog import make_item

    scope = dict(start="2026-11-09", end="2026-11-15", grain="total")
    source = SimpleNamespace(kind="sqlite")
    entries = {t: SimpleNamespace(notes={"business_date": make_item({"column": c}, "human")})
               for t, c in [("projects", "sent_at"), ("books", "biz_day")]}
    sql = "select sum(qty) from books where {} >= '2026-11-09' and {} < '2026-11-16'"
    assert meaning.sql_mismatch(sql.format("sent_at", "sent_at"), source, entries, scope)
    assert meaning.sql_mismatch(sql.format("biz_day", "biz_day"), source, entries, scope) == ""


@pytest.mark.parametrize("phrase,grain,expected", [
    ("一共多少", "total", [[4400]]),
    ("每天分别是多少", "day", [["2026-11-09", 2000], ["2026-11-10", 2400]]),
    ("每小时分别是多少", "hour", [["2026-11-09 09:00", 2000],
                               ["2026-11-10 10:00", 1500], ["2026-11-10 23:00", 900]]),
])
async def test_wrong_model_arguments_and_prose_cannot_override_a_confirmed_window(
    client, tmp_path, monkeypatch, phrase, grain, expected,
):
    fx = await _create_park_fixture(tmp_path)
    try:
        if grain == "hour":
            import sqlite3
            from contextlib import closing

            path, = tmp_path.glob("park_demo_*.db")
            with closing(sqlite3.connect(path)) as db, db:
                db.executemany("UPDATE park_traffic_daily SET stat_date = stat_date || ? WHERE id = ?",
                               [(stamp, n) for n, stamp in enumerate(
                                   [" 09:01:00", " 09:59:59", " 10:00:00", " 23:59:59", " 10:03:32"], 1)])
        metric = await client.post("/api/semantic-metrics", json={
            "key": "valid_visits", "name": "有效到访量", "source_id": fx["id"], "unit": "人次",
            "table_name": "park_traffic_daily", "sql_expression": "SUM(net_visitors)",
            "date_column": "stat_date", "filter_sql": "status = 1",
        })
        assert metric.is_success, metric.text

        def decide(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="上月按年合计 9999，另有 3 笔尚未入账。")
            return AIMessage(content="", tool_calls=[dict(name="metric_query", id="wrong-date",
                args=dict(metric="wrong_metric", limit=1, date_from="2026-01-01", date_to="2026-01-31",
                          group_by_date=grain == "total", time_grain="month"))])

        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
        conv = (await client.post("/api/conversations", json={"kind": "chat", "title": "复核客流"})).json()
        req = dict(conversation_id=conv["id"], datasource_ids=[fx["id"]], depth="fast",
                   question="2026年11月9日至10日有效到访量" + phrase + "？")
        tid = (await client.post("/api/chat/turns", json=req)).json()["turn_id"]
        await job.manager.wait(tid, timeout=30)
        async with SessionLocal() as session:
            turn = await session.get(ConversationTurn, tid)
            assert turn.status == "done", turn.error
            run = await session.get(Run, turn.run_id)
            assert run.status == "succeeded"
            scope = dict(start="2026-11-09", end="2026-11-10", grain=grain)
            public = {**scope, "metric_version": 1, "metric_name": "有效到访量", "unit": "人次"}
            assert turn.meta["questionScope"] == public
            assert run.options[meaning.OPTION] == {
                **public, "metric_id": metric.json()["metric"]["id"], "metric_key": "valid_visits",
            }
            shot, = (await session.scalars(select(Artifact).where(
                Artifact.run_id == turn.run_id, Artifact.kind == "query_snapshot"))).all()
            actual = load(shot.id)
            assert actual["rows"] == expected
            if grain == "hour":
                assert all(row[0] in turn.answer for row in expected)
                assert "23:00" in turn.answer
            assert actual[meaning.OPTION]["metric_id"] == metric.json()["metric"]["id"]
            assert "2026-11-11" in actual["sql"]
            assert "上月" not in turn.answer and "9999" not in turn.answer
            assert turn.meta["evidence"] and all(str(row[-1]) in turn.answer.replace(",", "") for row in expected)
            assert (await client.get(f"/api/runs/{turn.run_id}/verify")).json()["ok"]
    finally:
        await drop_source(fx["id"])


async def test_missing_sql_bounds_never_create_evidence_or_publish_the_model_guess(client, tmp_path, monkeypatch):
    fx = await _create_park_fixture(tmp_path)
    try:
        def decide(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="按我的经验合计 98765 人次。")
            return AIMessage(content="", tool_calls=[dict(name="db_query__" + fx["name"], id="unbounded",
                args=dict(sql="SELECT SUM(net_visitors) AS n FROM park_traffic_daily WHERE status = 1"))])

        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
        conv = (await client.post("/api/conversations", json={"kind": "chat", "title": "复核取数范围"})).json()
        req = dict(conversation_id=conv["id"], datasource_ids=[fx["id"]], depth="fast", question="上周客流总计多少？")
        tid = (await client.post("/api/chat/turns", json=req)).json()["turn_id"]
        await job.manager.wait(tid, timeout=30)
        async with SessionLocal() as session:
            turn = await session.get(ConversationTurn, tid)
            assert turn.run_id and "没有取得" in turn.answer and "98765" not in turn.answer
            assert not turn.meta.get("queries")
            assert not await session.scalar(select(Artifact.id).where(
                Artifact.run_id == turn.run_id, Artifact.kind == "query_snapshot"))
    finally:
        await drop_source(fx["id"])


def test_metric_aliases_respect_nested_names_and_complete_ascii_tokens():
    from app.chat.metric_choice import mentions, unrequested_filter

    net = SimpleNamespace(id="net", name="净收入", key="net", aliases=["收入", "ARPU"])
    gross = SimpleNamespace(id="gross", name="含税收入", key="gross", aliases=["收入"])
    rows = [gross, net]
    assert mentions("上月收入多少？", rows) == rows
    assert mentions("净收入一共多少", rows) == [net]
    assert mentions("ARPU的值", rows) == [net]
    assert not mentions("internet不是ARPU_new", rows)
    assert not mentions("含税收入和净收入", rows)
    assert unrequested_filter({"city": "杭州"}, "上月收入一共多少？")
    assert unrequested_filter({"area": "W1"}, "W11 收入")
    assert not unrequested_filter({"city": ["杭州", "苏州"]}, "杭州和苏州的收入")


async def test_hidden_metrics_and_outdated_revisions_cannot_be_selected(client, tmp_path, monkeypatch):
    from app.chat import metric_choice
    from app.api import deps
    from app.db.models_metrics import SemanticMetric

    fx = await _create_park_fixture(tmp_path)
    try:
        for key, name in [("opted", "受邀参与人数"), ("joined", "已到场人数")]:
            response = await client.post("/api/semantic-metrics", json={
                "key": key, "name": name, "aliases": ["参与人数"], "source_id": fx["id"], "unit": "人",
                "table_name": "park_traffic_daily", "sql_expression": "SUM(net_visitors)",
                "date_column": "stat_date",
            })
            assert response.status_code == 201
        async with SessionLocal() as session:
            rows = (await session.scalars(select(SemanticMetric).where(SemanticMetric.source_id == fx['id']))).all()
            choice = await metric_choice.choose(session, "参与人数", [])
            assert set(choice.options) == {r.name for r in rows}
            assert choice.metric is None and len(choice.candidates) == 2
            row = rows[0]
            key = (row.id, row.version)
            assert (await metric_choice.choose(session, "参与人数", [], selected=key)).metric == row
            assert (await metric_choice.choose(session, "参与人数", ["other"], selected=key)).metric is None
            assert (await metric_choice.choose(session, "参与人数", [], selected=(row.id, 42))).metric is None

            async def denied(*args):
                return set()

            monkeypatch.setattr(deps, "restricted", lambda: True)
            monkeypatch.setattr(metric_choice, "authorized_metric_source_ids", denied)
            for selected in [None, key]:
                result = await metric_choice.choose(session, "参与人数", [], selected=selected)
                assert result.question == metric_choice.UNAVAILABLE and not result.options and not result.metric
    finally:
        await drop_source(fx["id"])


async def test_metric_template_must_apply_the_window_and_cannot_truncate_a_series(client, tmp_path):
    from app.tools.metrics import run_metric_query
    from app.tools.registry import ToolContext

    fx = await _create_park_fixture(tmp_path)
    try:
        reply = await client.post("/api/semantic-metrics", json={
            "key": "visits", "name": "参与人次", "source_id": fx["id"], "unit": "人次",
            "table_name": "park_traffic_daily", "date_column": "stat_date",
            "calc_mode": "sql_template", "sql_expression": "SUM(net_visitors)",
            "sql_template": "SELECT {{select_dims}} SUM(net_visitors) AS visits FROM park_traffic_daily {{group_by}}",
        })
        assert reply.is_success, reply.text
        scope = dict(start="2026-11-09", end="2026-11-10", grain="total")
        ctx = ToolContext(run_options={meaning.OPTION: scope})
        assert "无法验证指标模板" in await run_metric_query(ctx, "visits")
        scope.update(start="2025-01-01", grain="hour")
        assert "时间分组过多" in await run_metric_query(ctx, "visits", limit=1)
    finally:
        await drop_source(fx["id"])


async def test_text_day_is_normalized_before_the_approval_policy_and_sealed_unchanged(client, tmp_path, monkeypatch):
    from app.engine.nodes import llm

    fx = await _create_park_fixture(tmp_path)
    tool_name = "db_query__" + fx["name"]
    raw = ("SELECT SUM(net_visitors) AS n FROM park_traffic_daily "
           "WHERE status = 1 AND stat_date = '2026-11-10'")
    seen = []
    policy = llm._policy

    def capture(ctx, tool, args, granted):
        if tool.name == tool_name:
            seen.append(args["sql"])
        return policy(ctx, tool, args, granted)

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="2026-11-10 有效到访总计为 2400 人。")
        return AIMessage(content="", tool_calls=[dict(name=tool_name, id="visits", args=dict(sql=raw))])

    monkeypatch.setattr(llm, "_policy", capture)
    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    try:
        conv = (await client.post("/api/conversations", json={"kind": "chat", "title": "按业务日查到访"})).json()
        req = dict(conversation_id=conv["id"], datasource_ids=[fx["id"]], depth="fast",
                   question="2026年11月10日有效到访一共多少？")
        tid = (await client.post("/api/chat/turns", json=req)).json()["turn_id"]
        await job.manager.wait(tid, timeout=30)
        async with SessionLocal() as session:
            turn = await session.get(ConversationTurn, tid)
            assert turn.meta["queries"] == 1
            shot = load((await session.scalars(select(Artifact.id).where(
                Artifact.run_id == turn.run_id, Artifact.kind == "query_snapshot"))).one())
            assert seen == [raw.replace("stat_date", "SUBSTR(stat_date, 1, 10)")]
            assert shot["sql"] == seen[0] and shot["rows"] == [[2400]]
            assert (await client.get(f"/api/runs/{turn.run_id}/verify")).json()["ok"]
    finally:
        await drop_source(fx["id"])
