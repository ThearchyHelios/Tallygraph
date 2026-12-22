"""These tests publish raw input events and run the real scheduler between sessions."""
from datetime import timedelta
import sqlite3

import pytest
from sqlalchemy import select

from app.db.base import SessionLocal, new_id
from app.db.models_monitoring import MetricEventReceipt
from app.db.models_triggers import TriggerEvent
from app.monitoring.event_delivery import consume_data_events
from app.monitoring.worker import execute_watch_check
from tests.test_monitoring_continuous_lifecycle import _sh_utc
from tests.test_observation_revisions import A, B, C, watch_case  # noqa: F401


async def _enqueue(case, *, unrelated=0, related=1, period=A):
    async with SessionLocal() as s:
        for idx in range(unrelated + related):
            s.add(TriggerEvent(
                id=new_id(), event="table.version", subject_id=new_id() if idx < unrelated else case.source,
                payload={"period_end": period}, occurred_at=_sh_utc(C, 9) - timedelta(seconds=idx + 1),
            ))
        await s.commit()


async def _receipts():
    async with SessionLocal() as s:
        return list(await s.scalars(select(MetricEventReceipt)))


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [99, 100, 230])
async def test_unrelated_sources_cannot_starve_backfill(watch_case, busy):
    case = watch_case
    with sqlite3.connect(case.path) as source:
        source.execute("UPDATE mfg_shift_prod SET prod_date='pending' WHERE prod_date=? AND line_code='L01'", (A,))
    await case.tick(B, 9, A)
    await case.tick(C)
    assert (await case.rows(B))[-1].gate_status != "breached"
    with sqlite3.connect(case.path) as source:
        source.execute("UPDATE mfg_shift_prod SET prod_date=? WHERE prod_date='pending'", (A,))
    await _enqueue(case, unrelated=busy)
    await case.tick(C, 9)
    row = (await case.rows(B))[-1]
    assert row.gate_status == "breached" and row.diagnosis_status == "completed"
    assert (await case.incident()).occurrence_count == 1
    assert not await case.tick(C, 10)
    assert (await case.rows(B))[-1].diagnosis_run_id == row.diagnosis_run_id
    receipts = await _receipts()
    assert len(receipts) == 2 and all(r.state == "completed" for r in receipts)


@pytest.mark.asyncio
async def test_duplicate_notice_backlog_advances_on_disk_across_days_without_extra_diagnoses(watch_case):
    case = watch_case
    await case.tick(C)
    original = (await case.rows(B))[-1]
    await _enqueue(case, related=207, period=B)
    for day_offset, expected in enumerate((100, 100, 7, 0)):
        handled = await consume_data_events(_sh_utc(C, 9) + timedelta(days=day_offset), execute_watch_check)
        assert len(handled) == expected
    receipts = await _receipts()
    assert len(receipts) == len({r.event_id for r in receipts}) == 207
    assert all(r.state == "completed" and r.lease_until is None for r in receipts)
    assert [o.id for o in await case.rows(B)] == [original.id]
    assert (await case.incident()).occurrence_count == 1


@pytest.mark.asyncio
async def test_crash_after_claim_is_retryable_and_invalid_period_cannot_check_today(watch_case):
    case = watch_case
    await _enqueue(case, related=1)
    await _enqueue(case, related=1, period="invalid")
    calls = []

    async def fail_once(*args, **kwargs):
        calls.append(kwargs["target_period"])
        raise RuntimeError("simulated interruption")

    now = _sh_utc(C, 9)
    assert not await consume_data_events(now, fail_once)
    assert calls == [A]
    assert {r.state for r in await _receipts()} == {"invalid", "claimed"}
    assert not await consume_data_events(now + timedelta(seconds=60), execute_watch_check)
    assert len(await consume_data_events(now + timedelta(minutes=3), execute_watch_check)) == 1
    assert {r.state for r in await _receipts()} == {"invalid", "completed"}
    assert len(await case.rows(A)) == 1


@pytest.mark.asyncio
async def test_concurrent_subscribers_consume_once_per_active_version(watch_case):
    import asyncio
    from app.db.models_monitoring import MetricWatch
    from app.monitoring.store import create_watch_version, transition_watch_state

    case = watch_case
    now = _sh_utc(C, 9)
    await _enqueue(case, related=3)
    batches = await asyncio.gather(*(consume_data_events(now, execute_watch_check) for _ in range(3)))
    assert sum(map(len, batches)) == 3
    async with SessionLocal() as s:
        w = await s.get(MetricWatch, case.watch)
        await create_watch_version(s, watch_id=case.watch, expected_revision=w.revision, config={}, actor="test")
        await s.refresh(w)
        await transition_watch_state(s, watch_id=case.watch, expected_revision=w.revision, target_state="paused", now=now)
        assert await consume_data_events(now, execute_watch_check) == []
        await s.refresh(w)
        await transition_watch_state(s, watch_id=case.watch, expected_revision=w.revision, target_state="shadow", version=2, now=now)
    assert len(await consume_data_events(now, execute_watch_check)) == 3
    assert await consume_data_events(now, execute_watch_check) == []
    rows = await _receipts()
    assert len(rows) == len({(r.watch_version_id, r.event_id) for r in rows}) == 6
    assert len({r.watch_version_id for r in rows}) == 2


@pytest.mark.asyncio
async def test_retry_after_corrected_period_was_committed_finishes_later_periods(watch_case, monkeypatch):
    """Interrupt inside the real cascade, after A has committed and before B can change."""
    from app.monitoring import worker

    case = watch_case
    await case.tick(C)
    original = await case.incident()
    case.change(A, 18)
    await _enqueue(case, period=A)
    now = _sh_utc(C, 9)

    async def interrupt_on_child(*args, **kwargs):
        assert kwargs["trigger_kind"] == "cascade_reeval" and kwargs["target_period"] == B
        raise RuntimeError("interrupted after the parent committed")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "execute_watch_check", interrupt_on_child)
        assert not await consume_data_events(now, execute_watch_check)
    assert (await case.rows(A))[-1].gate_status == "normal"
    assert (await case.rows(B))[-1].gate_status == "breached"
    assert [r.state for r in await _receipts()] == ["claimed"]

    assert len(await consume_data_events(now + timedelta(minutes=3), execute_watch_check)) == 1
    assert [r.state for r in await _receipts()] == ["completed"]
    assert len(await case.rows(A)) == 2
    assert [r.gate_status for r in await case.rows(B)] == ["breached", "warning"]
    incident = await case.incident()
    assert incident.id == original.id and incident.state == "retracted" and incident.occurrence_count == 0
    await _enqueue(case, period=A)
    with monkeypatch.context() as patch:
        patch.setattr(worker, "execute_watch_check", interrupt_on_child)
        assert len(await consume_data_events(now + timedelta(minutes=5), execute_watch_check)) == 1


@pytest.mark.asyncio
async def test_cascade_cursor_commits_together_with_each_child(watch_case, monkeypatch):
    from app.db.models_monitoring import MetricCascadeProgress
    from app.monitoring import worker

    case = watch_case
    await case.tick(C)
    await case.tick("2026-12-02")
    case.change(A, 18)
    await _enqueue(case, period=A)
    now = _sh_utc("2026-12-02", 8, 15)
    calls = []

    async def interrupt_after_first_child(*args, **kwargs):
        calls.append(kwargs["target_period"])
        if len(calls) == 2:
            raise RuntimeError("interrupted after the first child")
        return await execute_watch_check(*args, **kwargs)

    monkeypatch.setattr(worker, "execute_watch_check", interrupt_after_first_child)
    assert not await consume_data_events(now, execute_watch_check)
    assert calls == [B, C]
    async with SessionLocal() as s:
        pending = (await s.scalars(select(MetricCascadeProgress))).one()
        assert pending.after_period == B and pending.streak_changed
    assert len(await consume_data_events(now + timedelta(minutes=3), execute_watch_check)) == 1
    assert calls == [B, C, C]
    async with SessionLocal() as s:
        assert not await s.scalar(select(MetricCascadeProgress))
    assert (await case.incident()).state == "retracted"
