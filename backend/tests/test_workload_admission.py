"""Business jobs share cluster capacity without competing with their own engine runs."""
import asyncio
from datetime import timedelta

import pytest

from app.cluster import slots, workloads
from app.core.bg_jobs import PlatformJobManager
from app.db.base import utcnow


def _policy(monkeypatch, total):
    async def policy(*, fresh=False):
        return slots.defaults(total)
    monkeypatch.setattr(slots, "policy", policy)


async def _queued(kind, n=1):
    async with asyncio.timeout(6):
        while True:
            state = (await slots.workload_snapshot())["classes"][kind]
            if state["waiting"] == n:
                return state
            await asyncio.sleep(.015)


def test_priority_and_aging_respect_limits():
    policy = slots.defaults(1)
    now = utcnow()
    replay = slots._MemRow("first", "work.replay", 10, now)
    question = slots._MemRow("next", "work.question", 40, now)
    assert slots._pick([replay, question], policy) == ["next"]
    replay.requested_at -= timedelta(minutes=5)
    assert slots._pick([replay, question], policy) == ["first"]


async def test_inline_calls_share_and_waiting_for_people_releases_capacity(monkeypatch):
    _policy(monkeypatch, 1)
    async with asyncio.timeout(6), workloads.admit("question"):
        async with workloads.admit("diagnosis"), slots.hold("child-engine", "chat"):
            assert (await slots.snapshot())["classes"]["interactive"]["running"] == 1
            counts = (await slots.workload_snapshot())["classes"]
            assert counts["question"]["running"] == 1
            assert counts["diagnosis"]["running"] == 0
        async with workloads.waiting_for_person():
            assert (await slots.workload_snapshot())["classes"]["question"]["running"] == 0
        assert (await slots.workload_snapshot())["classes"]["question"]["running"] == 1
    assert (await slots.workload_snapshot())["classes"]["question"]["running"] == 0


async def test_saturated_bulk_jobs_leave_room_for_checks_and_questions(tmp_path, monkeypatch):
    _policy(monkeypatch, 4)
    manager = PlatformJobManager(storage_dir=tmp_path)
    release = asyncio.Event()
    started = {}

    async def worker(ctx):
        started[ctx.job_id].set()
        await release.wait()

    def submit(kind):
        job = manager.submit(kind=kind, title="月报核对", worker=worker, owner="author")
        started[job["job_id"]] = asyncio.Event()
        return job["job_id"]

    async with asyncio.timeout(12):
        first = submit("monitoring_watch_replay")
        await started[first].wait()
        second = submit("monitoring_watch_replay")
        assert (await _queued("replay"))["running"] == 1
        assert manager.get(second)["status"] == "queued" and not manager.get(second)["started_at"]
        import_job = submit("table_draft_ai")
        await started[import_job].wait()
        diagnosis = submit("turn_attribute")
        await _queued("diagnosis")
        check = submit("monitoring_watch_check")
        await started[check].wait()
        async with workloads.admit("question"):
            snapshot = await slots.workload_snapshot()
            assert sum(s["running"] for s in snapshot["classes"].values()) == 4
            assert not started[second].is_set() and not started[diagnosis].is_set()
            manager.cancel(second)
            assert (await manager.wait(second))["status"] == "cancelled"
            await _queued("replay", 0)
        release.set()
        for job in (first, import_job, check, diagnosis):
            assert (await manager.wait(job))["status"] == "succeeded"
        after = await slots.workload_snapshot()
        assert all(not s["running"] and not s["waiting"] for s in after["classes"].values())


async def test_work_snapshot_keeps_sensitive_metadata_out(monkeypatch):
    _policy(monkeypatch, 4)
    async with workloads.admit("model"):
        data = await slots.workload_snapshot()
    assert set(data["classes"]) == set(workloads.LABELS)
    assert data["classes"]["model"]["running"] == 1
    assert all(set(row) == {"title", "limit", "priority", "running", "waiting", "oldest_seconds"}
               for row in data["classes"].values())
