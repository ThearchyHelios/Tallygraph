"""A field review, the next business day and the distinction between a cause and a reading."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.db import base
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent
from app.monitoring import incident_status
from tests.fakes import auth_env
from tests.test_monitoring_cases import ROUTE, get_cases, review_body, reviewed_source, submit  # noqa: F401
from tests.test_observation_revisions import B, C, watch_case  # noqa: F401


async def next_day(case, day: int, *, normal: bool):
    period = date(2026, 12, day)
    current = period.isoformat()
    tomorrow = (period + timedelta(days=1)).isoformat()
    with sqlite3.connect(case.path) as db:
        db.executemany("INSERT INTO mfg_shift_prod VALUES (?,?,?,?,?,?,?,?,?,?)", [
            (f"day-{day}", current, "F01", "L01", "DAY", current + " 08:00:00+08:00",
             current + " 20:00:00+08:00", 66, 150, 180),
            (f"night-{day}", current, "F01", "L01", "NIGHT", current + " 20:00:00+08:00",
             tomorrow + " 07:30:00+08:00", 68 if normal else 50, 150, 180),
        ])
        db.executemany("INSERT INTO mfg_scrap_log VALUES (?,?,?,?,?,?,?)", [
            (f"scrap-{day}-{shift}", current, current, "F01", "L01", shift, 2)
            for shift in ("DAY", "NIGHT")
        ])
    await case.tick(tomorrow)
    row = (await case.rows(current))[-1]
    assert row.metric_value == pytest.approx((130 if normal else 112) / 180 * 100)


async def action(client, inc, name: str):
    return await client.post(f"{ROUTE}/incidents/{inc.id}/actions", json={
        "expected_revision": inc.revision, "action": name, "reason": "核对现场记录，排查其他原因",
    })


async def assert_status(client, incident_id: str, *, active: bool, review: bool):
    detail = (await client.get(f"{ROUTE}/incidents/{incident_id}")).json()
    expected = active, review, active or review
    assert (detail["is_active"], detail["needs_review"], detail["needs_followup"]) == expected
    inbox = (await client.get(f"{ROUTE}/incidents?state=needs_followup")).json()
    assert any(item["id"] == incident_id for item in inbox["items"]) == (active or review)
    async with base.SessionLocal() as db:
        status = await db.execute(select(
            incident_status.active_condition(), incident_status.review_condition(),
            incident_status.followup_condition(),
        ).where(MetricIncident.id == incident_id))
        assert tuple(status.one()) == expected


async def test_followup_pages_use_last_seen_and_id_within_selected_filters(reviewed_source):
    _, original, _ = reviewed_source
    async with base.SessionLocal() as db:
        # Increasing identifiers across dates and ties within a date expose dropped or duplicate rows.
        for i, (days, state, severity) in enumerate((
            (0, "closed", "high"),
            (0, "detected", "warning"),
            (1, "detected", "high"),
            (2, "detected", "high"),
            (2, "recovered", "high"),
            (2, "retracted", "high"),
            (2, "ongoing", "high"),
            (3, "confirmed", "high"),
        )):
            db.add(MetricIncident(
                id=f"page-{i}", episode_key=f"page-{i}", watch_id=original.watch_id,
                watch_version=original.watch_version, metric_key=original.metric_key,
                scope_hash=f"scope-{i}", scope_label="华东网点", state=state, severity=severity,
                metric_recovered=state == "recovered", last_seen_at=original.last_seen_at - timedelta(days=days),
            ))
        await db.commit()
    async with auth_env.client() as client:
        params = {"state": "needs_followup", "scope_query": "网点", "severity": "high", "limit": 2}
        for ids, more in ((["page-2", "page-6"], True), (["page-4", "page-3"], True), (["page-7"], False)):
            listing = (await client.get(f"{ROUTE}/incidents", params=params)).json()
            assert [item["id"] for item in listing["items"]] == ids
            assert listing["has_more"] == more and bool(listing["next_cursor"]) == more
            params["cursor"] = listing["next_cursor"]
        params["cursor"] = "page-0"
        assert not (await client.get(f"{ROUTE}/incidents", params=params)).json()["items"]


@pytest.mark.parametrize("entry", ["case", "direct"])
async def test_reject_keeps_same_unrecovered_episode_until_recovery(reviewed_source, entry):
    case, first, _ = reviewed_source
    async with auth_env.client() as client:
        if entry == "case":
            src, = (await get_cases(client))["sources"]
            result = await submit(client, f"/incidents/{first.id}/cases", {
                **review_body(src), "verdict": "rejected", "reason_codes": ["mix"],
                "basis": "现场记录不支持组成变化",
            })
            assert result.is_success, result.text
            draft = result.json()
            assert draft["case_type"] == "counterexample"
        else:
            result = await action(client, first, "reject")
            assert result.is_success, result.text
        current = await case.incident()
        assert current.state == "pending_review" and current.resolution_state == "rejected"
        assert not current.metric_recovered and current.closed_at is None
        await assert_status(client, first.id, active=True, review=True)
        assert (await client.get(f"{ROUTE}/watches/{case.watch}/health")).json()["open_incident_count"] == 1
        brief = (await client.get(ROUTE + "/briefing")).json()
        assert [r["id"] for r in brief["top_incidents"]] == [first.id]
        week = (await client.get(ROUTE + "/reports/weekly")).json()
        assert [r["incident_id"] for r in week["unresolved_items"]] == [first.id]
        await next_day(case, 1, normal=False)
        continued = await case.incident()
        assert continued.id == first.id and continued.occurrence_count == 2
        assert continued.first_period == B and continued.latest_period == C
        assert not continued.metric_recovered and continued.resolution_state == "rejected"
        week = (await client.get(ROUTE + "/reports/weekly")).json()
        assert not week["recurring_issues"]
        assert [r["incident_id"] for r in week["unresolved_items"]] == [first.id]
        if entry == "case":
            assert continued.latest_diagnosis_run_id != draft["source"]["run_id"]
            assert (await get_cases(client))["items"] == [draft]
        await next_day(case, 2, normal=True)
        await next_day(case, 3, normal=True)
        recovered = await case.incident()
        assert recovered.id == first.id and recovered.state == "recovered" and recovered.metric_recovered
        assert recovered.resolution_state == "rejected"
        await assert_status(client, first.id, active=False, review=True)
        assert (await client.get(f"{ROUTE}/watches/{case.watch}/health")).json()["open_incident_count"] == 0
        if entry == "case":
            assert (await get_cases(client))["items"] == [draft]
        closed = await action(client, recovered, "resolve")
        assert closed.is_success and closed.json()["state"] == "closed"
        await assert_status(client, first.id, active=False, review=False)
        assert (await action(client, await case.incident(), "reject")).status_code == 422
        if entry == "case":
            assert (await get_cases(client))["items"] == [draft]
        opened = await action(client, await case.incident(), "reopen")
        assert opened.is_success and opened.json()["metric_recovered"]
        assert opened.json()["resolution_state"] == "unverified"
        await assert_status(client, first.id, active=False, review=True)
        assert (await client.get(f"{ROUTE}/watches/{case.watch}/health")).json()["open_incident_count"] == 0
        assert not (await get_cases(client))["items"]
        rejected = await action(client, await case.incident(), "reject")
        assert rejected.is_success and rejected.json()["state"] == "recovered"
        assert rejected.json()["resolution_state"] == "rejected"
        await next_day(case, 4, normal=False)
        await next_day(case, 5, normal=False)
        async with base.SessionLocal() as db:
            episodes = list(await db.scalars(select(MetricIncident).order_by(MetricIncident.first_period)))
            assert len(episodes) == 2
            assert episodes[0].id == first.id and episodes[0].metric_recovered
            assert not episodes[1].metric_recovered and episodes[1].resolution_state == "unverified"


async def test_reopen_cannot_create_two_live_episodes(reviewed_source):
    case, first, _ = reviewed_source
    async with auth_env.client() as client:
        assert (await action(client, first, "close")).is_success
        closed = await case.incident()
        await assert_status(client, first.id, active=False, review=False)
        await next_day(case, 1, normal=False)
        result = await action(client, closed, "reopen")
        assert result.status_code == 409
        assert (await client.get(f"{ROUTE}/watches/{case.watch}/health")).json()["open_incident_count"] == 1


async def test_pinned_counterexample_drops_out_when_reviewed_reading_is_corrected(reviewed_source):
    case, first, _ = reviewed_source
    async with auth_env.client() as client:
        src, = (await get_cases(client))["sources"]
        review = await submit(client, f"/incidents/{first.id}/cases", {
            **review_body(src), "verdict": "rejected", "reason_codes": ["mix"],
        })
        assert review.is_success
        await next_day(case, 1, normal=False)
        assert (await get_cases(client))["items"] == [review.json()]
        case.change(B, 1)
        await case.tick("2026-12-02", 10, B)
        assert not (await get_cases(client))["items"]
        async with base.SessionLocal() as db:
            audit = await db.get(MetricIncidentEvent, review.json()["review_ref"])
            assert audit.observation_id == src["observation_id"] and audit.action == "reject"


async def test_confirm_then_explicit_data_issue_closure_and_reopen(reviewed_source):
    case, first, _ = reviewed_source
    path = f"{ROUTE}/incidents/{first.id}/actions"
    async with auth_env.client() as client:
        src, = (await get_cases(client))["sources"]
        confirmed = await submit(client, f"/incidents/{first.id}/cases", review_body(src))
        assert confirmed.is_success
        await assert_status(client, first.id, active=True, review=False)
        stale = await action(client, first, "reject")
        assert stale.status_code == 409
        current = await case.incident()
        closed = await client.post(path, json={
            "action": "close", "expected_revision": current.revision,
            "data_issue_flag": True, "reason": "现场确认误报，数据口径有误",
        })
        assert closed.is_success and not closed.json()["metric_recovered"]
        event, = [item for item in closed.json()["timeline"] if item["action"] == "close"]
        assert event["meta"]["data_issue_flag"] and "误报" in event["reason"]
        assert not (await get_cases(client))["items"]
        await assert_status(client, first.id, active=False, review=False)
        reopened = await action(client, await case.incident(), "reopen")
        assert reopened.is_success and reopened.json()["resolution_state"] == "unverified"
        await assert_status(client, first.id, active=True, review=True)
        await next_day(case, 1, normal=False)
        assert (await case.incident()).id == first.id


async def test_rejection_then_source_retraction_has_separate_audit(reviewed_source):
    case, first, _ = reviewed_source
    async with auth_env.client() as client:
        assert (await action(client, first, "reject")).is_success
        case.change(B, 18)
        await case.tick(C, 11, B)
        data = (await client.get(f"{ROUTE}/incidents/{first.id}")).json()
        assert data["state"] == "retracted" and data["resolution_state"] == "rejected"
        assert not data["metric_recovered"] and not data["allowed_actions"]
        assert {"retracted", "reject"} <= {item["action"] for item in data["timeline"]}
        await assert_status(client, first.id, active=False, review=False)


async def legacy_rejection(first):
    async with base.SessionLocal() as db:
        row = await db.get(MetricIncident, first.id)
        row.state = row.resolution_state = "rejected"
        db.add(MetricIncidentEvent(incident_id=row.id, action="reject", actor="engineer",
                                   request_id="original-review", from_state="pending_review",
                                   to_state="rejected", reason="原始反例"))
        await db.commit()


async def test_existing_rejection_upgrade_is_idempotent_and_retains_review(reviewed_source):
    case, first, _ = reviewed_source
    await legacy_rejection(first)
    await base.create_schema(base.engine)
    await base.create_schema(base.engine)
    migrated = await case.incident()
    assert migrated.state == "pending_review" and migrated.resolution_state == "rejected"
    assert migrated.revision == first.revision + 1
    async with auth_env.client() as client:
        detail = (await client.get(f"{ROUTE}/incidents/{first.id}")).json()
        assert [ev["reason"] for ev in detail["timeline"] if ev["action"] == "reject"] == ["原始反例"]
        notes = [ev for ev in detail["timeline"] if ev["action"] == "note" and ev["from_state"] == "rejected"]
        assert len(notes) == 1 and notes[0]["to_state"] == "pending_review"
    await next_day(case, 1, normal=False)
    assert (await case.incident()).id == first.id


async def test_upgrade_honors_recovery_reading_missed_by_old_rejection(reviewed_source):
    case, first, _ = reviewed_source
    await legacy_rejection(first)
    await next_day(case, 1, normal=True)
    await next_day(case, 2, normal=True)
    recovery = (await case.rows("2026-12-02"))[-1]
    assert recovery.gate_status == "recovered"
    assert not (await case.incident()).metric_recovered
    await base.create_schema(base.engine)
    await base.create_schema(base.engine)
    migrated = await case.incident()
    assert migrated.state == "recovered" and migrated.resolution_state == "rejected"
    assert migrated.revision == first.revision + 1
    assert migrated.latest_observation_id == recovery.id and migrated.recovered_at == recovery.observed_at
    async with auth_env.client() as client:
        await assert_status(client, first.id, active=False, review=True)


async def test_upgrade_does_not_duplicate_newer_live_episode(reviewed_source):
    case, first, _ = reviewed_source
    await legacy_rejection(first)
    await next_day(case, 1, normal=False)
    await base.create_schema(base.engine)
    await base.create_schema(base.engine)
    async with auth_env.client() as client:
        async with base.SessionLocal() as db:
            live = (await db.scalars(select(MetricIncident).where(incident_status.active_condition()))).one()
            historical = await db.get(MetricIncident, first.id)
        assert live.id != historical.id and live.latest_period == C
        assert historical.state == "rejected" and historical.revision == first.revision
        assert (await action(client, historical, "reopen")).status_code == 422
        assert [s["incident_id"] for s in (await get_cases(client))["sources"]] == [live.id]
        await assert_status(client, historical.id, active=False, review=False)
