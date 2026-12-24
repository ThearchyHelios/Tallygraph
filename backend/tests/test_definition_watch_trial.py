"""A maintainer can inspect the consequences of a proposed calculation before publication."""
from contextlib import closing
import sqlite3

import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric

from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _request, _team
from tests.test_definition_periods import _next, _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_watch_version_binding import _save


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_preview_alert_dates_without_changing_the_rule_or_watch(iso_env, scene):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    first, last = (2, 1) if scene[0] == "subscriptions" else (853, 71)
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])
        path = await _save(client, target["ref"])
        before = (await client.get(path)).json()
        draft = dict(changes={"population": "all"}, trial=_trial(first), samples=[_next(last)],
                     reason="核对调整后以前的提醒是否会有变化")
        plain = await _ok(client, target, "preview", **draft)
        watch_id = path.split("/")[-1]
        assert plain["related"]["watches"][0]["id"] == watch_id
        selected = {**draft, "simulate_watch_id": watch_id}
        preview = await _ok(client, target, "preview", **selected)
        effect = preview["watch_trial"]
        assert effect["version"] == 1 and effect["comparable"] == 1
        assert effect["added"] == ["2026-12-21"] and effect["removed"] == []
        assert effect["excluded"] == 1 and effect["simulation"] is True
        assert preview["receipt"] != plain["receipt"]
        assert (await _request(client, target, "publish", **selected, receipt=plain["receipt"])).status_code == 409
        assert (await _request(client, target, "preview", **draft, simulate_watch_id="unknown")).status_code == 409
        assert (await client.get(path)).json() == before
        assert (await _ok(client, target))["current"]["ref"] == target["ref"]
        published = await _ok(client, target, "publish", **selected, receipt=preview["receipt"])
        assert published["ref"] != target["ref"]
        assert (await client.get(path)).json()["revision"] == before["revision"]


@pytest.mark.parametrize("mode", ["per_object", "both"])
async def test_object_scoped_previews_and_late_corrections_outside_the_sample(iso_env, mode):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.dimensions = [{"key": "account", "label": "服务对象", "column": "visitor"}]
    await session.commit()
    with closing(sqlite3.connect(tmp / "records.db")) as db, db:
        db.execute("UPDATE facts SET visitor = 'm1' WHERE eligible = 0 OR visitor = 'm3'")
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])
        path = await _save(client, target["ref"], monitoring_target={"mode": mode, "split_by": ["account"]})
        draft = dict(changes={"population": "all"}, trial=_next(71), reason="确认上期补数是否改变触发日期",
                     simulate_watch_id=path.split("/")[-1])
        preview = await _ok(client, target, "preview", **draft)
        count = 2 if mode == "both" else 1
        assert preview["watch_trial"]["added"] == ["2026-12-21"] * count
        assert preview["watch_trial"]["subjects"] == count
        with closing(sqlite3.connect(tmp / "records.db")) as db, db:
            db.execute("UPDATE facts SET amount = 803 WHERE eligible = 0")
        # Same observed sample, same trigger dates, different baseline. Confirm again.
        refreshed = await _ok(client, target, "preview", **draft)
        assert preview["trial"] == refreshed["trial"] and preview["watch_trial"] == refreshed["watch_trial"]
        assert preview["receipt"] != refreshed["receipt"]
        stale = await _request(client, target, "publish", **draft, receipt=preview["receipt"])
        assert stale.status_code == 409 and (await _ok(client, target))["current"]["ref"] == target["ref"]


@pytest.mark.parametrize("grain,start,end,valid", [
    ("day", "2026-01-01", "2026-04-01", False),
    ("week", "2026-12-21", "2026-12-27", True), ("week", "2026-12-20", "2026-12-27", False),
    ("month", "2028-02-01", "2028-02-29", True), ("month", "2028-02-01", "2028-02-28", False),
])
def test_only_whole_bounded_periods_are_simulated(grain, start, end, valid):
    from fastapi import HTTPException
    from app.monitoring.definition_trial import _range

    sample = dict(date_from=start, date_to=end)
    if valid:
        assert len(_range(sample, grain)[2]) == 1
    else:
        with pytest.raises(HTTPException) as exc:
            _range(sample, grain)
        assert exc.value.status_code == 422
