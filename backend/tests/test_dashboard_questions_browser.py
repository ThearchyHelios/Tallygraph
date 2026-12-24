"""Use a published dashboard as a reader. Its visible figures must not become query constraints."""
from contextlib import AsyncExitStack, closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.api.chat_turns import TurnStartIn
from app.auth import remember_settings
from app.chat import job, meaning
from app.core.artifact_store import load
from app.core.bg_jobs import platform_jobs
from app.db.models import Artifact, ConversationTurn, Run, RunEvent
from app.db.models_apps import AppGrant, AppVersion
from app.db.models_chat import ChatTurnJob
from app.engine.runner import run_manager
from app.providers import mock_model
from tests.fakes import auth_env
from tests.fixtures.sources import sqlite_source
from tests.test_app_use import KPI, kpi_spec, published_app, wait, workflow
from tests.test_chat_object_questions import SCENES
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.watch_browser_provider import configure_watch_provider


async def test_dashboard_input_cannot_replace_the_question_or_an_existing_turn(iso_env):
    _, client, _ = iso_env
    conversation = await client.post("/api/conversations", json={"kind": "chat", "title": "经营看板"})
    base = dict(conversation_id=conversation.json()["id"])
    assert TurnStartIn(**base).dashboard_context is None
    assert TurnStartIn(**base, dashboard_context="📌" * 1024).question == ""
    for payload in (
        dict(question="本周销售额", dashboard_context="📌" * 1025),
        dict(question="本周销售额", dashboard_context={"datasource_ids": ["other"]}),
        dict(dashboard_context="替代用户的问题"),
        dict(retry_of=uuid4().hex, dashboard_context="替换已保存的看板"),
    ):
        response = await client.post("/api/chat/turns", json={**base, **payload})
        assert response.status_code == 422, response.text


async def _dashboard(iso_env, scene):
    session, client, tmp = iso_env
    label, name, _, expression, unit, _ = scene
    facts = tmp / "operations.db"
    with closing(sqlite3.connect(facts)) as db, db:
        db.execute("CREATE TABLE facts (day TEXT, site TEXT, region TEXT, amount INT, available INT)")
        db.executemany("INSERT INTO facts VALUES (?, ?, ?, ?, 100)", [
            ("2026-12-22", "1050", "1051", 72), ("2026-12-22", "1050", "1051", 80),
            ("2026-12-22", "1051", "1050", 97), ("2026-12-21", "1050", "1051", 83),
        ])
    source = await sqlite_source("operations", facts, schema=True)
    created = await client.post("/api/semantic-metrics", json=dict(
        key="reported_value", name=name, unit=unit, source_id=source, table_name="facts",
        date_column="day", sql_expression=expression, dimensions=[
            dict(key="site", label="监控" + label, column="site"), dict(key="region", label="区域", column="region"),
        ],
    ))
    assert created.status_code == 201, created.text
    # A second, visible measure with its own date and unrelated total.
    spec = kpi_spec(*await workflow(KPI))
    spec["pages"][0]["title"] = "12月21日销售额"
    aid = await published_app(client, spec, name="经营看板")
    version = await session.scalar(select(AppVersion).filter_by(app_id=aid))
    version.bindings = {"slots": {"main": {"source_id": source}}}
    session.add(AppGrant(app_id=aid, principal_kind="user", principal="reader", role="use"))
    await session.commit()
    result = await client.post(f"/api/apps/{aid}/views/od/refresh", json={"params": {"week": "W40"}})
    assert (await wait(result.json()["run_id"])).status == "succeeded"
    return aid


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", SCENES, ids=["production", "retail", "logistics"])
async def test_dashboard_context_is_separate_and_choices_stay_in_chat(iso_env, monkeypatch, scene):
    session, _, tmp = iso_env
    label, name, term, _, unit, expected = scene
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "dashboard-questions" / label
    out.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        await run_manager.setup()
        stack.push_async_callback(run_manager.shutdown)
        stack.push_async_callback(job.shutdown)
        stack.push_async_callback(platform_jobs.shutdown)
        aid = await _dashboard(iso_env, scene)
        now = datetime.fromisoformat("2026-12-24T12:00:00+08:00").timestamp()
        monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))

        def decide(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="根据查询结果回答。")
            return AIMessage(content="", tool_calls=[
                dict(name="metric_query", id="read", args=dict(metric="reported_value")),
            ])

        if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
            await configure_watch_provider(session, model)
        else:
            monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
        stack.callback(remember_settings, {})
        admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
        stack.push_async_callback(admin.aclose)
        password = uuid4().hex
        await auth_env.make_user("reader", "user", password=password)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": True})).status_code == 200
        monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
        choice = "监控" + label
        inline = f"1050{choice} 12月22的{term}是多少？"
        jump = f"1050 12月22的{term}是多少？"
        data = json.dumps(dict(inline=inline, jump=jump, choice=choice, expected=f"{expected}{unit}"))
        await _run_browser(out, aid, data, script="check-dashboard-questions.mjs")
        turns = list(await session.scalars(select(ConversationTurn)))
        assert len(turns) == 3 and {t.question for t in turns} == {inline, jump, choice}
        by_question = {t.question: t for t in turns}
        assert by_question[jump].conversation_id == by_question[choice].conversation_id
        assert not by_question[jump].run_id and by_question[jump].meta["asked"]["options"] == [choice, "区域"]
        for turn in turns:
            assert turn.status == "done" and not turn.error
            request = (await session.get(ChatTurnJob, turn.id)).request
            if turn.question != choice:
                assert "4,321.5元" in request["dashboard_context"]
            if turn.question == jump:
                continue
            run = await session.get(Run, turn.run_id)
            assert run.started_by == "reader" and run.status == "succeeded"
            if model:
                calls = await session.scalars(select(RunEvent.data).filter_by(run_id=run.id, type="llm.end"))
                assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
            scope = turn.meta["questionScope"]
            assert scope["metric_name"] == name and scope["start"] == scope["end"] == "2026-12-22"
            artifact = (await session.scalars(select(Artifact.id).filter_by(run_id=run.id, kind="query_snapshot"))).one()
            snapshot = load(artifact)
            assert snapshot["rows"] == [[expected]] and snapshot[meaning.OPTION]["metric_filters"] == {"site": "1050"}
