"""For metrics without a date, never invent a day or drop a requested date."""
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import job
from app.core.artifact_store import load
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models import Artifact
from app.providers import mock_model
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_turns import _conversation
from tests.test_ledger_nlchange import cleanup_own_rows, client, engine_up  # noqa: F401
from tests.test_metric_promotion import sales_source  # noqa: F401


@pytest.mark.parametrize("question", ["在册会员数是多少？", "在册会员数", "昨天在册会员数是多少？", "按月看在册会员数"])
async def test_member_register_without_a_date(client, sales_source, question, monkeypatch):
    async with SessionLocal() as session:
        metric, _ = await create_metric(session, dict(
            key="members_" + uuid4().hex[:8], name="在册会员数", source_id=sales_source,
            table_name="activity", sql_expression="COUNT(DISTINCT party)", unit="人"))
        await session.commit()

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="已核对")
        return AIMessage(content="", tool_calls=[dict(name="metric_query", id="q", args={
            "metric": metric.key, "date_from": "2026-09-30", "date_to": "2026-09-30"})])

    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    cid = await _conversation(client)
    index = await client.post("/api/chat/definitions", json={"datasource_ids": [sales_source]})
    item = next(item for item in index.json()["items"] if item["name"] == "在册会员数")
    response = await client.post("/api/chat/turns", json={
        "conversation_id": cid, "question": question, "depth": "fast",
        "datasource_ids": [sales_source], "definition_ref": item["ref"]})
    assert response.status_code == 202, response.text
    tid = response.json()["turn_id"]
    await job.manager.wait(tid, timeout=30)
    turn = (await client.get(f"/api/chat/turns/{tid}")).json()["turn"]
    assert turn["status"] == "done", turn["error"]
    if question.startswith(("昨天", "按月")):
        await _assert_asked(turn)
        assert "日期" in turn["answer"]
        return
    scope = turn["meta"]["questionScope"]
    assert not scope.get("start") and not scope.get("end")
    assert scope["metric_name"] == "在册会员数" and "4 人" in turn["answer"]
    assert "未限定日期" in turn["answer"] and "None" not in turn["answer"]
    async with SessionLocal() as session:
        aid, = (await session.scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))).all()
    snap = load(aid)
    # other, a, b and c span three months. The date proposed by the model would return only a.
    assert snap["rows"] == [[4]] and "2026-09-30" not in str(snap)
