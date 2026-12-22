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
        incident = await watch_case.incident()
        assert incident.state == "detected" and incident.latest_diagnosis_run_id == result["diagnosis_run_id"]
        events = list(await s.scalars(select(MetricIncidentEvent).where(MetricIncidentEvent.observation_id == oid)))
        assert {e.action for e in events} == {"opened", "quality_blocked"}
        assert all("已完成自主归因" not in e.reason for e in events)
        assert result["notification"] is None
