"""Different authorized definitions can share a name. No lookup until the user picks one."""
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import delete, select

from app.chat import job
from app.core.artifact_store import load
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models import Artifact, ConversationTurn, Run
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from app.providers import mock_model
from tests import ledger_samples as S
from tests.publication_samples import add_version, publish
from tests.test_chat_clarification import _ask, _assert_asked
from tests.test_chat_turns import _conversation, people  # noqa: F401
from tests.test_ledger_nlchange import _auto_asset, cleanup_own_rows, client, engine_up  # noqa: F401
from tests.test_ledger_nlchange import _grant_app, _no_internals, runs_total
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
    before = await runs_total()
    response = await client.get(f"/api/chat/turns/{first['id']}/definitions")
    assert response.status_code == 409 and "items" not in response.json()
    stale = await _ask(client, cid, [sales_source], pick)
    await _assert_asked(stale)
    assert not stale["meta"]["asked"]["options"]
    assert await runs_total() == before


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


async def definitions(client, first):
    url = f"/api/chat/turns/{first['id']}/definitions"
    response = await client.get(url)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    items = response.json()["items"]
    assert [item["option"] for item in items] == first["meta"]["asked"]["options"]
    assert len(items) == len({item["ref"] for item in items}) == 2
    return items


async def click(client, cid, scope, first, index):
    return await client.post("/api/chat/turns", json={
        "conversation_id": cid, "choice_turn": first["id"], "datasource_ids": scope, "depth": "fast",
        "question": first["meta"]["asked"]["options"][index],
    })


async def test_comparison_uses_current_grants_and_server_order_across_reloads(people, sales_source):
    builder, reader, other = people["bob"], people["uma"], people["ula"]
    _, asset, metric = await prepare(builder, sales_source, "实收金额", "SUM(paid)")
    grant = await _grant_app(asset["workflow_id"], 1, who="uma")
    cid = await _conversation(reader)
    first = await _ask(reader, cid, [sales_source], "2026年9月实收金额是多少？")
    await _assert_asked(first)
    before = await runs_total()
    url = f"/api/chat/turns/{first['id']}/definitions"
    items = await definitions(reader, first)
    assert [item["kind"] for item in items] == ["published", "metric"]
    assert items[0]["inclusion"] == "含撤销记录" and items[0]["date_basis"] == "按记账日"
    assert items[1]["calculation"] == "求和" and items[1]["inclusion"] != items[0]["inclusion"]
    _no_internals(items, workflow_id=asset["workflow_id"])
    for private in (sales_source, metric.id, metric.key, "SUM(paid)", "valid = 1", "at_time", "activity"):
        assert private not in str(items)
    tampered = {**first["meta"], "scope": [], "asked": {
        **first["meta"]["asked"], "options": list(reversed(first["meta"]["asked"]["options"]))}}
    patched = await reader.patch(f"/api/conversations/{cid}/turns/{first['id']}", json={"meta": tampered})
    assert patched.is_success, patched.text
    assert await definitions(reader, first) == items
    for response in [await other.get(url), await click(other, cid, [sales_source], first, 0)]:
        assert response.status_code == 403 and "全量月报" not in response.text
    async with SessionLocal() as session:
        await session.execute(delete(AppGrant).where(AppGrant.app_id == grant))
        await session.commit()
    revoked = await reader.get(url)
    assert revoked.status_code == 409 and "含撤销记录" not in revoked.text
    refused = await click(reader, cid, [sales_source], first, 0)
    if refused.status_code == 202:
        tid = refused.json()["turn_id"]
        await job.manager.wait(tid, timeout=30)
        turn = (await reader.get(f"/api/chat/turns/{tid}")).json()["turn"]
        assert not turn["run_id"] and not turn["meta"].get("queries")
        assert "含撤销记录" not in turn["answer"]
    else:
        assert refused.status_code in (403, 409)
    assert await runs_total() == before


async def test_choice_requires_same_scope_and_latest_prompt_in_both_tabs(client, sales_source):
    cid, _, _ = await prepare(client, sales_source, "签收件数", "COUNT(*)")
    first = await _ask(client, cid, [sales_source], "2026年9月签收件数是多少？")
    await _assert_asked(first)
    await definitions(client, first)
    before = await runs_total()
    changed = await click(client, cid, [], first, 0)
    assert changed.status_code == 409, changed.text
    assert await runs_total() == before
    current = await _ask(client, cid, [sales_source], "2026年10月签收件数是多少？")
    await _assert_asked(current)
    assert first["meta"]["asked"]["options"] == current["meta"]["asked"]["options"]
    url = f"/api/chat/turns/{first['id']}/definitions"
    assert (await client.get(url)).status_code == 409
    outdated = await click(client, cid, [sales_source], first, 0)
    assert outdated.status_code == 409 and await runs_total() == before
    async with SessionLocal() as session:
        ids = await session.scalars(select(ConversationTurn.id).where(ConversationTurn.conversation_id == cid))
        assert set(ids) == {first["id"], current["id"]}
    await definitions(client, current)


@pytest.mark.parametrize("kind", ["metric", "published"])
@pytest.mark.parametrize("calculation,expected", [("统计记录数", 4), ("去重计数", 2)])
async def test_same_name_and_unit_choices_execute_the_numbered_definition(
    client, sales_source, monkeypatch, kind, calculation, expected,
):
    name = "到访数量"
    for expr in ("COUNT(*)", "COUNT(DISTINCT party)"):
        if kind == "metric":
            async with SessionLocal() as session:
                await create_metric(session, dict(
                    key="visits_" + uuid4().hex[:8], name=name, unit="次", source_id=sales_source,
                    table_name="activity", date_column="at_time", sql_expression=expr))
                await session.commit()
        else:
            graph = statement(name, expr, S.tool())
            card = next(n for n in graph["nodes"] if n["id"] == "card")
            card["data"]["config"]["metrics"][0]["unit"] = "次"
            asset = await _auto_asset(graph=graph)
            await publish(client, asset)

    def decide(self, messages):
        assert kind == "metric"
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="已核对")
        return AIMessage(content="", tool_calls=[dict(name="metric_query", id="q", args={"metric": "ignored"})])

    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    cid = await _conversation(client)
    first = await _ask(client, cid, [sales_source], "2026年9月到访数量合计多少？")
    await _assert_asked(first)
    items = await definitions(client, first)
    for i, item in enumerate(items, 1):
        assert item["kind"] == kind and item["name"] == name and item["unit"] == "次"
        assert item["option"].startswith(f"{i}. ")
    assert {item["calculation"] for item in items} == {"统计记录数", "去重计数"}
    index = next(i for i, item in enumerate(items) if item["calculation"] == calculation)
    selected = await click(client, cid, [sales_source], first, index)
    assert selected.status_code == 202, selected.text
    tid = selected.json()["turn_id"]
    await job.manager.wait(tid, timeout=30)
    turn = (await client.get(f"/api/chat/turns/{tid}")).json()["turn"]
    assert turn["status"] == "done" and turn["run_id"], turn["answer"]
    assert str(expected) in turn["answer"]
    async with SessionLocal() as session:
        shot, = (await session.scalars(select(Artifact.id).where(
            Artifact.run_id == turn["run_id"], Artifact.kind == "query_snapshot"))).all()
    assert load(shot)["rows"] == [[expected]]


async def directory_by_kind(client, sid):
    response = await client.post("/api/chat/definitions", json={"datasource_ids": [sid]})
    assert response.status_code == 200, response.text
    return {item["kind"]: item["ref"] for item in response.json()["items"]}


@pytest.mark.parametrize("labels", [("实收金额", "实收金额！"), ("到账", "到账。"), ("首次转化", "第一项")])
def test_verbatim_choice_precedes_punctuation_and_ordinal_parsing(labels):
    from datetime import date
    from app.chat.clarification import Subject
    from app.chat.period import Period

    candidates = (("first", 1), ("second", 2))
    previous = Subject("问数", Period(), options=labels, candidates=candidates)
    for label, candidate in zip(labels, candidates, strict=True):
        assert previous.amend(label, date(2026, 9, 1)).selected == candidate


@pytest.mark.parametrize("kind,amount", [("published", 895), ("metric", 95)])
async def test_start_from_comparison_respects_exact_definition_and_new_dates(
    client, sales_source, monkeypatch, kind, amount,
):
    cid, asset, metric = await prepare(client, sales_source, "实收金额", "SUM(paid)", alias="到账金额")
    refs = await directory_by_kind(client, sales_source)
    await _assert_asked(await _ask(client, cid, [], "2026年10月实收金额是多少？"))

    def decide(self, messages):
        assert kind == "metric"
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="已核对")
        return AIMessage(content="", tool_calls=[dict(name="metric_query", id="q", args={"metric": metric.key})])

    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    question = "2026年9月到账金额是多少？"
    body = dict(conversation_id=cid, datasource_ids=[sales_source], depth="fast", definition_ref=refs[kind],
                question=question)
    response = await client.post("/api/chat/turns", json=body)
    assert response.status_code == 202, response.text
    tid = response.json()["turn_id"]
    await job.manager.wait(tid, timeout=30)
    first = (await client.get(f"/api/chat/turns/{tid}")).json()["turn"]
    assert first["status"] == "done" and first["run_id"], first
    assert (await client.post("/api/chat/turns", json={**body, "retry_of": tid})).status_code == 422
    retried = await _ask(client, cid, [sales_source], question, retry_of=tid)
    assert retried["run_id"] != first["run_id"]
    for turn in [first, retried]:
        chosen = turn["meta"]["chosenDefinition"]
        assert chosen["origin"] == ("workflow" if kind == "published" else "independent")
        assert (chosen["kind"], chosen["edition"], chosen["name"]) == (kind, "1", "实收金额")
        _no_internals(chosen, workflow_id=asset["workflow_id"])
        assert str(amount) in turn["answer"]
        async with SessionLocal() as session:
            snapshot = await session.scalar(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))
        assert snapshot and load(snapshot)["rows"] == [[amount]]


async def test_explicit_definition_cannot_fall_back_to_another_lookup(client, sales_source):
    cid, asset, metric = await prepare(client, sales_source, "退件数", "COUNT(*)")
    refs = await directory_by_kind(client, sales_source)
    async with SessionLocal() as session:
        await create_metric(session, dict(key="returns_" + uuid4().hex[:8], name="当场退件数", source_id=sales_source,
                                          table_name="activity", date_column="at_time", sql_expression="COUNT(*)"))
        await session.commit()
    before = await runs_total()
    for ref in refs.values():
        body = dict(conversation_id=cid, datasource_ids=[sales_source], definition_ref=ref,
                    question="2026年9月退件数是多少？")
        for changes in ({"question": "2026年9月当场退件数是多少？"}, {"question": "退件数和当场退件数"},
                        {"choice_turn": "unrelated"}, {"question": "2026年9月销售额"}):
            assert (await client.post("/api/chat/turns", json={**body, **changes})).status_code == 422
        for changes in ({"datasource_ids": ["unknown"]}, {"definition_ref": "absent"}):
            assert (await client.post("/api/chat/turns", json={**body, **changes})).status_code == 409
    await publish(client, await add_version(asset, asset["graph"], version=2))
    async with SessionLocal() as session:
        (await session.get(SemanticMetric, metric.id)).version += 1
        await session.commit()
    for ref in refs.values():
        assert (await client.post("/api/chat/turns", json={**body, "definition_ref": ref})).status_code == 409
    async with SessionLocal() as session:
        assert not await session.scalar(select(ConversationTurn.id).filter_by(conversation_id=cid))
    assert await runs_total() == before
