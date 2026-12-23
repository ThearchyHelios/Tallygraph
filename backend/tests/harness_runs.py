"""固化工作流实跑后，核验成功状态与覆盖终态事件的封存清单。"""

from sqlalchemy import select

from app.core.events import EventType
from app.db.base import SessionLocal
from app.db.models import Run, RunEvent
from app.engine.runner import run_manager, verify_manifest


async def assert_sealed_success(run_id: str, *, timeout: float) -> None:
    # 终态和 run.finished 先提交，封存清单随后另行提交。wait_idle 超时会直接返回。
    await run_manager.wait_idle(run_id, timeout=timeout)
    assert not run_manager.is_active(run_id), f"运行 {run_id} 在 {timeout} 秒内未完成收尾"
    async with SessionLocal() as db:
        run = await db.get(Run, run_id)
        assert run is not None and run.status == "succeeded", run.error if run else run_id
        assert run.manifest_hash and run.manifest_seq is not None
        finished = (await db.execute(select(RunEvent.seq).where(
            RunEvent.run_id == run_id, RunEvent.type == EventType.RUN_FINISHED,
        ))).scalar_one()
        assert run.manifest_seq >= finished
    verification = await verify_manifest(run_id)
    assert verification["sealed"] and verification["ok"], verification
