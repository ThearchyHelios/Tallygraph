"""A caller may bind a business assumption, never edit denominator or derived values."""
from datetime import timedelta
from uuid import uuid4

import pytest

from app.api import deps
from app.db.base import utcnow
from tests.test_monitoring_facts import diagnosis
from tests.test_monitoring_scenario_basis import scenarios  # noqa: F401
from tests.test_watch_context import watch_source  # noqa: F401


def headers():
    return {"Idempotency-Key": uuid4().hex}


def control(card):
    return dict(expected_revision=card["report_revision"], basis=card["fingerprint"], prior_revision=0,
                model_ref=card["model_ref"], variable="increment", unit="unit_count", maximum=6, step=1,
                owner="现场计划岗", source="试验限定 6 件，保留分母", valid_until=(utcnow()+timedelta(days=1)).isoformat())


async def setup(client, key):
    report = await diagnosis(client, key)
    url = f"checks/{report['diagnosis_run_id']}/scenarios"
    work = (await client.get(url)).json()
    return url, control(work["baseline"])


@pytest.mark.asyncio
async def test_admin_binding_and_revision_receipt(watch_source, scenarios, monkeypatch):
    _, client, _, metric_key = watch_source
    url, data = await setup(client, metric_key)
    link, key = url + "/control", headers()
    assert (await client.post(link, json=data)).status_code == 422
    first = await client.post(link, json=data, headers=key)
    assert first.status_code == 200, first.text
    assert first.json()["revision"] == 1 and first.json()["maximum"] == 6
    assert not first.json()["verified_actor"]
    assert (await client.post(link, json=data, headers=key)).json() == first.json()
    assert (await client.post(link, json=dict(data, step=2), headers=key)).status_code == 409
    assert (await client.post(link, json=data, headers=headers())).status_code == 409
    for bad in (dict(variable="denominator"), dict(denominator=50), dict(variable="projected"), dict(unit="hour"),
                dict(maximum=100), dict(step=4), dict(maximum=0), dict(step=True), dict(owner=" "), dict(source=""),
                dict(dependencies=["projected"]), dict(valid_until=utcnow().isoformat())):
        res = await client.post(link, json={**data, "prior_revision": 1, **bad}, headers=headers())
        assert res.status_code == 422, (bad, res.text)
    for bad in (dict(model_ref={"id": "untracked", "version": "v1"}), dict(expected_revision=2), dict(basis="0"*64)):
        res = await client.post(link, json={**data, "prior_revision": 1, **bad}, headers=headers())
        assert res.status_code == 409
    next_rule = await client.post(link, json=dict(data, prior_revision=1, step=2), headers=headers())
    assert next_rule.json()["revision"] == 2
    assert (await client.get(url)).json()["control"] == next_rule.json()
    monkeypatch.setattr(deps, "current_principal", lambda: deps.Principal(
        username="analyst", user_id="a", role="builder", mode="local", verified=True))
    assert (await client.post(link, json=data, headers=key)).status_code == 403


def test_no_cycle_double_count_or_unit_drift():
    from app.monitoring.scenario_basis import MODEL, validate_model

    validate_model(MODEL)
    for expr in ["projected + increment", "numerator + increment + increment", "numerator + unrelated"]:
        with pytest.raises(ValueError):
            validate_model(MODEL.model_copy(update=dict(formulas={"projected": expr})))
    model = MODEL.model_copy(deep=True)
    model.facts[1].unit = "hour"
    with pytest.raises(ValueError):
        validate_model(model)
