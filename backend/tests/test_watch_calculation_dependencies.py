"""A frozen event channel differs from the customer mapping used to calculate a watch."""
import pytest
from sqlalchemy import select

from app.data.entities import create_entity, update_entity
from app.data.semantic_metrics import get_metric, update_metric
from app.db.models_monitoring import MetricWatchVersion
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_watch_version_binding import _save


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_health_and_replay_track_customer_bindings_but_preserve_frozen_events(iso_env, scene):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    entity = await create_entity(session, {
        "key": "customer", "label": "客户",
        "bindings": [{"source_id": sid, "source_name": scene[0], "table_name": "facts",
                      "column_name": "visitor", "status": "confirmed"}],
    })
    metric = await get_metric(session, "eligible_total")
    await update_metric(session, metric.id, {"dimensions": [
        {"key": "customer", "label": "客户", "column": "visitor", "entity_key": entity.key},
    ]})
    await session.commit()
    ref = (await _catalog(client, sid))["metric"]["ref"]
    path = await _save(client, ref)
    version = await session.scalar(select(MetricWatchVersion).filter_by(watch_id=path.split("/")[-1], version=1))
    original = version.rule_config
    request = dict(version=1, start_period="2026-12-20", end_period="2026-12-21")

    async def verify(*, changed):
        health = await client.get(path + "/health")
        assert health.is_success and health.json()["definition_drifted"] == changed
        result = await client.post(path + "/replay", json=request)
        if changed:
            assert result.status_code == 409 and result.json()["code"] == "definition_hash_drifted"
        else:
            assert result.is_success and len(result.json()["daily_details"]) == 2

    # A pre-existing frozen version remains valid with its original inputs.
    old_meta = dict(original["_frozen_event_policy_meta"])
    del old_meta["calculation_dependencies"]
    version.rule_config = {**original, "_frozen_event_policy_meta": old_meta}
    await session.commit()
    await verify(changed=False)
    version.rule_config = original
    await update_entity(session, entity.id, {"event_bindings": [
        {"source_id": sid, "source_name": scene[0], "table_name": "facts", "entity_column": "visitor",
         "timestamp_column": "biz_day", "event_type_column": "eligible", "status": "confirmed"},
    ]})
    await session.commit()
    await verify(changed=False)
    await update_entity(session, entity.id, {"members": [
        {"value": "vip", "label": "会员客户", "source_codes": {scene[0]: "m1"}},
    ]})
    await session.commit()
    await verify(changed=True)
