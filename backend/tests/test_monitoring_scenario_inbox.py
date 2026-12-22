"""Scenario inbox projections apply source, actor and scenario permissions on every read."""
from dataclasses import replace

import pytest

from app.db.models import DataSource, User
from app.process import tasks
from tests.test_monitoring_scenario_basis import scenarios  # noqa: F401
from tests.test_monitoring_scenario_decisions import participants, request_approval
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["role", "source", "initiator", "disabled", "expired"])
async def test_no_pending_link_after_permission_or_scope_change(watch_source, scenarios, monkeypatch, change):
    from datetime import timedelta

    from app.db.base import utcnow
    from app.monitoring import scenarios as service

    session, client, source, key = watch_source
    author, reviewer, builder = await participants(session, monkeypatch)
    _, _, _, _, receipt, _, _ = await request_approval(client, key)
    task_id = receipt["approval_task_id"]
    item = await tasks.detail(task_id, reviewer)
    assert item["status"] == "pending" and not item["can_respond"]
    assert item["workflow_name"] is item["instance_title"] is item["form"] is None
    assert item["payload"] == {"kind": "scenario_review"}
    assert (await tasks.count(reviewer))["mine"] == 1
    assert (await tasks.list_tasks(reviewer))[0] == item
    for person in (author, builder):
        assert not await tasks.detail(task_id, person)
        assert not await tasks.list_tasks(person, assigned="all")
        assert (await tasks.count(person))["mine"] == 0
    with pytest.raises(tasks.TaskRefused):
        await tasks.reassign(task_id, reviewer, to=[{"kind": "user", "name": author.username}])
    with pytest.raises(tasks.TaskRefused):
        await tasks.remind(task_id, reviewer)

    if change == "role":
        (await session.get(User, reviewer.user_id)).role = "user"
        reviewer = replace(reviewer, role="user")
    elif change == "source":
        (await session.get(DataSource, source)).enabled = False
    elif change == "initiator":
        (await session.get(User, author.user_id)).disabled = True
    elif change == "expired":
        monkeypatch.setattr(service, "utcnow", lambda: utcnow() + timedelta(days=2))
    elif change == "disabled":
        monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS", "0")
    await session.commit()
    assert await tasks.detail(task_id, reviewer) is None
    assert not await tasks.list_tasks(reviewer)
    assert (await tasks.count(reviewer)) == {"mine": 0, "other": 0, "apps": 0, "latest": None}
