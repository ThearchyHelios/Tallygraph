"""普通用户以已发布的业务日期提问，日期必须落实到查询证据。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import sqlite3
import time
from types import SimpleNamespace
import uuid

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import delete, select

from app.chat import job, meaning
from app.core.artifact_store import load
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models import Artifact, ConversationTurn
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot, ModelingWorkspace
from app.engine.runner import run_manager
from app.providers import mock_model
from tests.fixtures.sources import drop_source, sqlite_source
from tests.test_direct_ask_and_metrics import client  # noqa: F401


@pytest.fixture
async def calendar_chat(tmp_path, monkeypatch, client):
    path = tmp_path / "business.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE daily (business_date TEXT, value INT)")
        db.executemany("INSERT INTO daily VALUES (?,?)", [
            ("2026-10-26", 100), ("2026-11-01", 200), ("2026-11-02", 700),
            ("2026-11-08", 300), ("2026-11-09", 400), ("2026-11-10", 500),
        ])
    source = await sqlite_source("calendar_" + uuid.uuid4().hex[:8], path, schema=True)
    workspaces = []
    await run_manager.setup()

    async def publish(name, unit, timezone, cutoff, aliases=()):
        async with SessionLocal() as session:
            # 工作区内尚未发布的新时区不能覆盖已提交的营业日。
            ws = ModelingWorkspace(name=name, source_ids=[source], status="published", active_snapshot_version=1,
                                   last_analysis_summary={"business_settings": {"timezone": "Asia/Shanghai"}})
            session.add(ws)
            await session.flush()
            workspaces.append(ws.id)
            key = "amount_" + uuid.uuid4().hex[:8]
            await create_metric(session, dict(
                key=key, name=name, unit=unit, aliases=list(aliases), source_id=source, owner_workspace_id=ws.id,
                table_name="daily", date_column="business_date", sql_expression="SUM(value)"))
            session.add(ModelingCandidate(
                workspace_id=ws.id, candidate_key=key, target_ref=key, kind="metric", label=name, status="published",
                baseline_payload={"technical": {"source_id": source}}))
            session.add(ModelingPublishSnapshot(
                workspace_id=ws.id, snapshot_version=1, request_id=key, status="committed",
                applied_summary={"effective_business_settings": {
                    "timezone": timezone, "business_day_cutoff_hour": cutoff,
                }}))
            await session.commit()
            return key

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="按查询结果作答。")
        return AIMessage(content="", tool_calls=[dict(name="metric_query", id="wrong-date", args=dict(
            metric="ignored", date_from="2026-11-02", date_to="2026-11-02"))])

    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    conversation = (await client.post("/api/conversations", json={"kind": "chat", "title": "营业日报"})).json()

    async def ask(at, text):
        monkeypatch.setattr(job, "time", SimpleNamespace(
            time=lambda: datetime.fromisoformat(at).timestamp(), monotonic=time.monotonic))
        res = await client.post("/api/chat/turns", json={
            "conversation_id": conversation["id"], "question": text, "depth": "fast", "datasource_ids": [source],
        })
        assert res.is_success, res.text
        tid = res.json()["turn_id"]
        await job.manager.wait(tid, timeout=30)
        async with SessionLocal() as session:
            return await session.get(ConversationTurn, tid)

    try:
        yield publish, ask
    finally:
        await job.shutdown()
        await run_manager.shutdown()
        async with SessionLocal() as session:
            await session.execute(delete(SemanticMetric).where(SemanticMetric.source_id == source))
            await session.execute(delete(ModelingWorkspace).where(ModelingWorkspace.id.in_(workspaces)))
            await session.commit()
        await drop_source(source)


async def check_window(turn, start, end, value):
    assert turn.status == "done" and turn.run_id and turn.meta.get("evidence"), turn.answer
    scope = turn.meta["questionScope"]
    assert (scope["start"], scope["end"]) == (start, end)
    async with SessionLocal() as session:
        shot, = (await session.scalars(select(Artifact.id).where(
            Artifact.run_id == turn.run_id, Artifact.kind == "query_snapshot"))).all()
    assert load(shot)["rows"] == [[value]]
    assert str(value) in turn.answer.replace(",", "")


@pytest.mark.parametrize("metric,unit,zone,cutoff,instant,when,first,last,value", [
    ("实收金额", "元", "America/Los_Angeles", 0, "2026-11-10T01:00Z", "今天", "2026-11-09", "2026-11-09", 400),
    ("办结工单数", "件", "Asia/Shanghai", 6, "2026-11-09T20:30Z", "昨天", "2026-11-08", "2026-11-08", 300),
    ("签收件数", "件", "Europe/Berlin", 4, "2026-11-08T23:30Z", "上周", "2026-10-26", "2026-11-01", 300),
    ("实收金额", "元", "America/Los_Angeles", 0, "2026-11-10T01:00Z", "2026年11月10日", "2026-11-10", "2026-11-10", 500),
])
async def test_chat_uses_published_business_dates(calendar_chat, metric, unit, zone, cutoff, instant, when, first, last, value):
    publish, ask = calendar_chat
    await publish(metric, unit, zone, cutoff)
    turn = await ask(instant, f"{when}{metric}合计多少？")
    await check_window(turn, first, last, value)


async def test_clarification_stays_anchored_to_first_business_day(calendar_chat):
    publish, ask = calendar_chat
    await publish("实收金额", "元", "America/Los_Angeles", 0)
    first = await ask("2026-11-10T01:00Z", "最近实收金额合计多少？")
    assert not first.run_id and "近7天" in first.meta["asked"]["options"]
    answered = await ask("2026-11-12T09:00Z", "近7天")
    await check_window(answered, "2026-11-03", "2026-11-09", 700)


async def test_relative_reply_before_metric_choice_uses_selected_calendar(calendar_chat):
    publish, ask = calendar_chat
    await publish("门店成交金额", "元", "Asia/Shanghai", 0, ["成交额"])
    await publish("海外成交金额", "元", "America/Los_Angeles", 0, ["成交额"])
    dates = await ask("2026-11-10T01:00Z", "最近成交额合计多少？")
    assert not dates.run_id and "近7天" in dates.meta["asked"]["options"]
    choices = await ask("2026-11-10T01:05Z", "近7天")
    assert not choices.run_id and set(choices.meta["asked"]["options"]) == {"门店成交金额", "海外成交金额"}
    answer = await ask("2026-11-10T01:10Z", "海外成交金额")
    await check_window(answer, "2026-11-03", "2026-11-09", 700)


async def test_invalid_published_zone_cannot_silently_run_in_another_zone(calendar_chat):
    publish, ask = calendar_chat
    await publish("实收金额", "元", "Invalid/Unknown", 0)
    turn = await ask("2026-11-10T01:00Z", "昨天实收金额合计多少？")
    assert not turn.run_id and "时区" in turn.meta["asked"]["question"]


def test_explicit_published_time_binding_uses_its_own_zone_and_supported_grain():
    from app.ledger.semantic import TimeBinding, interval

    at = datetime.fromisoformat("2026-11-10T01:00Z")
    binding = TimeBinding(start="first", end="last", timezone="America/Los_Angeles", basis="calendar_day",
                          periods=["day"], description="当地营业日")
    assert interval("今天实收金额", binding, at=at)[0] == ("2026-11-09", "2026-11-10")
    assert interval("2026年11月实收金额", binding, at=at)[0] is None


@pytest.mark.parametrize("at,cutoff,expected", [
    ("2026-03-08T06:59Z", 3, "2026-03-07"), ("2026-03-08T07:00Z", 3, "2026-03-08"),
    ("2026-11-01T05:30Z", 2, "2026-10-31"), ("2026-11-01T06:30Z", 2, "2026-10-31"),
    ("2026-11-01T07:00Z", 2, "2026-11-01"),
])
def test_business_cutoff_is_local_wall_time_through_dst(at, cutoff, expected):
    anchor = int(datetime.fromisoformat(at).timestamp() * 1000)
    assert meaning.business_day(anchor, timezone="America/New_York", cutoff_hour=cutoff).isoformat() == expected
