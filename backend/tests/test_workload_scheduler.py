"""A busy scheduler should leave due dates and attempts available for the next tick."""
import asyncio

from sqlalchemy import func, select

from app.cluster import workloads
from app.db.base import SessionLocal
from app.db.models_monitoring import MetricEventReceipt, MetricObservation, MetricScheduleProgress, MetricWatch
from tests.test_observation_revisions import A, B, C, watch_case  # noqa: F401
from tests.test_workload_admission import _policy


async def _snapshot(watch):
    async with SessionLocal() as session:
        progress = await session.get(MetricScheduleProgress, watch)
        report = await session.scalar(select(MetricObservation).filter_by(watch_id=watch, period_end=A))
        return (
            (await session.get(MetricWatch, watch)).next_check_at,
            progress.token, progress.lease_until, progress.attempts,
            await session.scalar(select(func.count()).select_from(MetricEventReceipt)),
            report.diagnosis_status, report.attempts, report.lease_until,
        )


async def test_busy_tick_does_not_spend_attempts_or_claim_delivery(watch_case, monkeypatch):
    _policy(monkeypatch, 1)
    async with SessionLocal() as session:
        row = await session.scalar(select(MetricObservation).filter_by(watch_id=watch_case.watch, period_end=A))
        row.diagnosis_status = "pending"
        await session.commit()
    before = await _snapshot(watch_case.watch)
    async with workloads.admit("question"):
        tick = asyncio.create_task(watch_case.tick(C, period=B))
        assert not await asyncio.wait_for(tick, timeout=3)
    assert await _snapshot(watch_case.watch) == before
    handled = await watch_case.tick(C)
    assert f"watch:{watch_case.watch}" in handled
    assert any(item.startswith("event:") for item in handled)
    assert any(item.startswith("obs:") for item in handled)
    assert not await watch_case.tick(C)
