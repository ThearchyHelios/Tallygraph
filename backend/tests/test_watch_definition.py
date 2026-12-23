"""The directory hand-off must preserve the selected definition and current grants."""
import pytest
from sqlalchemy import delete, select

from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _preview, _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_tracking_from_directory_rechecks_kind_version_and_grant(iso_env, scene):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    async with _team(session, "domain_owner") as (reader, owner, _, _, _):
        items = await _catalog(reader, sid)
        ref = items["metric"]["ref"]
        base = "/api/monitoring"
        link = base + "/metrics/definition?ref="
        response = await reader.get(link + ref)
        assert response.status_code == 200, response.text
        selected = response.json()
        assert selected["metric_key"] == metric.key and selected["edition"] == metric.version
        assert "source_id" not in selected
        parse = base + "/watches/parse-nl"
        requirement = dict(definition_ref=ref, prompt="每天上午九点检查，下降 10% 时提醒。")
        suggestion = await reader.post(parse, json=requirement)
        assert suggestion.status_code == 200 and suggestion.json()["metric_key"] == metric.key
        conflict = dict(requirement, preferred_metric_key="other")
        assert (await reader.post(parse, json=conflict)).status_code == 409
        assert (await reader.post(parse, json=dict(
            preferred_metric_key="missing", prompt=metric.name + "下降时提醒",
        ))).status_code == 422
        assert (await reader.get(link + items["published"]["ref"])).status_code == 409
        payload = dict(metric_key=metric.key, definition_ref=ref, scope={}, explicit_all_scope=True,
                       baseline={"kind": "previous_period"}, rule={"threshold_delta": 1})
        preview = base + "/watches/preview-draft"
        assert (await reader.post(preview, json={"config": payload})).json()["valid"]
        changed = dict(payload, metric_key="unconfirmed")
        assert (await reader.post(preview, json={"config": changed})).status_code == 409
        target = dict(datasource_ids=[sid], ref=ref)
        details = await _preview(owner, target, changes={"owner": "运营部"}, reason="负责人调整")
        await _ok(owner, target, "publish", **details)
        assert (await reader.get(link + ref)).status_code == 409
        assert (await reader.post(parse, json=requirement)).status_code == 409
        body = dict(name="运营核对", metric_key=metric.key, draft_config=payload)
        assert (await reader.post(base + "/watches", json=body)).status_code == 409
        payload["definition_ref"] = (await _catalog(reader, sid))["metric"]["ref"]
        result = await reader.post(base + "/watches", json=body)
        assert result.status_code == 201, result.text
        assert "definition_ref" not in result.json()["draft_config"]
        await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
        await session.commit()
        assert (await reader.get(link + payload["definition_ref"])).status_code == 409
        requirement["definition_ref"] = payload["definition_ref"]
        assert (await reader.post(parse, json=requirement)).status_code == 409
        assert (await reader.post(preview, json={"config": payload})).status_code == 409
