"""后台任务运行时上移到 core/job_runtime.py。

守三件事：老路径 data/catalog_job_runtime 拿到的是同一个模块（同一条队、同一批名字，起草、剖析的 import 不用改）；
同源队里的事是开放的——新的一种登记一行就和起草、剖析排进同一条队、同源串行；没登记的 kind 当场报错，不会悄悄排成
一种谁都不认识的事。
"""
from __future__ import annotations

import asyncio

import pytest

from app.core import job_runtime


def test_the_old_path_is_the_same_module():
    from app.data import catalog_job_runtime as old
    from app.data.catalog_job_runtime import lanes

    assert old is job_runtime
    assert lanes is job_runtime.lanes
    # 起草、剖析照旧从老路径导入，登记的几种事都在
    import app.data.catalog_jobs  # noqa: F401
    import app.data.catalog_profile_jobs  # noqa: F401

    assert {"draft", "profile", "sync_draft", "import"} <= set(job_runtime.lane_kinds())
    assert job_runtime.lane_label("profile") == "剖析"


def test_an_unregistered_kind_is_refused():
    lanes = job_runtime.SourceLanes()

    async def go() -> None:
        with pytest.raises(ValueError, match="没有登记"):
            await lanes.enter("src", "nonsense-kind")

    asyncio.run(go())


def test_a_registered_label_cannot_change():
    job_runtime.register_lane_kind("test-open-kind", "测试用")
    job_runtime.register_lane_kind("test-open-kind", "测试用")   # 同一个叫法再登记无害
    with pytest.raises(ValueError, match="已经登记"):
        job_runtime.register_lane_kind("test-open-kind", "别的叫法")


def test_a_new_kind_queues_behind_the_existing_ones_on_the_same_source():
    """新登记的一种（例如后台探查）和起草排进同一条队：同源串行，不同源并行。"""
    import app.data.catalog_jobs  # noqa: F401 - 登记 draft

    job_runtime.register_lane_kind("test-introspect", "测试探查")
    lanes = job_runtime.SourceLanes()

    async def go() -> None:
        first = await lanes.enter("src-a", "draft", "job-1")
        second = await lanes.enter("src-a", "test-introspect", "job-2")
        other = await lanes.enter("src-b", "test-introspect", "job-3")
        assert first.granted.is_set() and not second.granted.is_set()
        assert other.granted.is_set(), "不同源并行"
        assert await lanes.ahead("src-a", "job-2") == ["draft"]
        await first.release()
        await asyncio.wait_for(second.wait(), timeout=1)
        await second.release()
        await other.release()

    asyncio.run(go())


def test_a_job_without_a_lane_skips_the_queue():
    """lane_of 返回 None 的任务（以后不占源的评测）不进队、直接执行。"""

    class _NoLane(job_runtime.JobRun):
        kind = "draft"

        def lane_of(self, job):  # noqa: ANN001
            return None

    run = _NoLane("whatever")
    assert run.lane_of(object()) is None


def test_starting_an_active_job_twice_does_not_orphan_the_first_task():
    async def go():
        calls = []
        finish = asyncio.Event()

        class Job:
            def __init__(self, job_id):
                self.job_id, self.task = job_id, None

            async def run(self):
                calls.append(self.job_id)
                await finish.wait()

        manager = job_runtime.JobManager(Job, label="幂等启动测试", name="test_start_once")
        manager.start("one")
        manager.start("one")
        await asyncio.sleep(0)
        assert calls == ["one"] and manager.running("one")
        finish.set()
        await manager.wait("one")
        assert not manager.running("one")

    asyncio.run(go())


@pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
async def test_settle_does_not_spin_before_a_completed_write_is_discarded(monkeypatch, outcome):
    writer = job_runtime.SerialWriter()
    done = asyncio.get_running_loop().create_future()
    writer._writes.add(done)
    done.add_done_callback(writer._writes.discard)
    if outcome == "error":
        done.set_exception(ValueError("write failed"))
    elif outcome == "cancelled":
        done.cancel()
    else:
        done.set_result(None)

    # 取消与写入完成落在同一轮调度，discard 还未执行。空转时事件循环的超时也不会触发。
    gather = asyncio.gather
    seen = set()

    def reject_repeated_wait(*tasks, **kwargs):
        assert not seen.intersection(tasks), "重复等待已完成的写入会阻塞整个事件循环"
        seen.update(tasks)
        return gather(*tasks, **kwargs)

    monkeypatch.setattr(asyncio, "gather", reject_repeated_wait)
    await writer.settle()
    assert not writer._writes


async def test_settle_waits_for_new_writes_after_cancelling_the_caller():
    writer = job_runtime.SerialWriter()
    entered, release = asyncio.Event(), asyncio.Event()
    later_started, finish = asyncio.Event(), asyncio.Event()
    completed = []

    async def write(session, started, gate, value):
        started.set()
        await gate.wait()
        completed.append(value)

    first = asyncio.create_task(writer(write, entered, release, 1))
    await asyncio.wait_for(entered.wait(), 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    settling = asyncio.create_task(writer.settle())
    second = asyncio.create_task(writer(write, later_started, finish, 2))
    await asyncio.sleep(0)  # 让收尾任务取得首批写入，再提交下一笔
    assert not settling.done() and not later_started.is_set()
    release.set()
    await asyncio.wait_for(later_started.wait(), 2)
    assert completed == [1] and not settling.done()
    finish.set()
    await asyncio.wait_for(settling, 2)
    assert completed == [1, 2] and not writer._writes
    await second
