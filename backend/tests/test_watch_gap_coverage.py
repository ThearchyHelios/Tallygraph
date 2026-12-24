"""Real watch creation → missed cron fires → catch-up, with isolated synthetic source rows."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import timedelta
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models_monitoring import MetricObservation, MetricWatch
from app.main import app
from app.monitoring import worker
from app.monitoring.store import transition_watch_state
from tests.test_monitoring_continuous_lifecycle import _sh_utc
from tests.test_observation_revisions import B, C, watch_case  # noqa: F401

D = "2026-12-02"


def add_third_low_period(case):
    # Continue the 11/29 and 11/30 losses with a third 112/180 reading from production + scrap.
    with closing(sqlite3.connect(case.path)) as src, src:
        src.executemany("INSERT INTO mfg_shift_prod VALUES (?,?,?,?,?,?,?,?,?,?)", [
            ("PA", C, "F01", "L01", "DAY", C + " 08:00:00+08:00", C + " 20:00:00+08:00", 66., 150., 180.),
            ("PB", C, "F01", "L01", "NIGHT", C + " 20:00:00+08:00", D + " 07:30:00+08:00", 50., 150., 180.),
        ])
        src.executemany("INSERT INTO mfg_scrap_log VALUES (?,?,?,?,?,?,?)", [
            ("SA", C, C, "F01", "L01", "DAY", 2.), ("SB", C, C, "F01", "L01", "NIGHT", 2.),
        ])


async def health(case):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
        response = await client.get(f"watches/{case.watch}/health")
        assert response.is_success, response.text
        return response.json()


@pytest.mark.asyncio
async def test_default_schedule_recovers_missed_breach_once_across_two_workers(watch_case):
    case = watch_case
    add_third_low_period(case)
    # No scheduler on Dec 1. On Dec 2 only one concurrent worker should own both due dates.
    runs = await asyncio.gather(case.tick(D), case.tick(D))
    assert sum(f"watch:{case.watch}" in result for result in runs) == 1
    assert not await case.tick(D)
    missed, = await case.rows(B)
    latest, = await case.rows(C)
    assert (missed.trigger_kind, missed.gate_status, missed.consecutive_breach_count) == ("gap_backfill", "breached", 2)
    assert missed.observed_at == _sh_utc(D) and missed.trigger_ref == f"cron:{_sh_utc(C, 8, 0).isoformat()}"
    assert (latest.trigger_kind, latest.gate_status, latest.consecutive_breach_count) == ("scheduled", "breached", 3)
    assert (await case.incident()).occurrence_count == 2
    report = await health(case)
    assert report["healthy"] and report["schedule_coverage"]["backfilled_periods"] == 1
    assert report["schedule_coverage"]["last_period"] == C


@pytest.mark.asyncio
async def test_long_outage_resumes_from_durable_pending_period(watch_case):
    case = watch_case
    await case.tick("2026-12-20")
    report = await health(case)
    assert not report["healthy"]
    coverage = report["schedule_coverage"]
    assert coverage["state"] == "pending" and coverage["pending_from"] == "2026-12-14"
    assert coverage["backfilled_periods"] == 14
    await case.tick("2026-12-20")
    report = await health(case)
    assert report["schedule_coverage"]["state"] == "complete"
    assert report["schedule_coverage"]["backfilled_periods"] == 19
    assert report["total_observations"] == 22
    assert report["quality_blocked_count"] > 0 and not report["healthy"]
    assert not await case.tick("2026-12-20")


@pytest.mark.asyncio
async def test_worker_dies_after_publication_and_retry_reuses_it(watch_case, monkeypatch):
    case = watch_case
    add_third_low_period(case)
    original = worker.execute_watch_check

    async def interrupted(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("crash between publication and checkpoint")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "execute_watch_check", interrupted)
        await case.tick(D)
    report = await health(case)
    assert not report["healthy"]
    assert report["schedule_coverage"]["pending_from"] == B
    assert not await case.tick(D)
    await worker.monitoring_scheduler_tick(_sh_utc(D) + timedelta(minutes=2))
    assert len(await case.rows(B)) == len(await case.rows(C)) == 1
    assert (await case.incident()).occurrence_count == 2
    assert (await health(case))["healthy"]


@pytest.mark.asyncio
async def test_explicit_pause_does_not_create_due_periods(watch_case):
    case = watch_case
    async with SessionLocal() as session:
        watch = await session.get(MetricWatch, case.watch)
        await transition_watch_state(session, watch_id=case.watch, expected_revision=watch.revision,
                                     target_state="paused", reason="off", now=_sh_utc(C, 7))
        assert not await case.tick(C)
        await transition_watch_state(session, watch_id=case.watch, expected_revision=watch.revision,
                                     target_state="shadow", reason="on", now=_sh_utc(D, 7))
    await case.tick(D)
    async with SessionLocal() as session:
        assert not await session.scalar(select(MetricObservation.id).where(
            MetricObservation.watch_id == case.watch, MetricObservation.period_end == B,
        ))
    assert (await case.rows(C))[-1].trigger_kind == "scheduled"


async def variant(case, activation_day, *, replace=False, **changes):
    """Save a user-editable version through HTTP. Only activation needs the controlled clock."""
    async with SessionLocal() as session:
        original = await session.get(MetricWatch, case.watch)
        wid, rev = original.id, original.revision
        if not replace:
            await transition_watch_state(session, watch_id=wid, expected_revision=rev,
                                         target_state="paused", reason="switch", now=_sh_utc(C, 7))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
        if not replace:
            response = await client.post("watches", json={
                "name": "排期验收", "metric_key": original.metric_key, "draft_config": original.draft_config,
            })
            assert response.is_success, response.text
            wid, rev = response.json()["id"], response.json()["revision"]
        response = await client.post(f"watches/{wid}/versions", json={"expected_revision": rev, "config": changes})
        assert response.is_success, response.text
        version = response.json()["version"]
    async with SessionLocal() as session:
        watch = await session.get(MetricWatch, wid)
        await transition_watch_state(session, watch_id=wid, expected_revision=watch.revision, version=version,
                                     target_state="shadow", reason="activate", now=_sh_utc(activation_day, 7))
    case.watch = wid


@pytest.mark.asyncio
async def test_first_fires_calendar_and_every_minute_schedule(watch_case):
    case = watch_case
    # Friday and Tuesday are due. The first Tuesday check looks back to Friday,
    # because the weekend and Monday were explicitly non-working.
    await variant(case, "2026-11-27", calendar_ref="workdays_mon_fri", calendar_tags={B: "holiday"},
                  schedule={"cron": "* * * * *"})
    await case.tick(C)
    report = await health(case)
    coverage = report["schedule_coverage"]
    assert coverage["state"] == "complete"
    assert coverage["skipped_periods"] == 3
    assert {row["period"] for row in coverage["items"] if row["kind"] == "skipped" and row["reason"]} == {
        "2026-11-28", "2026-11-29", B,
    }
    assert report["total_observations"] == 2
    assert (await case.rows("2026-11-26"))[-1].trigger_kind == "gap_backfill"
    assert (await case.rows("2026-11-27"))[-1].trigger_kind == "scheduled"
    # A later intraday fire remains eligible but neither recovers the same gap nor duplicates a subject.
    await case.tick(C, 9)
    assert (await health(case))["schedule_coverage"]["total_records"] == 5
    assert len(await case.rows("2026-11-27")) == 1


@pytest.mark.asyncio
async def test_first_missed_period_for_every_frozen_subject(watch_case):
    case = watch_case
    await variant(case, B, scope={"factory_code": "F01"},
                  monitoring_target={"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True})
    await case.tick(C)
    report = await health(case)
    coverage = report["schedule_coverage"]
    by_day = {day: [row for row in coverage["items"] if row["period"] == day] for day in ("2026-11-29", B)}
    assert len(by_day[B]) == len(by_day["2026-11-29"]) == 3
    assert {row["scope_hash"] for row in by_day[B]} == {row["scope_hash"] for row in by_day["2026-11-29"]}
    assert all(row["kind"] == "gap_backfill" and row["gate_status"] for row in by_day["2026-11-29"])
    assert {row["gate_status"] for row in by_day[B]} == {"normal", "warning", "breached"}
    assert report["total_observations"] == 6 and report["open_incident_count"] == 1
    assert coverage["backfilled_periods"] == 1


@pytest.mark.asyncio
async def test_changing_rule_never_fills_old_version_due_dates(watch_case):
    case = watch_case
    add_third_low_period(case)
    await variant(case, D, replace=True, rule={"consecutive": 3, "auto_backfill_gaps": True})
    await case.tick(D)
    report = await health(case)
    assert report["active_version"] == 2
    assert report["total_observations"] == 1
    assert report["schedule_coverage"]["backfilled_periods"] == 0
    current, = await case.rows(C)
    assert current.version == 2 and current.consecutive_breach_count == 1
    async with SessionLocal() as session:
        assert not await session.scalar(select(MetricObservation.id).where(
            MetricObservation.watch_id == case.watch, MetricObservation.period_end == B,
        ))


@pytest.mark.asyncio
async def test_lease_expiry_allows_takeover_and_fences_old_publication(watch_case):
    from app.monitoring.schedule_coverage import ScheduleClaim, check_claim

    case = watch_case
    async with SessionLocal() as session:
        watch = await session.get(MetricWatch, case.watch)
        abandoned = ScheduleClaim(case.watch, watch.active_version, watch.revision, "abandoned", _sh_utc(C))
        due = watch.next_check_at
    assert await abandoned.acquire(due)
    assert not await case.tick(C)
    assert (await health(case))["schedule_coverage"]["state"] == "checking"
    handled = await worker.monitoring_scheduler_tick(_sh_utc(C) + timedelta(minutes=2))
    assert f"watch:{case.watch}" in handled and len(await case.rows(B)) == 1
    async with SessionLocal() as session:
        session.info["metric_schedule_claim"] = abandoned
        with pytest.raises(ValueError, match="接管"):
            await check_claim(session, case.watch)
    assert (await health(case))["healthy"]


@pytest.mark.asyncio
async def test_bounded_failures_leave_explicit_unresolved_period(watch_case, monkeypatch):
    case = watch_case
    attempts = []

    async def unavailable(*args, **kwargs):
        attempts.append(kwargs["target_period"])
        raise RuntimeError("execution could not start")

    monkeypatch.setattr(worker, "execute_watch_check", unavailable)
    for hour in range(8, 13):
        await case.tick(C, hour)
    assert attempts == [B, B, B]
    report = await health(case)
    coverage = report["schedule_coverage"]
    assert not report["healthy"] and coverage["state"] == "failed"
    assert coverage["pending_from"] == B and "重新补查" in coverage["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("per_object", [False, True])
async def test_retry_exhausted_schedule_preserves_due_date_and_subjects(watch_case, monkeypatch, per_object):
    case = watch_case
    if per_object:
        await variant(case, B, scope={"factory_code": "F01"},
                      monitoring_target={"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True})
    else:
        add_third_low_period(case)
    first_period, restore_day = ("2026-11-29", C) if per_object else (B, D)
    attempts = []

    async def broken(*args, **kwargs):
        attempts.append(kwargs["target_period"])
        raise RuntimeError("temporary execution error")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "execute_watch_check", broken)
        for hour in range(8, 13):
            await case.tick(restore_day, hour)
    assert attempts == [first_period] * 3
    before = await health(case)
    assert before["schedule_coverage"]["pending_from"] == first_period
    assert before["schedule_coverage"]["retry_available"]
    assert not await case.tick(restore_day, 13)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
        watch = (await client.get(f"watches/{case.watch}")).json()
        payload = {"expected_revision": watch["revision"], "version": watch["active_version"],
                   "state": watch["state"], "reason": f"从 {first_period} 重新补查"}
        response = await client.post(f"watches/{case.watch}/state", json=payload)
        assert response.is_success, response.text
        stale = await client.post(f"watches/{case.watch}/state", json=payload)
        assert stale.status_code == 409
    queued = await health(case)
    assert not queued["healthy"] and not queued["schedule_coverage"]["retry_available"]
    assert queued["next_check_at"] == before["next_check_at"]
    assert queued["schedule_coverage"]["pending_from"] == first_period
    assert f"watch:{case.watch}" in await case.tick(restore_day, 14)
    assert not await case.tick(restore_day, 15)
    report = await health(case)
    coverage = report["schedule_coverage"]
    assert coverage["state"] == "complete" and coverage["backfilled_periods"] == 1
    assert len([row for row in coverage["items"] if row["period"] == first_period]) == (3 if per_object else 1)
    assert report["open_incident_count"] == 1


@pytest.mark.asyncio
async def test_reconnecting_source_reconciles_every_missing_object(watch_case):
    from app.db.models import DataSource
    from app.monitoring.store import get_watch_health

    case = watch_case
    await variant(case, B, scope={"factory_code": "F01"},
                  monitoring_target={"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True})
    async with SessionLocal() as session:
        (await session.get(DataSource, case.source)).enabled = False
        await session.commit()
    await case.tick(B)
    async with SessionLocal() as session:
        down = await get_watch_health(session, case.watch)
        assert not down["healthy"]
        assert down["schedule_coverage"]["missing_records"] == 3
        (await session.get(DataSource, case.source)).enabled = True
        await session.commit()
    await case.tick(B, 9, period="2026-11-29")
    restored = await health(case)
    assert restored["healthy"] and restored["quality_blocked_count"] == 0
    coverage = restored["schedule_coverage"]
    assert coverage["missing_records"] == 0 and coverage["total_records"] == 3
    assert all(item["gate_status"] and item["checked_at"] for item in coverage["items"])
