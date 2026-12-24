"""Ordinary readers retain the approved query and its grants after a date clarification."""
from datetime import datetime
import os
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.api import copilot
from app.chat import intent, job
from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models import Artifact, Provider, Run, RunEvent
from app.db.models_apps import AppGrant
from app.ledger import nlchange, semantic
from app.tools.datasource import MASK_RESULTS_OPTION, READ_ONLY_OPTION
from tests import ledger_samples as S
from tests.publication_samples import add_version, publish
from tests.test_chat_clarification import _ask
from tests.test_chat_definition_choice import statement
from tests.test_chat_turns import _conversation, people  # noqa: F401
from tests.test_chat_user_caliber import _child_runs, _events, _ops as turn_ops
from tests.test_ledger_nlchange import _acting, _auto_asset, _grant_app, _no_internals, _ops, runs_total
from tests.test_ledger_nlchange import cleanup_own_rows, engine_up  # noqa: F401
from tests.test_metric_promotion import sales_source  # noqa: F401
from tests.watch_browser_provider import configure_watch_provider


CASES = [("实收金额", "SUM(paid)", 15, 895), ("已解决工单数", "COUNT(*)", 1, 4),
         ("活跃会员数", "COUNT(DISTINCT party)", 1, 2)]
PARTIAL_PERIODS = {"本周的": "2026-06-01", "本月的": "2026-06-01",
                   "本季度的": "2026-01-31", "今年的": "2026-01-31"}


@pytest.fixture
async def issued(people, sales_source, request, monkeypatch):
    name, expr, day, month = request.param
    asset = await _auto_asset(graph=statement(name, expr, S.tool()))
    await publish(people["bob"], asset)
    grant = await _grant_app(asset["workflow_id"], 1, who="uma")
    anchor = datetime.fromisoformat("2026-10-02T09:00:00+08:00")
    monkeypatch.setattr(job, "time", SimpleNamespace(time=anchor.timestamp, monotonic=time.monotonic))
    monkeypatch.setattr(semantic, "now", lambda: anchor)
    return SimpleNamespace(asset=asset, grant=grant, reader=people["uma"], builder=people["bob"],
                           name=name, day=day, month=month, sid=sales_source)


@pytest.fixture
async def assistant(monkeypatch):
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        observed = []
        interpret = intent.read

        async def observe(*args, **kwargs):
            result, usage = await interpret(*args, **kwargs)
            observed.append(usage)
            return result, usage

        monkeypatch.setattr(intent, "read", observe)
        async with SessionLocal() as session:
            await configure_watch_provider(session, model)
            try:
                yield SimpleNamespace(model=model, observed=observed)
            finally:
                await session.execute(delete(Provider).where(Provider.name == "watch-assistant"))
                await session.commit()
    else:
        async def read(question, sources, today):
            quote = next((term for term in (*PARTIAL_PERIODS, "上个月") if term in question), "9月30日")
            return intent.Reading(kind="lookup", date_text=quote), {}
        monkeypatch.setattr(intent, "read", read)
        yield None


@pytest.mark.parametrize("issued", CASES, indirect=True, ids=["retail", "support", "subscriptions"])
@pytest.mark.parametrize("quote", ["9月30日", "上个月"])
async def test_assisted_calendar_keeps_the_published_query(issued, assistant, quote):
    question = f"劳驾，帮我瞧瞧{quote}的{issued.name}，到底是多少呀？"
    cid = await _conversation(issued.reader)
    turn = await _ask(issued.reader, cid, [issued.sid], question)
    expected = issued.day if quote == "9月30日" else issued.month
    assert turn["run_id"] and str(expected) in turn["answer"], turn["answer"]
    if assistant:
        assert turn["meta"]["intent"]["kind"] == "lookup"
        usage = turn["meta"]["usage"]["copilot"]
        raw, = assistant.observed
        model_id, = raw["by_model"]
        assert assistant.model in model_id
        assert usage["calls"] == raw["by_model"][model_id]["calls"] == 1
        assert usage["output_tokens"] == raw["by_model"][model_id]["output_tokens"] > 0
    final, = [op for op in turn_ops(await _events(turn["id"])) if op["op"] == "final"]
    _no_internals([final], workflow_id=issued.asset["workflow_id"])
    result = final["execution"]
    assert result["via"] == "querycore" and result["metrics"][0]["value"] == expected
    child, = await _child_runs(turn["run_id"])
    assert child.workflow_id == issued.asset["workflow_id"] and child.version == 1
    assert child.input == {"start": "2026-09-30" if quote == "9月30日" else "2026-09-01", "end": "2026-10-01"}
    async with SessionLocal() as db:
        parent = await db.get(Run, turn["run_id"])
        assert parent.started_by == "uma" and parent.options[READ_ONLY_OPTION] and parent.options[MASK_RESULTS_OPTION]
        assert not await db.scalar(select(RunEvent.id).where(RunEvent.run_id.in_([child.id, parent.id]),
                                                            RunEvent.type == "llm.end"))
        shot = (await db.scalars(select(Artifact.id).filter_by(run_id=child.id, kind="query_snapshot"))).one()
        assert load(shot)["rows"] == [[expected]]


@pytest.mark.parametrize("issued", [CASES[0]], indirect=True)
async def test_streaming_answer_reuses_the_calendar_once_and_preserves_filter_words(issued, assistant):
    question = "劳驾，帮我瞧瞧9月30日的实收金额，到底是多少呀？"
    with _acting("uma"):
        ops = await _ops(question)
        _no_internals(ops, workflow_id=issued.asset["workflow_id"])
        assert ops[0]["execution"]["metrics"][0]["value"] == 15
        if assistant:
            assert ops[-1]["op"] == "usage" and ops[-1]["calls"] == 1
        before = await runs_total()
        for text in (question + "仅看华东", "9月30日和9月1日实收金额", "上个月实收金额按天给我看看"):
            reply = (await _ops(text))[0]
            assert reply["op"] == "reply" and reply["route"]["mode"] == "clarify"
        assert await runs_total() == before


@pytest.mark.parametrize("issued", CASES, indirect=True, ids=["retail", "support", "subscriptions"])
@pytest.mark.parametrize("quote", PARTIAL_PERIODS)
async def test_an_incomplete_period_is_not_a_day_or_month_even_if_dates_coincide(
    issued, assistant, monkeypatch, quote,
):
    anchor = datetime.fromisoformat(PARTIAL_PERIODS[quote] + "T09:00:00+08:00")
    monkeypatch.setattr(semantic, "now", lambda: anchor)
    before = await runs_total()
    with _acting("uma"):
        reply, *extra = await _ops(f"劳驾，帮我瞧瞧{quote}{issued.name}，到底是多少呀？")
    assert reply["op"] == "reply" and reply["route"]["mode"] == "clarify"
    assert await runs_total() == before
    if assistant:
        usage, = extra
        assert usage["op"] == "usage" and usage["calls"] == 1 and usage["output_tokens"] > 0


@pytest.mark.parametrize("issued", [CASES[0]], indirect=True)
async def test_exact_refused_and_unmatched_requests_do_not_invoke_the_calendar_reader(issued, monkeypatch):
    async def refuse(*args, **kwargs):
        pytest.fail("No additional AI call in the fixed, denied or unmatched route")
    monkeypatch.setattr(intent, "read", refuse)
    with _acting("uma"):
        exact, = await _ops("2026年9月30日的实收金额是多少？")
        assert exact["execution"]["metrics"][0]["value"] == 15
        assert await copilot._auto_route_ops(copilot.GenerateIn(
            instruction="今天配送速度如何", intent="answer", datasource_ids=[issued.sid])) is None
    before = await runs_total()
    with _acting("ula"):
        refused, = await _ops("劳驾，帮我瞧瞧9月30日的实收金额")
        assert refused["code"] == nlchange.ROUTE_NOT_PERMITTED
        _no_internals([refused], workflow_id=issued.asset["workflow_id"])
    assert await runs_total() == before


@pytest.mark.parametrize("issued", [CASES[0]], indirect=True)
@pytest.mark.parametrize("change", ["revoke", "replace"])
async def test_authorization_and_version_are_rechecked_after_interpretation(issued, monkeypatch, change):
    async def read(*args):
        if change == "revoke":
            async with SessionLocal() as session:
                await session.execute(delete(AppGrant).where(AppGrant.app_id == issued.grant))
                await session.commit()
        else:
            updated = await add_version(issued.asset, issued.asset["graph"], version=2)
            await publish(issued.builder, updated)
            await _grant_app(issued.asset["workflow_id"], 2, who="uma")
        return intent.Reading(kind="lookup", date_text="9月30日"), {}

    monkeypatch.setattr(intent, "read", read)
    before = await runs_total()
    with _acting("uma"):
        reply, = await _ops("帮我瞧瞧9月30日的实收金额")
    assert reply["op"] in {"error", "reply"} and await runs_total() == before
    _no_internals([reply], workflow_id=issued.asset["workflow_id"])
