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
])
async def test_wrong_model_arguments_and_prose_cannot_override_a_confirmed_window(
    client, tmp_path, monkeypatch, phrase, grain, expected,
):
    fx = await _create_park_fixture(tmp_path)
    try:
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
                args=dict(metric="valid_visits", date_from="2026-01-01", date_to="2026-01-31",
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
            assert turn.meta["questionScope"] == run.options[meaning.OPTION] == scope
            shot, = (await session.scalars(select(Artifact).where(
                Artifact.run_id == turn.run_id, Artifact.kind == "query_snapshot"))).all()
            actual = load(shot.id)
            assert actual["rows"] == expected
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
