"""Use the normal chat, role and job APIs. All sources and sessions are local fixtures."""
import asyncio
from contextlib import aclosing
from uuid import uuid4

import pytest

from app.api import bg_jobs
from app.core import bg_jobs as manager
from app.db.models import Conversation, ConversationTurn, DataSource
from app.db.models_apps import App, AppGrant, AppVersion
from tests.fakes import auth_env
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.fixture
async def attributed_turn(watch_source, monkeypatch, tmp_path):
    db, _, source, key = watch_source
    jobs = manager.PlatformJobManager(storage_dir=tmp_path / "jobs")
    monkeypatch.setattr(manager, "platform_jobs", jobs)
    monkeypatch.setattr(bg_jobs, "platform_jobs", jobs)
    admin = await auth_env.turn_on_local("manager")
    try:
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": True})).is_success
        actor = await auth_env.make_user("chat_reviewer", "builder")
        app = App(id=uuid4().hex, name="监控", published_version=1, status="active", created_by="manager")
        version = AppVersion(app_id=app.id, version=1, spec={}, spec_hash="v", pins=[],
                             bindings={"slots": {"main": {"source_id": source}}})
        grant = AppGrant(app_id=app.id, principal_kind="user", principal=actor.username, role="use")
        conv = Conversation(title="归因测试", kind="chat", created_by=actor.username)
        db.add_all([app, version, grant, conv])
        await db.flush()
        turn = ConversationTurn(conversation_id=conv.id, seq=1, question="指标变化原因", answer="测试", status="done",
                                meta={"grounding": {"metrics": [{"key": key}]}})
        db.add(turn)
        await db.commit()
        async with aclosing(await auth_env.login(actor.username)) as client:
            response = await client.post(f"/api/chat/turns/{turn.id}/attribute?background=true", json={
                "metric_key": key, "filters": {"factory_code": "F01", "line_code": "L01"},
                "target_period": "2026-11-30", "base_period": "2026-11-23", "force_drill": True,
            })
            assert response.status_code == 202, response.text
            job = await jobs.wait(response.json()["job_id"], timeout=10)
            assert job["status"] == "succeeded", job["error"]
            assert "62.22" in job["result"]["summary_markdown"]
            yield db, await db.get(DataSource, source), admin, actor, grant, client, job
    finally:
        await jobs.shutdown(timeout_s=2)
        await admin.aclose()
        await auth_env.reset()


async def downgrade(admin, actor):
    changed = await admin.patch(f"/api/users/{actor.id}", json={"role": "user"})
    assert changed.is_success, changed.text


async def test_turn_job_and_metadata_follow_grants(attributed_turn):
    db, source, admin, actor, grant, client, job = attributed_turn
    path = "/api/jobs/" + job["job_id"]
    check = "/api/monitoring/checks/" + job["result"]["attribution_run_id"]
    await downgrade(admin, actor)
    visible = (await client.get(check)).json()
    result = (await client.get(path)).json()["result"]
    assert result["attribution_tree"] == visible["attribution_tree"]
    assert result["summary_markdown"] == visible["summary_markdown"]
    assert (await client.get("/api/jobs")).json()["jobs"][0]["result"] is None
    await db.delete(grant)
    await db.commit()
    for route in (check, path, path + "/events"):
        denied = await client.get(route)
        assert denied.status_code == 403 and "62.22" not in denied.text
    for route in ("/api/jobs", "/api/jobs?include_result=true", "/api/jobs/summary"):
        listing = await client.get(route)
        assert listing.is_success and job["job_id"] not in listing.text
    assert (await client.post(path + "/cancel")).status_code == 403


async def test_turn_job_and_summary_honor_enforced_row_policy(attributed_turn):
    db, source, admin, actor, grant, client, job = attributed_turn
    source.options = {"rls_policies": [{"table": "mfg_shift_prod", "column": "factory_code",
                                        "allow_values": ["F02"], "enforce_all": True}]}
    await db.commit()
    assert (await client.get("/api/jobs/" + job["job_id"])).status_code == 403
    assert job["job_id"] not in (await client.get("/api/jobs/summary")).text


@pytest.mark.parametrize("revoke", [True, False])
async def test_midstream_downgrade_rechecks_before_delivering_body(attributed_turn, monkeypatch, revoke):
    db, source, admin, actor, grant, client, job = attributed_turn
    ready, release = asyncio.Event(), asyncio.Event()

    async def wait_for_completion(ctx):
        await release.wait()
        return job["result"]

    real = bg_jobs._checked_view

    async def checked(current):
        view = await real(current)
        ready.set()
        return view

    monkeypatch.setattr(bg_jobs, "_checked_view", checked)
    waiting = manager.platform_jobs.submit(kind="turn_attribute", title="测试", owner=actor.username,
                                           meta=job["meta"], worker=wait_for_completion)
    stream = asyncio.create_task(client.get(f"/api/jobs/{waiting['job_id']}/events"))
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        if revoke:
            await db.delete(grant)
            await db.commit()
        await downgrade(admin, actor)
    finally:
        release.set()
    response = await asyncio.wait_for(stream, timeout=5)
    assert "event: job.snapshot" in response.text
    assert ("62.22" in response.text) != revoke
    assert "job.completed" not in response.text
