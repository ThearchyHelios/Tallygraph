"""Different authorized definitions can share a name. No lookup until the user picks one."""
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import job
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models import Run
from app.db.models_metrics import SemanticMetric
from app.providers import mock_model
from tests import ledger_samples as S
from tests.publication_samples import add_version, publish
from tests.test_chat_clarification import _ask, _assert_asked
from tests.test_ledger_nlchange import _auto_asset, cleanup_own_rows, client, engine_up  # noqa: F401
from tests.test_metric_promotion import sales_source  # noqa: F401


def statement(name, formula, tool, *, table="activity", column="at_time", alias=None):
    return S.chain(
        S.node("start", "input", fields=[{"name": k, "type": "string", "required": True}
                                         for k in ("start", "end")]),
        S.node("fetch", "tool", tool=tool, args={
            "sql": f"SELECT {formula} AS figure FROM {table} WHERE {column} >= '{{{{ input.start }}}}' "
                   f"AND {column} < '{{{{ input.end }}}}'"}),
        S.node("card", "metrics", caliber="全量月报", metrics=[{
            "id": "actual", "name": name, "expression": "cell(nodes.fetch, 0, 'figure')",
            "contract": {"shape": "scalar"}, "semantic": {
                "version": 1, "enabled": True, "aliases": [alias] if alias else [],
                "grain": "按业务日或自然月", "aggregation": "含撤销记录",
                "time": {"start": "start", "end": "end", "timezone": "Asia/Shanghai",
                         "basis": "calendar_day", "periods": ["day", "month"], "description": "按记账日"}}}]),
        S.node("out", "output", fields=[{"name": name, "value": "{{ nodes.card.text }}"}]))


async def prepare(client, sid, name, expr, *, alias=None):
    asset = await _auto_asset(graph=statement(name, expr, S.tool(), alias=alias))
    await publish(client, asset)
    async with SessionLocal() as db:
        metric, _ = await create_metric(db, dict(
            key="activity_" + uuid4().hex[:8], name=name, source_id=sid, table_name="activity",
            date_column="at_time", sql_expression=expr, filter_sql="valid = 1", aliases=[alias] if alias else []))
        await db.commit()
    cid = (await client.post("/api/conversations", json={"kind": "chat", "title": name})).json()["id"]
    return cid, asset, metric


@pytest.mark.parametrize("name,expr,issued,daily", [
    ("实收金额", "SUM(paid)", 895, 95),
    ("已解决工单数", "COUNT(*)", 4, 3),
    ("活跃会员数", "COUNT(DISTINCT party)", 2, 2),
])
@pytest.mark.parametrize("pick", [1, 2])
async def test_shared_name_needs_explicit_choice(client, sales_source, monkeypatch, name, expr, issued, daily, pick):
    cid, _, metric = await prepare(client, sales_source, name, expr)

    def decide(self, messages):
        assert pick == 2
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="已核对")
        return AIMessage(content="", tool_calls=[dict(name="metric_query", id="q", args={"metric": metric.key})])

    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    first = await _ask(client, cid, [sales_source], f"2026年9月{name}是多少？")
    await _assert_asked(first)
    options = first["meta"]["asked"]["options"]
    assert len(options) == 2 and "全量月报" in options[0] and "独立指标" in options[1]
    answer = await _ask(client, cid, [sales_source], options[0] if pick == 1 else "第二个")
    assert answer["run_id"], answer["answer"]
    async with SessionLocal() as db:
        run = await db.get(Run, answer["run_id"])
        if pick == 1:
            assert run.origin["service"] == "querycore" and str(issued) in answer["answer"]
            assert run.input == {"start": "2026-09-01", "end": "2026-10-01"}
        else:
            scope = answer["meta"]["questionScope"]
            assert scope["metric_name"] == name and scope["start"] == "2026-09-01" and scope["end"] == "2026-09-30"
            assert str(daily) in answer["answer"]


@pytest.mark.parametrize("pick", ["第一个", "第二个"])
async def test_shared_alias_revalidates_version_before_execution(client, sales_source, pick):
    cid, asset, metric = await prepare(client, sales_source, "签收件数", "COUNT(*)", alias="到货量")
    first = await _ask(client, cid, [sales_source], "2026年9月到货量是多少？")
    await _assert_asked(first)
    assert len(first["meta"]["asked"]["options"]) == 2
    if pick == "第一个":
        new = await add_version(asset, asset["graph"], version=2)
        await publish(client, new)
    else:
        async with SessionLocal() as db:
            row = await db.scalar(select(SemanticMetric).where(SemanticMetric.id == metric.id))
            row.version += 1
            await db.commit()
    stale = await _ask(client, cid, [sales_source], pick)
    await _assert_asked(stale)
    assert not stale["meta"]["asked"]["options"]


async def test_missing_grant_does_not_expose_an_alternative_or_offer_exploration(client, sales_source):
    from app.ledger.nlchange import ROUTE_NOT_PERMITTED
    from tests.test_ledger_nlchange import _acting, _ops, runs_total

    await prepare(client, sales_source, "净回款", "SUM(paid)")
    before = await runs_total()
    with _acting("plain"):
        reply, = await _ops("2026年9月净回款是多少？")
    assert reply["op"] == "error" and reply["code"] == ROUTE_NOT_PERMITTED
    assert "全量月报" not in str(reply) and "独立指标" not in str(reply)
    assert await runs_total() == before


async def test_undecided_reply_does_not_execute_last_remaining_option(client, sales_source):
    cid, _, metric = await prepare(client, sales_source, "签收总量", "COUNT(*)")
    first = await _ask(client, cid, [sales_source], "2026年9月签收总量是多少？")
    await _assert_asked(first)
    again = await _ask(client, cid, [sales_source], "随便")
    await _assert_asked(again)
    assert again["meta"]["asked"]["options"] == first["meta"]["asked"]["options"]
    async with SessionLocal() as db:
        row = await db.get(SemanticMetric, metric.id)
        row.status = "disabled"
        await db.commit()
    stale = await _ask(client, cid, [sales_source], "不确定")
    await _assert_asked(stale)
    assert not stale["meta"]["asked"]["options"]


async def test_published_choice_uses_the_day_of_the_original_request(client, sales_source, monkeypatch):
    from datetime import datetime
    import time
    from types import SimpleNamespace

    cid, _, _ = await prepare(client, sales_source, "当日收款", "SUM(paid)")
    anchor = datetime.fromisoformat("2026-09-30T15:59:00Z").timestamp()
    monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: anchor, monotonic=time.monotonic))
    first = await _ask(client, cid, [sales_source], "今天当日收款是多少？")
    await _assert_asked(first)
    anchor += 120
    answer = await _ask(client, cid, [sales_source], "第一个")
    assert answer["run_id"], answer["answer"]
    async with SessionLocal() as db:
        run = await db.get(Run, answer["run_id"])
        assert run.input == {"start": "2026-09-30", "end": "2026-10-01"}
        assert "15" in answer["answer"]
