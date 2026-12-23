"""Exercise the actual composer and verify that navigation never submits a request."""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.models import AuditEvent, ConversationTurn
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.watch_browser_provider import configure_watch_provider


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda x: x[0])
async def test_chat_task_handoff(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    industry, name, *_ = scene
    await prepare_guide(iso_env, scene)
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "actions" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        await auth_env.make_user("reader", "user", password=password)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": True})).status_code == 200
        client = await auth_env.login("reader", password=password)
        try:
            for suffix in ("日常", "周会"):
                res = await client.post("/api/monitoring/watches", json={
                    "metric_key": "eligible_total", "name": name + suffix,
                    "draft_config": {"explicit_all_scope": True, "schedule": {"cron": "0 8 * * *"}},
                })
                assert res.status_code == 201, res.text
        finally:
            await client.aclose()
        monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
        await _run_browser(out, industry, name, script="check-chat-actions.mjs")
        assert await session.scalar(select(ConversationTurn)) is None
        assert not await session.scalar(select(AuditEvent).where(AuditEvent.action.like("definition_request.%")))
        rows = list(await session.scalars(select(MetricWatch)))
        assert len(rows) == 2 and all(r.revision == 1 and not r.latest_version for r in rows)
    finally:
        await admin.aclose()
        remember_settings({})
