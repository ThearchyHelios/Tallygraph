"""Concurrent requests and revision changes while the bounded source check is in flight."""
import asyncio

import pytest
from sqlalchemy import func, select

from app.api import deps
from app.db.models_monitoring_scenarios import ScenarioDecision
from app.db.models_process import Task, TaskAssignment
from tests.test_monitoring_scenario_basis import scenarios  # noqa: F401
from tests.test_monitoring_scenario_control import headers
from tests.test_monitoring_scenario_decisions import choice, participants, request_approval, sheet
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.asyncio
async def test_duplicate_submissions_create_one_task(watch_source, scenarios, monkeypatch):
    session, client, _, key = watch_source
    await participants(session, monkeypatch)
    _, _, _, current = await sheet(client, key)
    url = f"scenarios/{current['id']}/decisions"
    idem = headers()
    results = await asyncio.gather(*(client.post(url, json=choice(), headers=idem) for _ in range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json() == results[1].json()
    for model in (ScenarioDecision, Task, TaskAssignment):
        assert await session.scalar(select(func.count()).select_from(model)) == 1


@pytest.mark.asyncio
async def test_new_revision_during_source_check_cannot_be_approved(watch_source, scenarios, monkeypatch):
    from app.monitoring import scenario_decisions

    session, client, _, key = watch_source
    proposer, reviewer, _ = await participants(session, monkeypatch)
    url, _, body, _, receipt, review, data = await request_approval(client, key)
    monkeypatch.setattr(deps, "current_principal", lambda: reviewer)
    original = scenario_decisions.reread_counts

    async def replace_sheet(*args):
        result = await original(*args)
        monkeypatch.setattr(deps, "current_principal", lambda: proposer)
        changed = await client.post(url, json=dict(body, high=5, prior_revision=1), headers=headers())
        assert changed.is_success, changed.text
        monkeypatch.setattr(deps, "current_principal", lambda: reviewer)
        return result

    monkeypatch.setattr(scenario_decisions, "reread_counts", replace_sheet)
    assert (await client.post(review, json=data, headers=headers())).status_code == 409
    assert (await session.get(Task, receipt["approval_task_id"])).status == "cancelled"
    assert (await session.get(ScenarioDecision, receipt["id"])).state == "needs_revalidation"
