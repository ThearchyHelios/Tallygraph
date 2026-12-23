"""An earlier warning and an event in the trigger period must stay distinct."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models_monitoring import MetricObservation, MetricWatchVersion
from app.monitoring.episodes import serialize_incident
from app.monitoring.incident_timing import incident_timing
from tests.fakes import auth_env
from tests.test_monitoring_cases import ROUTE
from tests.test_monitoring_review_lifecycle import next_day
from tests.test_observation_revisions import A, B, C, watch_case  # noqa: F401


async def test_first_warning_precedes_alert_and_authorized_event(watch_case):
    await watch_case.tick(C)
    first = await watch_case.incident()
    async with auth_env.client() as client:
        detail = (await client.get(f"{ROUTE}/incidents/{first.id}")).json()
        report = (await client.get(f"{ROUTE}/checks/{first.latest_diagnosis_run_id}")).json()
        stop, = report["conclusions"]["evidenced_associations"]
        assert stop["event_type"] == "UNPLANNED_STOP" and stop["business_period"] == B
        assert stop["event_window"]["start_period"] == stop["event_window"]["end_period"] == B
        assert detail["first_period"] == B
        timing = detail["incident_timing"]
        assert timing["onset_period"] == A
        assert timing["trigger_period"] == B
        assert timing["first_detected_at"] == first.opened_at.isoformat()
        assert timing["direction"] == "down"
        assert timing["later_event_periods"] == [B]
        assert A in timing["limitation"] and B in timing["limitation"]
        brief = (await client.get(f"{ROUTE}/briefing")).json()
        assert brief["top_incidents"][0]["incident_timing"] == timing
        weekly = (await client.get(f"{ROUTE}/reports/weekly")).json()
        assert weekly["core_anomalies"][0]["incident_timing"] == timing
        assert timing["limitation"] in weekly["markdown"]
        watch_case.change(A, 18)
        await watch_case.tick(C, 10, A)
        corrected = (await client.get(f"{ROUTE}/incidents/{first.id}")).json()
        assert corrected["state"] == "retracted"
        assert corrected["incident_timing"] is None


@pytest.mark.parametrize(("field", "value"), [
    ("scope_hash", "other"), ("scope_payload", {"factory_code": "F02", "line_code": "L01"}),
    ("version", 2), ("is_replay", True), ("is_superseded", True), ("quality_status", "blocked"),
    ("gate_status", "missing_data"), ("delta_vs_expected", 10), ("consecutive_breach_count", 2),
])
async def test_ineligible_warning_cannot_backdate_alert(watch_case, field, value):
    await watch_case.tick(C)
    first = await watch_case.incident()
    warning = (await watch_case.rows(A))[-1]
    async with SessionLocal() as session:
        old = await session.get(MetricObservation, warning.id)
        setattr(old, field, value)
        await session.commit()
    async with auth_env.client() as client:
        detail = (await client.get(f"{ROUTE}/incidents/{first.id}")).json()
    timing = detail["incident_timing"]
    assert timing["trigger_period"] == B
    assert timing["onset_period"] is None and not timing["later_event_periods"]
    assert timing["limitation"] is None


async def test_gap_requires_explicit_calendar_exclusion(watch_case):
    await watch_case.tick(C)
    first = await watch_case.incident()
    warning = (await watch_case.rows(A))[-1]
    async with SessionLocal() as session:
        old = await session.get(MetricObservation, warning.id)
        old.period_end = old.period_start = "2026-11-28"
        await session.flush()
        projection = serialize_incident(first)
        assert (await incident_timing(session, projection, None))["onset_period"] is None
        version = await session.scalar(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == first.watch_id))
        version.calendar_tags = {A: "holiday"}
        await session.flush()
        timing = await incident_timing(session, projection, None)
        assert timing["onset_period"] == "2026-11-28"
        assert not timing["later_event_periods"]


async def test_continuation_keeps_original_dates_without_borrowing_earlier_evidence(watch_case):
    await watch_case.tick(C)
    first = await watch_case.incident()
    await next_day(watch_case, 1, normal=False)
    async with auth_env.client() as client:
        detail = (await client.get(f"{ROUTE}/incidents/{first.id}")).json()
        current = (await client.get(f"{ROUTE}/checks/{detail['latest_diagnosis_run_id']}")).json()
    assert current["target_period"] == C
    assert not current["conclusions"]["evidenced_associations"]
    timing = detail["incident_timing"]
    assert timing["onset_period"] == A and timing["trigger_period"] == B
    assert timing["first_detected_at"] == first.opened_at.isoformat()
    assert not timing["later_event_periods"] and not timing["limitation"]


async def test_no_temporal_claim_for_hidden_replaced_out_of_scope_or_out_of_window_event(watch_case):
    await watch_case.tick(C)
    first = await watch_case.incident()
    async with auth_env.client() as client:
        report = (await client.get(f"{ROUTE}/checks/{first.latest_diagnosis_run_id}")).json()
    stop, = report["conclusions"]["evidenced_associations"]
    invalid_events = [
        {"full_object_scope": {"factory_code": "F02", "line_code": "L01"}},
        {"business_period": "2026-12-01"}, {"event_window": {}},
        {"business_period": A, "event_window": {**stop["event_window"], "start_period": A}},
    ]
    candidates = [
        None, {**report, "verified_claims": []}, {**report, "supersession": {"current": False}},
        {**report, "field_review": {"incident_id": "other"}},
    ]
    candidates.extend({**report, "conclusions": {"evidenced_associations": [{**stop, **change}]}}
                      for change in invalid_events)
    async with SessionLocal() as session:
        for candidate in candidates:
            timing = await incident_timing(session, serialize_incident(first), candidate)
            assert not timing["later_event_periods"] and not timing["limitation"]
