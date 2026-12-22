"""Scheduler handoff between a verified gate and deferred evidence collection."""
import sqlite3

import pytest
from sqlalchemy import select

from app.core.artifact_store import load
from app.db.base import SessionLocal
from app.db.models_monitoring import MetricIncidentEvent, MetricWatch
from app.monitoring import worker
from app.monitoring.store import create_watch_version, transition_watch_state
from tests.test_monitoring_continuous_lifecycle import _sh_utc
from tests.test_observation_revisions import B, C, watch_case  # noqa: F401


async def _claim(case, *, seconds=5):
    async with SessionLocal() as s:
        watch = await s.get(MetricWatch, case.watch)
        version = await create_watch_version(
            s, watch_id=case.watch, expected_revision=watch.revision, actor="test",
            config={"rule": {"consecutive": 1}, "budget": {"max_seconds": seconds, "max_llm_calls": 0}},
        )
        await transition_watch_state(s, watch_id=case.watch, expected_revision=version["watch_revision"],
                                     target_state="shadow", version=2, now=_sh_utc(C, 7))
        out = await worker.execute_watch_check(
            s, watch_id=case.watch, target_period=B, run_diagnosis_inline=False, as_of_dt=_sh_utc(C),
        )
        assert out["status"] == "breached"
        oid = out["observation"]["id"]
        assert await worker.claim_specific_observation(s, oid, now=_sh_utc(C))
        return oid


@pytest.mark.asyncio
async def test_quality_loss_between_gate_and_diagnosis_does_not_mark_incident_diagnosed(watch_case):
    oid = await _claim(watch_case)
    with sqlite3.connect(watch_case.path) as source:
        affected = source.execute(
            "DELETE FROM mfg_shift_prod WHERE prod_date=? AND factory_code='F01' AND line_code='L01' AND shift_code='NIGHT'",
            (B,),
        )
        assert affected.rowcount == 1
    async with SessionLocal() as s:
        result = await worker.process_claimed_observation(s, oid, now=_sh_utc(C))
        assert result["status"] == "skipped_quality" and result["diagnosis_run_id"]
        report = load(result["diagnosis_report"]["report_artifact"])
        assert report["status"] == "blocked_by_data_quality" and report["attribution_tree"] is None
        from app.monitoring.fact_bundle import resolve_facts
        packet = await resolve_facts(s, report, run_id=result["diagnosis_run_id"])
        assert packet["context"]["observation_id"] == oid and packet["context"]["watch_version"] == 2
        assert packet["context"]["watch_id"] == watch_case.watch
        assert packet["context"]["verification"] == "blocked" and "delta" not in packet["facts"]
        incident = await watch_case.incident()
        assert incident.state == "detected" and incident.latest_diagnosis_run_id == result["diagnosis_run_id"]
        events = list(await s.scalars(select(MetricIncidentEvent).where(MetricIncidentEvent.observation_id == oid)))
        assert {e.action for e in events} == {"opened", "quality_blocked"}
        assert all("已完成自主归因" not in e.reason for e in events)
        assert result["notification"] is None


@pytest.mark.asyncio
async def test_slow_reconciliation_seals_elapsed_budget_once_without_restarting_queries(watch_case, monkeypatch):
    import asyncio
    from datetime import timedelta
    from app.db.models_monitoring import MetricObservation
    from app.monitoring import diagnose

    oid = await _claim(watch_case)
    calls = []
    run = diagnose.reconcile_metric_periods

    async def slow(*args, **kwargs):
        calls.append(kwargs["target_period"])
        result = await run(*args, **kwargs)
        await asyncio.sleep(5.5)
        return result

    monkeypatch.setattr(diagnose, "reconcile_metric_periods", slow)
    async with SessionLocal() as s:
        result = await worker.process_claimed_observation(s, oid, now=_sh_utc(C))
        assert result["status"] == "skipped_budget" and result["diagnosis_run_id"]
        report = load(result["diagnosis_report"]["report_artifact"])
        assert report["status"] == "budget_limited" and not report["reconciliation"]
        ledger = report["investigation"]
        assert ledger["stop_reason"] == "budget_timeout" and ledger["stopped_stage"] == "reconciliation"
        assert ledger["total_source_requests"] == ledger["prerequisite_queries_used"] > 0
        assert ledger["queries_used"] == 0 and ledger["llm_calls_used"] == 0
        assert not await worker.claim_specific_observation(s, oid, now=_sh_utc(C) + timedelta(minutes=5))
        obs = await s.get(MetricObservation, oid, populate_existing=True)
        assert obs.attempts == 1 and obs.lease_until is None
        assert result["notification"] is None and calls == [B]


@pytest.mark.asyncio
async def test_emergency_watchdog_does_not_release_long_lease_or_replay_budget(watch_case, monkeypatch):
    import asyncio
    from datetime import timedelta
    from types import SimpleNamespace
    from app.db.models_monitoring import MetricObservation

    oid = await _claim(watch_case, seconds=180)
    timeouts, reclaimed = [], []

    async def hung_seal(*_):
        async with SessionLocal() as other:
            reclaimed.append(await worker.claim_specific_observation(other, oid, now=_sh_utc(C) + timedelta(seconds=130)))
        await asyncio.Future()

    def short_watchdog(limit):
        timeouts.append(limit)
        return asyncio.timeout(0.5)

    monkeypatch.setattr(worker, "execute_metric_diagnosis", hung_seal)
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(timeout=short_watchdog))
    async with SessionLocal() as s:
        out = await worker.process_claimed_observation(s, oid, now=_sh_utc(C))
        assert timeouts and timeouts[0] > 180 and reclaimed == [False]
        assert out["status"] == "skipped_budget"
        obs = await s.get(MetricObservation, oid, populate_existing=True)
        assert obs.lease_until is None and obs.next_retry_at is None
        assert not obs.diagnosis_run_id and "封存超时" in obs.last_error
        assert not await worker.claim_specific_observation(s, oid, now=_sh_utc(C) + timedelta(hours=1))
