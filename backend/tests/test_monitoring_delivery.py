"""Watch delivery runs the real message builder, signing, HTTP client and receipt handling offline."""
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import NotifyDelivery
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricWatch, MetricWatchVersion
from app.monitoring.notifications import evaluate_and_dispatch_notification
from app.notify import core
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_monitoring_channels import ENDPOINT, EVENT, add_channel, reference
from tests.test_watch_channel_access import WATCHES, create


def independent(scene):
    count = scene[0] == "subscriptions"
    return dict(fact_table="facts", period_column="biz_day", valid_filter_sql="eligible = 1",
                measure=dict(kind="distinct_count" if count else "sum", column="visitor" if count else "amount"))


@pytest.fixture
def sent(monkeypatch):
    messages = []

    def receiver(request):
        messages.append(request)
        return httpx.Response(400 if request.url.path == "/reject" else 200, json={})

    monkeypatch.setattr(core, "_transport", httpx.MockTransport(receiver))
    now = datetime(2026, 12, 22, 8, tzinfo=timezone.utc)
    monkeypatch.setattr("app.monitoring.store.utcnow", lambda: now)
    monkeypatch.setattr("app.db.base.utcnow", lambda: now)
    return messages


async def prepare(session, client, scene, *, n=1, threshold=1):
    from app.core.crypto import encrypt

    for index, path in enumerate(["/private", "/reject", "/never-send"]):
        await add_channel(session, f"值班组{index}", url=encrypt("https://example.invalid" + path))
    await session.commit()
    options = (await client.get(ENDPOINT)).json()["items"]
    cfg = dict(reconcile_spec=independent(scene), require_verified_trust=True,
               baseline={"kind": "fixed_threshold"},
               rule=dict(direction="up", op="gte", value=threshold, recover_value=threshold - 1, consecutive=1, recover_periods=1))
    created = await create(client, [reference(row) for row in options[:n]], **cfg)
    assert created.status_code == 201, created.text
    path = WATCHES + "/" + created.json()["id"]
    version = await client.post(path + "/versions", json=dict(expected_revision=1))
    assert version.status_code == 201, version.text
    shadow = await client.post(path + "/state", json=dict(expected_revision=2, state="shadow", version=1))
    assert shadow.is_success, shadow.text
    preview = (await client.get(path + "/activation?version=1")).json()
    assert preview["allowed"] and preview["notification_eligible"], preview
    assert preview["eligible_channels"] == [row["name"] for row in options[:n]]
    request = dict(expected_revision=3, state="active", version=1)
    assert (await client.post(path + "/state", json=request)).status_code == 409
    activated = await client.post(path + "/state", json=dict(request, activation_receipt=preview["receipt"]))
    assert activated.status_code == 200, activated.text
    return path, options


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_only_selected_channels_get_minimal_verified_alert_and_retry_never_duplicates(iso_env, scene, sent):
    session, _, _ = iso_env
    await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (_, _, builder, *_):
        path, options = await prepare(session, builder, scene, n=2)
        assert sent == []
        check = dict(target_period="2026-12-21", run_diagnosis_inline=False)
        first = await builder.post(path + "/check", json=check)
        assert first.is_success, first.text
        body = first.json()
        assert body["notifications_sent"] == 1, first.text
        assert body["notification"]["channels_attempted"] == 2
        assert body["notification"]["channels_delivered"] == 1
        assert [r.url.path for r in sent] == ["/private", "/reject"]
        assert (await builder.post(path + "/check", json=check)).json()["notifications_sent"] == 0
        assert len(sent) == 2
        for request in sent:
            assert request.headers.get(core.SIGNATURE_HEADER)
            message = json.loads(request.content)
            assert message["event"] == EVENT and message["status"] == "attention"
            assert message["subject"] == {"incident_id": body["incident_id"]}
            assert all(secret not in str(message) for secret in (
                scene[1], "确认异常后提醒", "facts", "visitor", "amount", "eligible", "SELECT", "do-not-project"))
        receipts = list(await session.scalars(select(NotifyDelivery).where(NotifyDelivery.subject_id == body["incident_id"])))
        assert {(r.channel_id, r.status) for r in receipts} == {(options[0]["id"], "ok"), (options[1]["id"], "failed")}
        events = list(await session.scalars(select(MetricIncidentEvent.action).filter_by(incident_id=body["incident_id"])))
        assert events.count("notify_dispatch") == events.count("notify_sent") == 1


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_unaccepted_delivery_is_not_success_and_recovery_obeys_subscription(iso_env, scene, sent, monkeypatch):
    session, _, tmp = iso_env
    await prepare_guide(iso_env, scene)
    with closing(sqlite3.connect(tmp / "records.db")) as db, db:
        db.executemany("INSERT INTO facts VALUES (?,?,?,?)", [
            ("2026-12-21", 1, "m4", 1), ("2026-12-21", 1, "m5", 1),
            ("2026-12-22", 1, "m4", 1), ("2026-12-22", 1, "m5", 1),
            ("2026-12-23", 1, "m5", 1)])
    async with _team(session, "caliber_owner") as (_, _, builder, *_):
        path, _ = await prepare(session, builder, scene, threshold=3)

        def fail_first(request):
            sent.append(request)
            return httpx.Response(400 if len(sent) == 1 else 200, json={})

        monkeypatch.setattr(core, "_transport", httpx.MockTransport(fail_first))
        bad = (await builder.post(path + "/check", json=dict(target_period="2026-12-21"))).json()
        assert not bad["notifications_sent"] and not bad["notification"]["sent"], bad
        assert bad["notification"]["suppressed_reason"] == "delivery_failed"
        # A >= breach recovers only below the recovery value. Equality remains open.
        edge = (await builder.post(path + "/check", json=dict(target_period="2026-12-22"))).json()
        assert not edge["notifications_sent"] and len(sent) == 1
        ok = (await builder.post(path + "/check", json=dict(target_period="2026-12-23"))).json()
        assert ok["notifications_sent"] == 1, ok
        assert ok["incident_id"] == bad["incident_id"]
        assert [json.loads(request.content)["status"] for request in sent] == ["attention", "recovered"]
        events = list(await session.scalars(select(MetricIncidentEvent.action).filter_by(incident_id=bad["incident_id"])))
        assert events.count("notify_failed") == events.count("notify_sent") == 1


async def test_revoked_after_activation_and_before_check_never_sends(iso_env, sent):
    session, _, _ = iso_env
    await prepare_guide(iso_env, CASES[0])
    async with _team(session, "caliber_owner") as (_, _, builder, admin, _):
        path, rows = await prepare(session, builder, CASES[0])
        revoked = await admin.patch("/api/notify/channels/" + rows[0]["id"], json={"events": []})
        assert revoked.is_success
        body = (await builder.post(path + "/check", json=dict(target_period="2026-12-21"))).json()
        assert body["incident_id"] and not body["notifications_sent"] and not sent
        assert body["notification"]["suppressed_reason"] == "channel_unavailable"
        assert not await session.scalar(select(NotifyDelivery).where(NotifyDelivery.subject_id == body["incident_id"]))


async def test_second_worker_cannot_duplicate_inflight_delivery(iso_env, sent, monkeypatch):
    session, _, _ = iso_env
    await prepare_guide(iso_env, CASES[0])
    async with _team(session, "caliber_owner") as (_, _, builder, admin, _):
        path, options = await prepare(session, builder, CASES[0], n=2)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def wait(request):
            sent.append(request)
            entered.set()
            await finish.wait()
            return httpx.Response(200, json={})

        monkeypatch.setattr(core, "_transport", httpx.MockTransport(wait))
        first = asyncio.create_task(builder.post(path + "/check", json=dict(target_period="2026-12-21")))
        try:
            await asyncio.wait_for(entered.wait(), timeout=15)
            async with SessionLocal() as other:
                incident_id = json.loads(sent[0].content)["subject"]["incident_id"]
                incident = await other.get(MetricIncident, incident_id)
                watch = await other.get(MetricWatch, incident.watch_id)
                ver = await other.scalar(select(MetricWatchVersion).filter_by(watch_id=watch.id, version=1))
                result = await evaluate_and_dispatch_notification(
                    other, watch=watch, ver=ver, incident=incident, event_kind="incident.breached",
                    period="2026-12-21", trust_level="verified_trusted")
                assert not result.sent and result.suppressed_reason == "duplicate_dedupe_key"
                await other.commit()
            # While the first request is in flight an administrator revokes
            # consent for the second group. No request should go there.
            stopped = await admin.patch("/api/notify/channels/" + options[1]["id"], json={"enabled": False})
            assert stopped.is_success
        finally:
            finish.set()
            finished = await first
        assert finished.json()["notifications_sent"] == 1 and len(sent) == 1
        assert finished.json()["notification"]["channels_attempted"] == 1
        events = list(await session.scalars(select(MetricIncidentEvent).filter_by(incident_id=incident_id)))
        assert any(event.action == "notify_suppressed" and event.meta.get("suppressed_reason") == "channel_unavailable"
                   for event in events)
