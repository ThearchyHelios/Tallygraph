"""Reproduce a local source outage and backfill without manufacturing result rows."""
from datetime import datetime
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.models_monitoring import MetricIncident

from app.db import base
from tests.fakes import auth_env
from tests.test_monitoring_continuous_lifecycle import _sh_utc
from tests.test_monitoring_runtime_snapshot import PATH as SNAPSHOT
from tests.test_observation_revisions import A, B, C, watch_case  # noqa: F401
from tests.test_snapshot_cli import analyze


@pytest.fixture(autouse=True)
def local_clock(monkeypatch):
    class Clock(datetime):
        instant = _sh_utc(C, 7)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    monkeypatch.setattr(base, "datetime", Clock)
    return Clock


async def test_export_reconnect_same_reading_and_repair_two_periods(tmp_path, watch_case, local_clock):
    case = watch_case
    results = {}
    async with auth_env.client() as client:
        async def capture(name):
            response = await client.get(SNAPSHOT, params={"days": 7})
            assert response.is_success, response.text[:70]
            data = response.json()
            rc, explanation = analyze(tmp_path, data)
            assert rc == 0
            for secret in (case.watch, case.source, "mfg_shift", "L01", "F01", "62.22", "2026-11-30"):
                assert secret not in response.text and secret not in explanation
            results[name] = (data, explanation)
            return data

        async def source(enabled, hour):
            local_clock.instant = _sh_utc(C, hour)
            changed = await client.patch(f"/api/datasources/{case.source}", json={"enabled": enabled})
            assert changed.is_success and changed.json()["enabled"] is enabled
            await case.tick(C, hour, B)

        local_clock.instant = _sh_utc(C, 8)
        await case.tick(C)
        original = (await case.rows(B))[-1]
        assert original.diagnosis_run_id
        normal = await capture("normal")
        assert normal["observations"]["gate"]["breached"] == 1 and normal["recent_reports"]
        await source(False, 9)
        fault = await capture("fault")
        assert fault["observations"]["gate"]["source_unavailable"] == 1
        await source(True, 10)
        assert (await case.rows(B))[-1].diagnosis_run_id == original.diagnosis_run_id
        # Amend A and re-evaluate B. Then restore its original value and re-evaluate again.
        for hour, delta, expected in [(11, 18, "warning"), (12, -18, "breached")]:
            local_clock.instant = _sh_utc(C, hour)
            case.change(A, delta)
            await case.tick(C, hour, A)
            assert (await case.rows(B))[-1].gate_status == expected
        # Export a linked success for a second disconnect after those revisions.
        await source(False, 13)
        await source(True, 14)
        recovered = await capture("recovered")
        assert "source_unavailable" not in recovered["observations"]["gate"]
        assert recovered["diagnostics"]["history"] == {"prior_blocks": 2, "linked_success": 1, "conflicts": 0}
        assert not recovered["current"]["watch_errors"]
        async with base.SessionLocal() as session:
            incidents = list(await session.scalars(select(MetricIncident).where(MetricIncident.watch_id == case.watch)))
            assert sum(i.state == "retracted" for i in incidents) == 1
            assert [i.occurrence_count for i in incidents if i.state != "retracted"] == [1]
        assert "匿名计数对照" in analyze(tmp_path, fault, recovered)[1]
        if os.getenv("AGENTLAB_SNAPSHOT_EVIDENCE"):
            folder = Path(os.environ["AGENTLAB_SNAPSHOT_EVIDENCE"])
            folder.mkdir(parents=True, exist_ok=True)
            for name, (data, explanation) in results.items():
                (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                (folder / f"{name}.txt").write_text(explanation)
