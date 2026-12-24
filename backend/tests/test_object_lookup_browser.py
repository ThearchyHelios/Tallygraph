"""Choose an object type in the real chat and keep the code distinct across later questions."""
from contextlib import AsyncExitStack
from datetime import datetime
import os
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.chat import job
from app.core.bg_jobs import platform_jobs
from app.db.models import ConversationTurn, Run
from app.engine.runner import run_manager
from app.providers import mock_model
from tests.fakes import auth_env
from tests.test_chat_object_codes import _assert_selected, _register
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.watch_browser_provider import configure_watch_provider


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
async def test_reader_chooses_between_two_dimensions_and_switches_on_next_question(iso_env, monkeypatch):
    session, _, tmp = iso_env
    sid = await _register(iso_env, "multiple")
    now = datetime.fromisoformat("2026-12-24T12:00:00+08:00").timestamp()
    monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="根据查询结果回答。")
        return AIMessage(content="", tool_calls=[
            dict(name="metric_query", id="read", args=dict(metric="effectiveness")),
        ])

    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    else:
        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "object-lookup"
    out.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        stack.callback(remember_settings, {})
        admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
        stack.push_async_callback(admin.aclose)
        password = uuid4().hex
        await auth_env.make_user("reader", "user", password=password)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": True})).status_code == 200
        monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
        await run_manager.setup()
        stack.push_async_callback(run_manager.shutdown)
        stack.push_async_callback(job.shutdown)
        stack.push_async_callback(platform_jobs.shutdown)
        await _run_browser(out, sid, "TEEP", script="check-object-lookup.mjs")
        turns = list(await session.scalars(select(ConversationTurn).order_by(ConversationTurn.seq)))
        assert [t.question for t in turns] == [
            "1050 12月22的teep是多少？", "工厂", "1050产线 12月22的teep是多少？", "1050工厂 12月22的teep是多少？",
        ]
        assert len({t.conversation_id for t in turns}) == 1
        assert all(t.status == "done" and not t.error for t in turns)
        assert not turns[0].run_id and turns[0].meta["asked"]["options"] == ["工厂", "产线"]
        for turn, dimension, expected in zip(turns[1:], ("plant", "line", "plant"), (76, 97, 76), strict=True):
            run = await session.get(Run, turn.run_id)
            assert run.started_by == "reader" and run.status == "succeeded"
            await _assert_selected(session, dict(answer=turn.answer, run_id=turn.run_id, meta=turn.meta),
                                   dimension, expected)
