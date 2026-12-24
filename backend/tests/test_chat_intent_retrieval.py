"""A reader can find and confirm older definitions beyond the prompt limit."""
from contextlib import aclosing
from dataclasses import replace
import json
import os

from langchain_core.messages import AIMessage
import pytest
from sqlalchemy import delete, select

from app.api import deps
from app.chat import intent, meaning, object_interpretation
from app.chat.intent_retrieval import retrieve
from app.chat.job import principal_of
from app.core.artifact_store import load
from app.db.models import Artifact, Run, RunEvent
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from app.db.models_ontology import CanonicalEntity
from app.semantics.directory import Entry, directory
from tests.fakes import auth_env
from tests.fixtures.sources import sqlite_source
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_chat_turns import _done
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _metric(source, key, name, **extras):
    return SemanticMetric(source_id=source, key=key, name=name, table_name="facts", date_column="biz_day",
                          sql_expression="COUNT(*)", status="enabled", **extras)


async def _large_directory(session):
    target = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    session.add_all(_metric(target.source_id, f"budget_{i}", f"第{i}区预算使用笔数") for i in range(360))
    await session.commit()
    entries = await directory(session, [target.source_id])
    assert len(entries) == 361 and entries[-1].revision == (target.id, target.version)
    return target, entries


def _observe(monkeypatch, metric, phrase):
    seen = []
    original = object_interpretation.interpret

    async def observe(question, *, catalog, **kwargs):
        seen.append(catalog)
        if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
            return await original(question, catalog=catalog, **kwargs)
        message = AIMessage(content=json.dumps({
            "kind": "lookup", "metrics": [metric], "metric_text": phrase, "date_text": "12月22日",
        }, ensure_ascii=False))
        return intent.parse_reading(message, question, catalog), {}

    monkeypatch.setattr(object_interpretation, "interpret", observe)
    return seen


async def _assert_confirmed(session, turn, metric, value):
    assert turn["run_id"] and turn["meta"]["queries"] == 1 and turn["meta"]["evidence"], turn["answer"]
    run = await session.get(Run, turn["run_id"])
    assert run.started_by == "reader" and run.status == "succeeded"
    scope = turn["meta"]["questionScope"]
    assert scope["metric_name"] == metric and scope["start"] == scope["end"] == "2026-12-22"
    assert f"{value}{scope['unit']}" in turn["answer"].replace(" ", "")
    assert "1050" in turn["answer"] and "L_A" not in turn["answer"]
    artifact = (await session.scalars(select(Artifact.id).filter_by(
        run_id=run.id, kind="query_snapshot"))).one()
    shot = load(artifact)
    assert shot["rows"] == [[value]] and shot[meaning.OPTION]["metric_key"] == "reported_value"
    assert "2026-12-22" in shot["sql"] and "2026-12-23" in shot["sql"]
    assert "L_A" in shot["sql"] and "L_B" not in shot["sql"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=run.id, type="llm.end"))
        assert any(model in call["model"] and call["output_tokens"] > 0 for call in calls)


@pytest.mark.parametrize(("daily_objects", "phrase"), [
    (SCENES[1], "实际收到的钱"),
    (SCENES[2], "已经签收的包裹数量"),
    (("服务站", "处理工单数", "处理工单数", "COUNT(*)", "单", 2), "处理了几张工单"),
], indirect=["daily_objects"], ids=["retail", "delivery", "support"])
async def test_reader_confirms_a_paraphrase_beyond_the_prompt_limit(iso_env, daily_objects, monkeypatch, phrase):
    session, _, _ = iso_env
    ask, label, metric, value = daily_objects
    await _large_directory(session)
    seen = _observe(monkeypatch, metric, phrase)
    suggestion = await ask(f"1050{label}12月22日{phrase}？")
    assert len(seen) == 1 and len(seen[0]) <= 40
    assert seen[0][0]["名称"] == metric
    await _assert_asked(suggestion)
    meta = suggestion["meta"]
    assert meta["intent"]["kind"] == "lookup"
    assert meta["asked"]["options"] == [metric] and "1050" in suggestion["answer"], suggestion["answer"]
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["usage"]["copilot"]["output_tokens"] > 0
    turn = await ask(metric, follow=True)
    assert turn["seq"] == suggestion["seq"] + 1
    await _assert_confirmed(session, turn, metric, value)


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True)
async def test_homonyms_still_require_a_choice_and_unavailable_names_cannot_shorten(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    ask, _, metric, value = daily_objects
    target, _ = await _large_directory(session)
    other = await sqlite_source("other_reports", tmp / "daily.db")
    session.add_all([
        _metric(target.source_id, "other_receipts", metric, unit="笔", dimensions=target.dimensions),
        _metric(other, "other_private", "境外实收金额", aliases=["未授权的收款"]),
    ])
    await session.commit()
    seen = _observe(monkeypatch, metric, metric)
    suggestion = await ask("1050门店12月22日的实收金额是多少？")
    await _assert_asked(suggestion)
    options = suggestion["meta"]["asked"]["options"]
    assert len(options) == 2 and suggestion["meta"]["asked"]["compareDefinitions"]
    assert sum(item["名称"] == metric for item in seen[0]) == 2
    selected, = (option for option in options if "元" in option)
    await _assert_confirmed(session, await ask(selected, follow=True), metric, value)
    unavailable = await ask("1050门店12月22日的境外实收金额是多少？")
    await _assert_asked(unavailable)
    assert not unavailable["meta"]["asked"]["options"]
    assert len(seen) == 3
    for secret in ("境外实收金额", "未授权的收款"):
        assert secret not in str(seen) and secret not in unavailable["answer"]


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True)
async def test_current_definition_and_confirmed_members_are_local_search_signals(iso_env, daily_objects, monkeypatch):
    session, _, _ = iso_env
    target, entries = await _large_directory(session)
    target.description = "顾客结账后到账的款项"
    queries = []
    execute = session.execute

    async def count(statement, *args, **kwargs):
        queries.append(statement)
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", count)
    for question in ("顾客结账后到账的款项是多少？", "高新城呢？"):
        queries.clear()
        ranked = await retrieve(session, entries, question)
        assert ranked[0] is entries[-1] and len(ranked) <= 40
        assert len(queries) <= 2
        prompt = str(intent.catalog_for(ranked, question))
        for private in (target.description, "高新城", "L_A", "location", target.sql_expression):
            assert private not in prompt


async def test_each_named_measure_and_verified_followup_survive_many_shared_aliases():
    entries = [Entry((str(i), 1), f"第{i}区到访量", "", ["客流"], "人") for i in range(360)]
    target = Entry(("second", 1), "购票人数", "", [f"人数口径{i}" for i in range(8)] + ["付费游客"], "人")
    entries.append(target)
    ranked = await retrieve(None, entries, "客流和付费游客分别是多少？")
    assert len(ranked) <= 40 and target in ranked[:2] and "客流" in ranked[0].aliases
    projection = intent.catalog_for(ranked, "客流和付费游客分别是多少？")
    assert "付费游客" in next(item["别名"] for item in projection if item["名称"] == target.name)
    ranked = await retrieve(None, entries, "换成东区呢？", context={"指标": target.name})
    assert ranked[0] is target
    ranked = await retrieve(None, entries, "换成东区呢？", context={"指标": target.name + "、" + entries[-2].name})
    assert target in ranked[:2] and entries[-2] in ranked[:2]
    assert not await retrieve(None, [], "换成东区呢？", context={"指标": target.name})


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True)
async def test_the_readers_own_choice_breaks_a_tie_until_withdrawn(iso_env, daily_objects, monkeypatch):
    session, _, _ = iso_env
    _, _, metric, value = daily_objects
    target = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    cities = ("北京 南京 武汉 天津 杭州 东莞 深圳 成都 济南 海口 青岛 长沙 绍兴 桂林 重庆 宁波 "
              "大连 合肥 郑州 沈阳 兰州 西安 广州 贵阳 南昌 福州 厦门 南宁 昆明 太原 银川 长春 "
              "无锡 苏州 义乌 洛阳 宜昌 西宁 廊坊 南通 常州 佛山 珠海 泉州 烟台 台州 西昌 惠州").split()
    session.add_all(_metric(target.source_id, f"area_{i}", f"{city}实收",
                            unit=target.unit, dimensions=target.dimensions) for i, city in enumerate(cities))
    await session.commit()
    entries = await directory(session, [target.source_id])
    chosen = entries[-1]
    assert chosen.name == metric
    text = "上周实收情况如何？"
    assert chosen not in await retrieve(session, entries, text)
    _observe(monkeypatch, metric, metric)
    async with aclosing(await auth_env.login("reader")) as reader:
        conversation = await reader.post("/api/conversations", json=dict(kind="chat", title="核对实收"))
        cid = conversation.json()["id"]
        start = await reader.post("/api/chat/turns", json=dict(
            conversation_id=cid, question="1050门店12月22日的实收金额是多少？",
            datasource_ids=[target.source_id], definition_ref=chosen.ref, depth="fast",
        ))
        assert start.status_code == 202, start.text
        tid = start.json()["turn_id"]
        job = await _done(tid)
        turn = (await reader.get(f"/api/chat/turns/{tid}")).json()["turn"]
        await _assert_confirmed(session, turn, metric, value)
        user = principal_of(job.principal)

        async def rank(principal=user, question=text, **kwargs):
            token = deps.set_principal(principal)
            try:
                return await retrieve(session, entries, question, **kwargs)
            finally:
                deps.reset_principal(token)

        assert (await rank())[0] is chosen
        assert chosen not in await rank(history=False)
        assert chosen not in await rank(replace(user, user_id="another-account"))
        assert chosen not in await rank(replace(user, verified=False))
        assert (await rank(question=entries[10].name))[0] is entries[10]
        endpoint = f"/api/chat/turns/{tid}/feedback"
        assert (await reader.post(endpoint, json={"rating": "down"})).is_success
        assert chosen not in await rank()
        assert (await reader.post(endpoint, json={"rating": "up"})).is_success
        assert (await rank())[0] is chosen
        assert (await reader.patch(f"/api/conversations/{cid}", json={"archived": True})).is_success
        assert chosen not in await rank()
        assert (await reader.patch(f"/api/conversations/{cid}", json={"archived": False})).is_success
        assert (await rank())[0] is chosen
        run = await session.get(Run, turn["run_id"])
        seal = run.manifest_hash
        run.manifest_hash = "0" * 64
        await session.commit()
        assert chosen not in await rank()
        run.manifest_hash = seal
        await session.commit()
        assert (await rank())[0] is chosen
        entity = await session.scalar(select(CanonicalEntity).filter_by(key="location"))
        original = entity.members
        entity.members = [{**m, "source_codes": {"daily_reports": "L_C"}} if m["value"] == "1050" else m
                          for m in original]
        await session.commit()
        assert chosen not in await rank()
        entity.members = original
        await session.commit()
        assert (await rank())[0] is chosen
        await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
        await session.commit()
        assert chosen not in await rank()
