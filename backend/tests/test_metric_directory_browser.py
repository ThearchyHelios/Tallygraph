"""Follow a selected definition from a reader's directory to review, inquiry and monitoring."""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.auth import remember_settings
from app.db.models import Run
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_metric_directory import _assign
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.watch_browser_provider import configure_watch_provider


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_metric_directory_in_browser(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    industry, name, *_ = scene
    if industry != "retail":
        await _assign(session, sid, legacy=industry == "support")
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "directory" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
    try:
        for username, role in (("reader", "user"), ("maintainer", "builder")):
            await auth_env.make_user(username, role, password=password)
        enabled = await admin.put("/api/auth/settings", json={"user_can_chat": True})
        assert enabled.status_code == 200 and enabled.json()["user_can_chat"]
        monkeypatch.setenv("AGENTLAB_DIRECTORY_LOGIN", password)
        await _run_browser(out, industry, name, script="check-metric-directory.mjs")
        assert await session.scalar(select(func.count()).select_from(Run)) == 0
        assert await session.scalar(select(func.count()).select_from(MetricWatch)) == 0
    finally:
        await admin.aclose()
        remember_settings({})


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_directory_opens_exact_references_without_creating_assets(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    await prepare_guide(iso_env, scene)
    industry, name, *_ = scene
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "uses" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        await auth_env.make_user("reader", "user", password=password)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": True})).status_code == 200
        reader = await auth_env.login("reader", password=password)
        try:
            for account, suffix in ((reader, "个人追踪"), (admin, "管理复核")):
                response = await account.post("/api/monitoring/watches", json={
                    "metric_key": "eligible_total", "name": name + suffix,
                    "draft_config": {"explicit_all_scope": True, "schedule": {"cron": "0 8 * * *"}},
                })
                assert response.status_code == 201, response.text
            plan = await admin.post("/api/monitoring/plans", json={
                "metric_key": "eligible_total", "draft": {"title": name + "变化分析"}
            })
            assert plan.status_code == 201, plan.text
        finally:
            await reader.aclose()
        monkeypatch.setenv("AGENTLAB_DIRECTORY_LOGIN", password)
        await _run_browser(out, industry, name, script="check-metric-uses.mjs")
        assert await session.scalar(select(func.count()).select_from(Run)) == 0
        watches = list(await session.scalars(select(MetricWatch)))
        assert len(watches) == 2 and all(w.revision == 1 and not w.latest_version for w in watches)
    finally:
        await admin.aclose()
        remember_settings({})
