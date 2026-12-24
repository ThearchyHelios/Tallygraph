"""Check activation against live results including late updates and missing days."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3

import pytest
from sqlalchemy import select

from app.db.models_identity import AuditEvent
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_watch_version_binding import _save


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_confirm_only_current_observations(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        path = await _save(client, (await _catalog(client, sid))["metric"]["ref"])
        revision = (await client.get(path)).json()["revision"]
        request = dict(expected_revision=revision, state="active", version=1)
        preview = path + "/activation?version=1"
        day = 23

        def instant():
            return datetime(2026, 12, day, 8, tzinfo=timezone.utc)

        monkeypatch.setattr("app.monitoring.store.utcnow", instant)
        monkeypatch.setattr("app.db.base.utcnow", instant)
        blocked = (await client.get(preview)).json()
        assert not blocked["allowed"] and blocked["period"] == "2026-12-22"
        assert (await client.post(path + "/state", json=request)).status_code == 422
        day = 22
        ready = (await client.get(preview)).json()
        assert ready["allowed"] and not ready["notification_eligible"]
        assert ready["evidence"]["status"] == "observed"
        with closing(sqlite3.connect(tmp / "records.db")) as conn, conn:
            conn.execute("INSERT INTO facts VALUES ('2026-12-21', 10, 'm4', 1)")
        request["activation_receipt"] = ready["receipt"]
        stale = await client.post(path + "/state", json=request)
        assert stale.status_code == 409 and stale.json()["code"] == "activation_changed"
        assert (await client.get(path)).json()["state"] == "shadow"
        current = (await client.get(preview)).json()
        request["activation_receipt"] = current["receipt"]
        started = await client.post(path + "/state", json=request)
        assert started.is_success, started.text
        assert started.json()["activation"] == current
        event = (await session.scalars(select(AuditEvent).filter_by(action="watch.activate"))).one()
        assert event.data == current and event.actor == "builder" and event.verified
        assert (await client.get(path + "/observations")).json()["items"] == []


@pytest.mark.parametrize(("grain", "previous", "current"), [
    ("day", "2026-05-30", "2026-05-31"),
    ("week", "2026-05-18", "2026-05-25"),
    ("month", "2026-04", "2026-05"),
])
def test_settlement_waits_for_local_business_cutoff(grain, previous, current):
    from types import SimpleNamespace
    from app.monitoring.schedule_coverage import settled_period

    policy = SimpleNamespace(timezone="Asia/Shanghai", grain=grain, rule_config={"business_day_cutoff_hour": 4},
                             calendar_ref="", calendar_tags={}, baseline_config={})
    assert settled_period(policy, datetime(2026, 5, 31, 19, 59, tzinfo=timezone.utc))[0] == previous
    assert settled_period(policy, datetime(2026, 5, 31, 20, tzinfo=timezone.utc))[0] == current
