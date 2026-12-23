"""Business revision regressions. Only upstream input and trigger rows are changed."""
from __future__ import annotations

from datetime import timedelta
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.db.base import SessionLocal, new_id
from app.db.models import Artifact, DataSource
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricObservation, MetricWatch
from app.main import app
from app.monitoring.store import transition_watch_state
from app.monitoring.worker import monitoring_scheduler_tick
from tests.appdb import isolated_sqlite_app_db
from tests.test_monitoring_check_sheet import (
    MFG_RECONCILE_SPEC, _build_mfg_edge_sqlite, _register_mfg_metric_and_factors,
)
from tests.test_monitoring_continuous_lifecycle import TriggerEvent, _sh_utc

A, B, C = "2026-11-29", "2026-11-30", "2026-12-01"


class WatchCase:
    def __init__(self, path, source, watch):
        self.path, self.source, self.watch = path, source, watch

    def change(self, period, delta):
        with sqlite3.connect(self.path) as db:
            changed = db.execute(
                "UPDATE mfg_shift_prod SET gross_qty=gross_qty+? WHERE prod_date=? "
                "AND factory_code='F01' AND line_code='L01' AND shift_code='NIGHT'", (delta, period),
            )
            assert changed.rowcount == 1

    async def tick(self, day, hour=8, period=None):
        now = _sh_utc(day, hour)
        if period:
            async with SessionLocal() as s:
                s.add(TriggerEvent(id=new_id(), event="table.version", subject_id=self.source,
                                   payload={"period_end": period}, occurred_at=now - timedelta(minutes=1)))
                await s.commit()
        return await monitoring_scheduler_tick(now=now)

    async def rows(self, period):
        async with SessionLocal() as s:
            rows = list(await s.scalars(select(MetricObservation).where(
                MetricObservation.watch_id == self.watch, MetricObservation.period_end == period,
            ).order_by(MetricObservation.observed_at, MetricObservation.created_at)))
            assert len([r for r in rows if not r.is_superseded]) == 1
            assert not rows[-1].is_superseded
            for prior, current in zip(rows, rows[1:]):
                assert prior.is_superseded and current.supersedes_id == prior.id
            return rows

    async def incident(self):
        async with SessionLocal() as s:
            return (await s.scalars(select(MetricIncident).where(MetricIncident.watch_id == self.watch))).one()


@pytest.fixture
async def watch_case(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        path = tmp_path / "synthetic.db"
        _build_mfg_edge_sqlite(path)
        source, key = await _register_mfg_metric_and_factors(session, path)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
            async def request(method, route, **kwargs):
                response = await client.request(method, route, **kwargs)
                assert response.is_success, response.text
                return response.json()

            report = await request("POST", "checks?background=false", json={
                "metric_key": key, "scope": {"factory_code": "F01", "line_code": "L01"},
                "base_period": "2026-11-23", "target_period": B, "mode": "check",
                "reconcile_spec": MFG_RECONCILE_SPEC,
            })
            rid = report["diagnosis_run_id"]
            cfg = (await request("GET", f"checks/{rid}/watch-draft"))["draft_config"]
            cfg.update(schedule={"cron": "0 8 * * *", "on_data_update": True}, notifications=[],
                       budget={"investigation_mode": "deterministic", "max_llm_calls": 0, "max_queries": 12})
            draft = await request("POST", "watches", json={
                "metric_key": key, "name": "修订复算", "draft_config": cfg, "from_check_run_id": rid,
            })
            wid = draft["id"]
            await request("POST", f"watches/{wid}/versions", json={"expected_revision": draft["revision"]})
            async with SessionLocal() as s:
                w = await s.get(MetricWatch, wid)
                await transition_watch_state(s, watch_id=wid, expected_revision=w.revision,
                                             target_state="shadow", version=1, reason="test", now=_sh_utc(A, 7))
            case = WatchCase(path, source, wid)
            case.change(A, -18)
            await case.tick(A)
            await case.tick(B)
            assert (await case.rows(A))[-1].gate_status == "warning"
            yield case


@pytest.mark.asyncio
async def test_return_to_equal_inputs_publishes_a_new_revision_but_retransmission_does_not(watch_case):
    case = watch_case
    case.change(A, 18)
    await case.tick(B, 9, A)
    case.change(A, -18)
    await case.tick(B, 10, A)
    await case.tick(B, 11, A)
    rows = await case.rows(A)
    assert [r.gate_status for r in rows] == ["warning", "normal", "warning"]
    assert len({r.input_digest for r in rows}) == 3
    assert rows[0].metric_value == rows[2].metric_value
    await case.tick(C)
    obs = (await case.rows(B))[-1]
    assert obs.gate_status == "breached" and obs.consecutive_breach_count == 2
    assert obs.diagnosis_status == "completed" and obs.diagnosis_run_id


@pytest.mark.asyncio
async def test_amend_twice_then_retract_sole_breach_preserves_evidence(watch_case):
    case = watch_case
    await case.tick(C)
    original = await case.incident()
    for hour in (9, 10):
        case.change(B, 1)
        await case.tick(C, hour, B)
        amended = await case.incident()
        assert amended.id == original.id and amended.occurrence_count == 1
    rows = await case.rows(B)
    assert len(rows) == 3
    assert all(r.diagnosis_status == "completed" for r in rows)
    case.change(B, 16)
    await case.tick(C, 11, B)
    inc = await case.incident()
    assert inc.state == "retracted" and inc.occurrence_count == 0
    assert inc.recovered_at is None and not inc.metric_recovered
    assert inc.resolution_state == original.resolution_state and inc.latest_diagnosis_run_id is None
    async with SessionLocal() as s:
        events = list(await s.scalars(select(MetricIncidentEvent).where(MetricIncidentEvent.incident_id == inc.id)))
        assert any(e.action == "retracted" and e.reason for e in events)
        runs = set(await s.scalars(select(Artifact.run_id).where(Artifact.kind == "diagnosis_report")))
        assert all(r.diagnosis_run_id in runs for r in rows)


@pytest.mark.asyncio
async def test_outage_reconnect_reuses_diagnosis_without_leaving_an_active_error(watch_case):
    case = watch_case
    await case.tick(C)
    first = (await case.rows(B))[-1]
    for hour, enabled in [(9, False), (10, True)]:
        async with SessionLocal() as s:
            (await s.get(DataSource, case.source)).enabled = enabled
            await s.commit()
        await case.tick(C, hour, B)
    rows = await case.rows(B)
    assert [o.gate_status for o in rows] == ["breached", "source_unavailable", "breached"]
    assert rows[-1].diagnosis_run_id == first.diagnosis_run_id and first.diagnosis_run_id
    assert (await case.incident()).occurrence_count == 1
    async with SessionLocal() as s:
        assert not (await s.get(MetricWatch, case.watch)).last_error


@pytest.mark.asyncio
async def test_correcting_previous_period_retracts_and_restores_subsequent_breach(watch_case):
    case = watch_case
    await case.tick(C)
    original = await case.incident()
    case.change(A, 18)
    await case.tick(C, 9, A)
    revised = (await case.rows(B))[-1]
    assert revised.gate_status == "warning" and revised.consecutive_breach_count == 1
    assert (await case.incident()).state == "retracted"
    case.change(A, -18)
    await case.tick(C, 10, A)
    restored = (await case.rows(B))[-1]
    assert restored.gate_status == "breached" and restored.consecutive_breach_count == 2
    async with SessionLocal() as s:
        incidents = list(await s.scalars(select(MetricIncident).where(MetricIncident.watch_id == case.watch)))
        live = [i for i in incidents if i.state != "retracted"]
        assert len(live) == 1 and live[0].occurrence_count == 1
        assert live[0].latest_observation_id == restored.id
        assert await s.get(MetricIncident, original.id)


@pytest.mark.asyncio
async def test_simultaneous_correction_preserves_human_evidence_and_removes_open_counts(watch_case):
    import asyncio
    from app.monitoring.episodes import apply_incident_action
    from app.monitoring.reporting import build_monitoring_briefing, build_weekly_report
    from app.monitoring.store import get_watch_health
    from app.monitoring.worker import execute_watch_check

    case = watch_case
    await case.tick(C)
    inc = await case.incident()
    async with SessionLocal() as s:
        await apply_incident_action(
            s, incident_id=inc.id, expected_revision=inc.revision, action="confirm", reason="现场复核",
            actor="reviewer", root_cause_note="已核实记载", evidence_refs=[inc.latest_diagnosis_run_id],
        )
    case.change(B, 18)

    async def submit():
        async with SessionLocal() as s:
            return await execute_watch_check(s, watch_id=case.watch, target_period=B, as_of_dt=_sh_utc(C, 9),
                                             run_diagnosis_inline=False)

    replies = await asyncio.gather(submit(), submit(), submit())
    assert sum(r["deduplicated"] for r in replies) == 2
    assert len(await case.rows(B)) == 2
    current = await case.incident()
    assert current.state == "retracted" and current.resolution_state == "confirmed"
    assert current.investigation_summary["human_feedback"][0]["root_cause_note"] == "已核实记载"
    async with SessionLocal() as s:
        assert not (await get_watch_health(s, case.watch))["open_incident_count"]
        assert not (await build_monitoring_briefing(s))["summary_counts"]["pending_review_count"]
        assert not (await build_weekly_report(s))["core_anomalies"]


@pytest.mark.asyncio
async def test_confirmed_cause_still_needs_recovery_on_all_surfaces(watch_case):
    await watch_case.tick(C)
    incident = await watch_case.incident()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
        result = await client.post(f"incidents/{incident.id}/actions", json={
            "expected_revision": incident.revision, "action": "confirm", "reason": "已核实，仍未恢复",
            "root_cause_note": "现场记录已核对", "evidence_refs": [f"run:{incident.latest_diagnosis_run_id}"],
        })
        assert result.is_success, result.text
        assert result.json()["resolution_state"] == "confirmed" and not result.json()["metric_recovered"]
        assert (await client.get(f"watches/{watch_case.watch}/health")).json()["open_incident_count"] == 1
        brief = (await client.get("briefing")).json()
        assert brief["summary_counts"]["pending_review_count"] == 0
        assert [item["id"] for item in brief["top_incidents"]] == [incident.id]
        report = (await client.get("reports/weekly")).json()
        assert [item["incident_id"] for item in report["unresolved_items"]] == [incident.id]
        assert not report["recovered_incidents"]
        exported = (await client.get("reports/weekly?format=markdown")).text
        assert "运行平稳" not in exported and "仍在持续" in exported

        closed = await client.post(f"incidents/{incident.id}/actions", json={
            "expected_revision": result.json()["revision"], "action": "close", "reason": "结束跟踪",
        })
        assert closed.is_success, closed.text
        assert not (await client.get("briefing")).json()["top_incidents"]
        report = (await client.get("reports/weekly")).json()
        assert not report["unresolved_items"] and not report["recovered_incidents"]
        assert "运行平稳" not in report["markdown"]


@pytest.mark.asyncio
async def test_weekly_counts_and_comparison_use_distinct_business_windows(watch_case):
    await watch_case.tick(C)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/monitoring/") as client:
        async def record(day):
            out = await client.post(f"watches/{watch_case.watch}/check", json={"target_period": day})
            assert out.is_success, out.text
            return out.json()["status"]

        assert await record("2026-11-01") == "missing_data"
        report = (await client.get("reports/weekly?days=1")).json()
        assert report["period_from"] == report["period_to"] == B
        row, = report["overall_changes"]
        assert row["observations_count"] == 1 and row["quality_blocked_count"] == 0
        assert row["breach_count"] == 1 and row["period_avg"] == row["latest_value"]
        assert row["prior_period_avg"] == round((await watch_case.rows(A))[-1].metric_value, 2)
        assert report["data_quality_issues"] == []
        assert "2026-11-01" not in (await client.get("reports/weekly?days=1&format=markdown")).text
        assert "2026-11-01" in (await client.get("reports/weekly?days=14&format=markdown")).text

        # A missing latest period must not silently borrow a measurement or breach from the prior window.
        assert await record("2027-02-01") == "missing_data"
        report = (await client.get("reports/weekly?days=1")).json()
        row, = report["overall_changes"]
        assert row["period_avg"] is None and row["prior_period_avg"] is not None
        assert row["breach_count"] == 0 and row["quality_blocked_count"] == 1
        assert not report["core_anomalies"] and len(report["unresolved_items"]) == 1

        # Explicit historical dates must not be ignored or borrow from the latest window.
        route = f"reports/weekly?start_period={B}"
        assert (await client.get(route)).status_code == 422
        assert (await client.get(route + f"&end_period={A}")).status_code == 422
        past = (await client.get(route + f"&end_period={B}")).json()
        assert past["period_from"] == past["period_to"] == B
        assert past["overall_changes"][0]["breach_count"] == 1 and not past["data_quality_issues"]
        assert len(past["core_anomalies"]) == 1 and len(past["standalone_checks"]) == 1
        absent = (await client.get(f"reports/weekly?start_period={A}&end_period={A}")).json()
        assert not absent["core_anomalies"] and not absent["standalone_checks"]
