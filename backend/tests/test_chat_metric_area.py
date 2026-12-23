"""A metric choice must not override or invent a business segment."""
from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import job, metric_choice
from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models import Artifact, ConversationTurn
from app.providers import mock_model
from tests.fixtures.sources import drop_source
from tests.test_direct_ask_and_metrics import _create_park_fixture, _engine_lifecycle, client  # noqa: F401


@pytest.fixture
async def area(client, tmp_path, monkeypatch):
    fx = await _create_park_fixture(tmp_path)
    try:
        for key, title, status in [("visits", "到访量", "enabled"), ("net_visits", "净到访量", "disabled")]:
            result = await client.post("/api/semantic-metrics", json={
                "key": key, "name": title, "source_id": fx["id"], "table_name": "park_traffic_daily",
                "sql_expression": "SUM(net_visitors)", "date_column": "stat_date", "unit": "人次",
                "filter_sql": "status = 1", "status": status,
                "dimensions": [{"key": "area", "label": "区域", "column": "zone_code", "entity_key": fx["entity_key"]}],
            })
            assert result.status_code == 201, result.text

        def decide(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="全园 4400 人次。")
            # No usable selection from the model, including a value for the wrong region.
            return AIMessage(content="", tool_calls=[dict(name="metric_query", id="regions",
                args=dict(metric="visits", filters={"area": "东区一号楼"}))])

        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
        conv = (await client.post("/api/conversations", json={"kind": "chat", "title": "到访"})).json()

        async def ask(question):
            req = dict(conversation_id=conv["id"], datasource_ids=[fx["id"]], depth="fast", question=question)
            tid = (await client.post("/api/chat/turns", json=req)).json()["turn_id"]
            await job.manager.wait(tid, timeout=30)
            async with SessionLocal() as session:
                return await session.get(ConversationTurn, tid)

        yield ask
    finally:
        await drop_source(fx["id"])


@pytest.mark.parametrize("label,value", [("四号楼", 2700), ("西区四号楼", 2700), ("", 4400)])
async def test_confirmed_member_and_scope_override_the_model_filter(area, label, value):
    turn = await area(f"2026年11月9日至10日{label}到访量一共多少？")
    assert turn.status == "done" and turn.meta["queries"] == 1 and turn.meta["evidence"]
    assert str(value) in turn.answer.replace(",", "") and label in turn.answer
    async with SessionLocal() as session:
        shot = load((await session.scalars(select(Artifact.id).where(
            Artifact.run_id == turn.run_id, Artifact.kind == "query_snapshot"))).one())
        assert shot["rows"] == [[value]]
        assert ("Z_WEST_04" in shot["sql"]) == bool(label)
        assert "Z_EAST_01" not in shot["sql"]


@pytest.mark.parametrize("subject", ["净到访量", "不含西区四号楼的到访量", "仅看南区的到访量"])
async def test_unavailable_definition_and_unresolved_filters_cannot_return_a_broader_total(area, subject):
    turn = await area(f"2026年11月9日至10日{subject}合计多少？")
    assert not turn.run_id and turn.meta["asked"] and not turn.meta.get("queries")
    if subject == "净到访量":
        assert turn.answer == metric_choice.UNAVAILABLE


async def test_bare_metric_asks_for_dates_then_keeps_its_definition(area):
    first = await area("到访量")
    assert first.meta["asked"]["options"] and not first.run_id
    second = await area("2026-11-09 至 2026-11-10")
    assert second.meta["questionScope"]["grain"] == "total" and "4,400" in second.answer


async def test_a_named_segment_is_not_dropped_when_the_metric_has_no_dimensions():
    from types import SimpleNamespace

    metric = SimpleNamespace(name="实收金额", key="receipts", aliases=[], dimensions=[])
    for question in ("上周华东实收金额是多少", "只看南区的实收金额总计多少", "上周不含华东的实收金额是多少"):
        filters, issue = await metric_choice.segment(None, question, metric)
        assert issue and not filters
    for question in ("上周实收金额一共多少", "请帮我查上周实收金额合计", "最近七天不含今天的实收金额是多少"):
        assert await metric_choice.segment(None, question, metric) == ({}, "")
