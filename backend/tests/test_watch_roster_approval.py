"""Editing a schedule cannot enroll unreviewed accounts."""
from contextlib import closing
import sqlite3

import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_keep_or_explicitly_change_the_exact_authorized_roster(iso_env, scene):
    session, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.dimensions = [{"key": "account", "label": "服务对象", "column": "visitor"}]
    await session.commit()
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        ref = (await _catalog(client, sid))["metric"]["ref"]
        target = dict(mode="per_object", split_by=["account"], new_object_policy="require_approval")
        cfg = dict(metric_key="eligible_total", definition_ref=ref, explicit_all_scope=True,
                   grain="day", baseline={"kind": "previous_period"}, rule={"threshold_delta": 1},
                   monitoring_target=target)
        root = "/api/monitoring/watches"
        watch = (await client.post(root, json=dict(name="先核对再纳入", metric_key="eligible_total",
                                                   draft_config=cfg))).json()
        path = root + "/" + watch["id"]

        async def preview(**fields):
            result = await client.post(path + "/validate", json={"config": {"monitoring_target": {**target, **fields}}})
            assert result.is_success, result.text
            return result.json()

        async def save(settings, valid=True):
            rev = (await client.get(path)).json()["revision"]
            result = await client.post(path + "/versions", json=dict(expected_revision=rev, config=settings))
            if valid:
                assert result.is_success, result.text
                return result.json()["monitoring_target"]
            assert result.status_code == 422, result.text
            assert (await client.get(path)).json()["revision"] == rev

        original = (await preview())["target_preview"]
        assert original["roster_missing"] and len(original["snapshot_labels"]) == 2
        chosen = original["snapshot_objects"]
        assert chosen == [{"account": "m1"}, {"account": "m3"}]
        await save({}, False)
        with closing(sqlite3.connect(tmp / "records.db")) as db, db:
            db.execute("INSERT INTO facts VALUES ('2026-12-22', 7, 'm4', 1)")
        saved = await save({"monitoring_target": dict(**target, object_snapshot=chosen)})
        assert saved["object_snapshot"] == chosen and saved["object_snapshot_version"] == 1
        # Old drafts used [] even after a version had frozen a non-empty roster.
        record = await session.get(MetricWatch, watch["id"], populate_existing=True)
        record.draft_config = {**record.draft_config, "monitoring_target": {**target, "object_snapshot": []}}
        await session.commit()
        assert await save({"schedule": {"cron": "0 9 * * *"}}) == saved
        pending = (await preview())["target_preview"]
        assert not pending["roster_missing"] and pending["snapshot_objects"] == chosen
        additions = [s["scope"] for s in pending["pending_new_objects"]]
        assert additions == [{"account": "m4"}]
        unchanged = await save({"schedule": {"cron": "0 7 * * *"}, "monitoring_target": target})
        assert unchanged == saved
        for changed in ([], [chosen[0]] * 2, [{"account": "unknown"}], [{"account": "m1", "private": "x"}]):
            invalid = {**target, "object_snapshot": changed}
            assert not (await preview(object_snapshot=changed))["valid"]
            await save({"monitoring_target": invalid}, False)
        await save({"monitoring_target": {**target, "object_snapshot": chosen, "max_objects": 1}}, False)
        approved = await save({"monitoring_target": {**target, "object_snapshot": chosen + additions}})
        assert approved["object_snapshot_version"] == 2 and approved["object_snapshot"] == chosen + additions
        reduced = await save({"monitoring_target": {**target, "object_snapshot": chosen[1:] + additions}})
        assert reduced["object_snapshot_version"] == 3
        assert (await preview())["target_preview"]["pending_new_objects"][0]["scope"] == chosen[0]
