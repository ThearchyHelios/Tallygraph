"""Versioned, isolated worksheets cannot overwrite readings or loosen admin constraints."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.api import deps
from app.db.base import utcnow
from app.db.models_monitoring_scenarios import ScenarioRevision
from tests.test_monitoring_scenario_basis import scenarios  # noqa: F401
from tests.test_monitoring_scenario_control import headers, setup
from tests.test_watch_context import watch_source  # noqa: F401


async def configure(client, key):
    url, config = await setup(client, key)
    ctrl = await client.post(url + "/control", json=config, headers=headers())
    assert ctrl.status_code == 200, ctrl.text
    spec = {k: config[k] for k in ("model_ref", "basis", "expected_revision", "prior_revision", "valid_until")}
    return url, config, dict(spec, control_id=ctrl.json()["id"], low=3, high=6, target="66",
                             priority="quantity", assumption="可控恢复，固定总量且产出可消纳")


@pytest.mark.asyncio
async def test_freeze_and_reauthorize_on_retry(watch_source, scenarios, monkeypatch):
    session, client, _, metric_key = watch_source
    url, config, data = await configure(client, metric_key)
    key = headers()
    created = await client.post(url, json=data, headers=key)
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["revision"] == 1 and first["state"] == "discussion"
    assert first["result"]["options"][2]["value"] == "65.56"
    assert first["result"]["goal"]["required_increment"] == 7
    assert (await client.post(url, json=data, headers=key)).json()["id"] == first["id"]
    assert (await client.post(url, json=dict(data, target="67"), headers=key)).status_code == 409
    assert (await client.post(url, json=data, headers=headers())).status_code == 409
    assert await session.scalar(select(func.count()).select_from(ScenarioRevision)) == 2
    item = f"scenarios/{first['id']}"
    assert (await client.get(item)).json() == first
    req = {**data, "prior_revision": 1}
    for bad in (dict(denominator=100),dict(low=8),dict(target="nan"),dict(target=65.555),
                dict(valid_until=(utcnow()+timedelta(days=2)).isoformat())):
        assert (await client.post(url, json=req | bad, headers=headers())).status_code == 422
    second = (await client.post(url, json=dict(req, high=7), headers=headers())).json()
    assert second["revision"] == 2 and second["state"] == "discussion"
    assert not second["result"]["options"][2]["feasible"]
    assert "high" in second["changed"]
    assert (await client.get(item)).json()["state"] == "superseded"
    assert (await client.get(url)).json()["sheet"]["id"] == second["id"]
    assert (await client.post(url + "/control", json=dict(config, prior_revision=1, step=2),
                              headers=headers())).is_success
    assert (await client.get(f"scenarios/{second['id']}")).json()["state"] == "needs_revalidation"
    assert (await client.post(url, json=dict(req, prior_revision=2), headers=headers())).status_code == 409

    logged_in = deps.Principal(username="assigned", user_id="assigned", role="builder", mode="local", verified=True)
    monkeypatch.setattr(deps, "current_principal", lambda: logged_in)

    async def revoked(*_):
        return False
    monkeypatch.setattr(deps, "can_read_run", revoked)
    for response in (await client.get(item), await client.post(url, json=data, headers=key)):
        assert response.status_code == 403 and "65.56" not in response.text
