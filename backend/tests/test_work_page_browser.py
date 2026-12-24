"""Follow real task, incident, modeling and definition links as each local role."""
import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.cluster import workloads
from app.db.models import Run
from app.db.models_apps import AppGrant
from app.db.models_modeling import ModelingQuestion, ModelingWorkspace
from app.db.models_monitoring import MetricIncident, MetricWatch, MetricWatchVersion
from app.db.models_process import Task, TaskAssignment
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import EXAMPLES, _catalog, _ok, _preview
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.test_workload_admission import _policy, _queued


async def _open_items(session, sid, name):
    app_id = await session.scalar(select(AppGrant.app_id).filter_by(principal="reader"))
    run = Run(status="interrupted", workflow_name=name + "核对")
    workspace = ModelingWorkspace(name=name + "待核对", owner="reader",
                                  status="awaiting_confirmation", source_ids=[sid])
    watch = MetricWatch(owner="reader", name=name + "监控", metric_key="eligible_total",
                        state="active", active_version=1, latest_version=1)
    session.add_all([run, workspace, watch])
    await session.flush()
    task = Task(run_id=run.id, app_id=app_id, app_version=1, title=name + "月报审批")
    session.add_all([
        task, ModelingQuestion(workspace_id=workspace.id, question_key="scope", title=name + "是否含撤销记录？",
                               options=[{"key": "exclude", "label": "排除撤销记录"}]),
        MetricWatchVersion(watch_id=watch.id, version=1, metric_key=watch.metric_key,
                           source_id=sid, definition_hash="monthly", scope_hash="all"),
        MetricIncident(watch_id=watch.id, watch_version=1, metric_key=watch.metric_key,
                       scope_hash="all", episode_key="monthly", latest_period="2026-12-21",
                       summary_title=name + "低于预期", state="pending_review"),
    ])
    await session.flush()
    session.add(TaskAssignment(task_id=task.id, principal="reader", principal_kind="user"))
    await session.commit()


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_role_work_page_in_browser(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    industry, name, *_ = scene
    await _open_items(session, sid, name)
    # An old pending question must still open after the normal workspace page fills up.
    session.add_all(ModelingWorkspace(name=f"新建空白工作区{i}", status="draft", owner="reader") for i in range(52))
    await session.commit()
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "work" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        for username, role in (("reader", "user"), ("maintainer", "builder")):
            await auth_env.make_user(username, role, password=password)
        enabled = await admin.put("/api/auth/settings", json={"user_can_chat": True})
        assert enabled.status_code == 200 and enabled.json()["user_can_chat"]
        reader = await auth_env.login("reader", password=password)
        try:
            target = {"datasource_ids": [sid], "ref": (await _catalog(reader, sid))["metric"]["ref"]}
            fields = await _preview(reader, target, reason="明确月末核对人", changes={"owner": EXAMPLES[industry][2]})
            await _ok(reader, target, "submit", **fields)
        finally:
            await reader.aclose()
        if industry == "subscriptions":
            created = await admin.post("/api/groups", json={"name": "domain_owner"})
            assert created.status_code == 201
            members = f"/api/groups/{created.json()['id']}/members"
            assert (await admin.put(members, json={"members": ["reader"]})).status_code == 200
        if industry != "support":
            disabled = await admin.put("/api/auth/settings", json={"user_can_chat": False})
            assert disabled.status_code == 200 and not disabled.json()["user_can_chat"]
        monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
        _policy(monkeypatch, 4)

        async def wait_for_replay():
            async with workloads.admit("replay"):
                pass

        async with asyncio.TaskGroup() as group, workloads.admit("replay"):
            group.create_task(wait_for_replay())
            await _queued("replay")
            await _run_browser(out, industry, name, script="check-work-page.mjs")
    finally:
        await admin.aclose()
        remember_settings({})
