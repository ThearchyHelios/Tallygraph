"""An unavailable object list cannot be confirmed as a single overall check."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.db.models_metrics import SemanticMetric
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
@pytest.mark.parametrize("mode", ["per_object", "both"])
@pytest.mark.parametrize("failure", ["resolver", "read", "empty"])
async def test_preview_and_freeze_require_an_actual_object_roster(iso_env, scene, mode, failure, monkeypatch):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.dimensions = [{"key": "account", "label": "服务对象", "column": "visitor"}]
    await session.commit()
    async with _team(session, "caliber_owner") as (_, _, client, *_):
        ref = (await _catalog(client, sid))["metric"]["ref"]
        cfg = dict(metric_key="eligible_total", definition_ref=ref, explicit_all_scope=True,
                   grain="day", baseline={"kind": "previous_period"}, rule={"threshold_delta": 1},
                   monitoring_target={"mode": mode, "split_by": ["account"]})
        root = "/api/monitoring/watches"
        create = await client.post(root, json=dict(name="按服务对象跟踪", metric_key="eligible_total", draft_config=cfg))
        assert create.status_code == 201, create.text
        path = root + "/" + create.json()["id"]
        version = dict(expected_revision=create.json()["revision"])
        with monkeypatch.context() as patch:
            if failure == "empty":
                patch.setattr("app.monitoring.subjects._fetch_distinct_dim_combos", AsyncMock(return_value=[]))
            else:
                endpoint = "store.resolve_monitoring_subjects" if failure == "resolver" else "subjects.run_query"
                patch.setattr("app.monitoring." + endpoint, AsyncMock(side_effect=TimeoutError("facts.internal")))
            preview = await client.post(root + "/preview-draft", json={"config": cfg})
            assert preview.status_code == 200, preview.text
            assert not preview.json()["valid"] and not preview.json().get("target_preview")
            assert preview.json()["issues"][-1]["code"] == ("no_objects" if failure == "empty" else "roster_unavailable")
            assert "facts.internal" not in preview.text
            rejected = await client.post(path + "/versions", json=version)
            assert rejected.status_code == 422 and "facts.internal" not in rejected.text
        check = (await client.post(root + "/preview-draft", json={"config": cfg})).json()
        assert check["valid"] and check["target_preview"]["object_count"] == 2
        saved = await client.post(path + "/versions", json=version)
        assert saved.is_success, saved.text
