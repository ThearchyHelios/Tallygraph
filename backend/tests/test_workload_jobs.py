"""Releasing a queued job must not depend on whether its coroutine has run."""
import asyncio

import pytest

from app.core.bg_jobs import PlatformJobManager


@pytest.mark.parametrize("kind", ["monitoring_watch_replay", "table_draft_ai", "monitoring_watch_check"])
async def test_cancel_before_first_run_survives_reopen_and_frees_retry(tmp_path, kind):
    manager = PlatformJobManager(storage_dir=tmp_path)
    seen = []

    async def worker(context):
        seen.append(context.job_id)
        return {"ok": True}

    def submit():
        return manager.submit(kind=kind, title="个人作业", owner="author", dedupe_key="matching",
                              worker=worker)["job_id"]

    job = submit()
    # Cancellation can arrive before the event loop yields to the worker.
    manager.cancel(job)
    result = await asyncio.wait_for(manager.wait(job), 3)
    assert result["status"] == "cancelled" and result["finished_at"] and not result["started_at"]
    assert not seen and manager.active_count(owner="author") == 0
    assert job not in manager._tasks and job not in manager._cancel_events
    assert PlatformJobManager(storage_dir=tmp_path).get(job)["status"] == "cancelled"
    manager.cancel(job)
    assert [event.type for event in manager.history(job)].count("job.cancelled") == 1
    retry = submit()
    assert retry != job
    assert (await manager.wait(retry, timeout=3))["status"] == "succeeded"
    assert seen == [retry]


async def test_cancel_endpoint_preserves_only_one_terminal_event(tmp_path, monkeypatch):
    from tests.fakes import auth_env
    from app.api import bg_jobs

    manager = PlatformJobManager(storage_dir=tmp_path)
    monkeypatch.setattr(bg_jobs, "platform_jobs", manager)
    started = asyncio.Event()

    async def worker(context):
        started.set()
        await asyncio.Event().wait()

    job = manager.submit(kind="table_draft_ai", title="导入业务表", owner="author", worker=worker)
    await asyncio.wait_for(started.wait(), 3)
    path = "/api/jobs/" + job["job_id"]
    async with auth_env.client() as client:
        assert (await client.post(path + "/cancel")).is_success
        result = await manager.wait(job["job_id"], timeout=3)
        assert result["status"] == "cancelled"
        assert (await client.post(path + "/cancel")).json()["status"] == "cancelled"
        assert (await client.get(path)).json()["finished_at"]
        assert [event.type for event in manager.history(job["job_id"])].count("job.cancelled") == 1
