"""Read-only what-if coverage from real, independently verified checks."""
import pytest

from app.api import deps
from app.core.artifact_store import load
from app.data.semantic_metrics import get_metric
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.fixture
def scenarios(monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS", "1")


@pytest.mark.asyncio
async def test_frozen_basis_reads_verified_period_only(watch_source, scenarios, monkeypatch):
    session, client, _, metric_key = watch_source
    report = await diagnosis(client, metric_key)
    run_id = report["diagnosis_run_id"]
    endpoint = f"checks/{run_id}/scenarios"
    original = load(report["report_artifact"])
    response = await client.get(endpoint)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["state"] == "ready"
    basis = data["baseline"]
    assert basis["numerator"] == 112 and basis["denominator"] == 180
    assert basis["display"] == "62.22" and basis["unit"] == "percent"
    assert basis["scope"] == {"factory_code": "F01", "line_code": "L01"}
    assert basis["report_revision"] == 1 and basis["run_id"] == run_id
    assert "sql" not in response.text.lower()
    assert original == load(report["report_artifact"])
    assert response.headers["cache-control"] == "no-store"
    monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS", "0")
    assert (await client.get(endpoint)).json() == {"enabled": False}
    monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS", "1")
    metric = await get_metric(session, metric_key)
    metric.version += 1
    await session.commit()
    old = (await client.get(endpoint)).json()
    assert old["state"] == "unsupported" and not old.get("baseline")
    logged_in = deps.Principal(username="assigned", user_id="assigned", role="builder", mode="local", verified=True)
    monkeypatch.setattr(deps, "current_principal", lambda: logged_in)

    async def revoked(*_):
        return False
    monkeypatch.setattr(deps, "can_read_run", revoked)
    assert (await client.get(endpoint)).status_code == 403


@pytest.mark.asyncio
async def test_summary_and_altered_periods_cannot_become_actuals(watch_source, scenarios):
    from copy import deepcopy

    from app.monitoring.projection import resolve_report
    from app.monitoring.scenario_basis import baseline

    session, client, _, key = watch_source
    checked = await diagnosis(client, key)
    report, bundle = await resolve_report(session, run_id=checked["diagnosis_run_id"], principal=deps.current_principal())
    assert baseline(report, None)[0] is None
    for path, value in (
        (("evidence_status",), "observation_only"),
        (("verification_context", "reconcile_spec", "physical_bounds"), None),
        (("verification_context", "reconcile_spec", "physical_bounds"), [-100, 100]),
        (("verification_context", "reconcile_spec", "measure"), {"kind": "growth"}),
        (("reconciliation", "target", "unit"), "hours"),
        (("reconciliation", "target", "period"), "wrong"),
        (("reconciliation", "target", "independent_value"), None),
        (("reconciliation", "target", "numerator"), None),
        (("reconciliation", "target", "numerator"), "112.1"),
        (("reconciliation", "target", "denominator"), 181),
        (("reconciliation", "definition_snapshot", "definition_hash"), "another"),
    ):
        copy = deepcopy(report)
        cursor = copy
        for name in path[:-1]:
            cursor = cursor[name]
        cursor[path[-1]] = value
        card, gaps = baseline(copy, bundle)
        assert card is None and gaps, path
    # Published model rounds to two decimals, independent count card keeps four.
    bundle["context"]["workspace_id"] = "demo"
    report["verification_context"]["reconcile_spec_source"] = "published_model"
    report["reconciliation"]["target"]["value"] = "62.2200"
    bundle["facts"]["target"]["value"] = "62.22"
    assert baseline(report, bundle)[0]["display"] == "62.22"
    report["reconciliation"]["target"]["independent_value"] = "62.2200"
    assert baseline(report, bundle)[0] is None
    missing = await diagnosis(client, key, reconcile_spec=None)
    unsupported = await client.get(f"checks/{missing['diagnosis_run_id']}/scenarios")
    assert unsupported.json()["state"] == "unsupported" and unsupported.json()["gaps"]
