"""Real application DB, role projection and process tasks, no external execution."""
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.api import deps
from app.db.models import User
from app.db.models_process import ActionRecord, Task, TaskAssignment
from app.process import tasks
from tests.test_monitoring_scenario_basis import scenarios  # noqa: F401
from tests.test_monitoring_scenario_control import headers
from tests.test_monitoring_scenario_sheet import configure
from tests.test_watch_context import watch_source  # noqa: F401


async def participants(session, monkeypatch):
    result = []
    for role in ("admin","admin","builder"):
        name = "sc_" + uuid4().hex[:12]
        user = User(username=name, role=role)
        session.add(user)
        await session.flush()
        result.append(deps.Principal(username=name, user_id=user.id, verified=True, mode="local", role=role))
    await session.commit()
    monkeypatch.setattr(deps, "current_principal", lambda: result[0])
    return result


async def sheet(client, key, bad=False):
    url, control, data = await configure(client, key)
    if bad:
        data["high"] = 9
    result = await client.post(url, json=data, headers=headers())
    assert result.is_success, result.text
    return url, control, data, result.json()


def choice(option="high"):
    return {"choice":option,"reason":"按已确认范围讨论试验","expected_revision":1}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["baseline","supplement"])
async def test_declining_all_plans_is_an_explicit_record(watch_source, scenarios, action):
    session, client, _, key = watch_source
    _, _, _, item = await sheet(client, key)
    url = f"scenarios/{item['id']}/decisions"
    assert (await client.post(url, json=choice(),headers=headers())).status_code == 403
    idem = headers()
    saved = await client.post(url, json=choice(action), headers=idem)
    assert saved.status_code == 200, saved.text
    record = saved.json()
    assert record["state"] == "recorded" and record["choice"] == action
    assert not record["approval_task_id"] and not record["approved"]
    assert (await client.post(url, json=choice(action), headers=idem)).json() == record
    assert (await client.post(url, json=choice(action), headers=headers())).status_code == 409
    assert not await session.scalar(select(Task.id).where(Task.run_id == item["baseline"]["run_id"]))
    detail = (await client.get(f"scenarios/{item['id']}")).json()
    assert detail["decision"]["id"] == record["id"]


@pytest.mark.asyncio
async def test_approval_request_has_no_action_and_no_second_choice(watch_source, scenarios, monkeypatch):
    session, client, _, key = watch_source
    proposer, other, _ = await participants(session,monkeypatch)
    _, _, _, item = await sheet(client,key,bad=True)
    url = f"scenarios/{item['id']}/decisions"
    assert (await client.post(url,json=choice(),headers=headers())).status_code == 422
    idem = headers()
    submitted = await client.post(url,json=choice("low"),headers=idem)
    assert submitted.status_code == 200, submitted.text
    pending = submitted.json()
    assert pending["state"] == "pending" and not pending["approved"]
    assert pending["approval_task_id"] and pending["choice"] == "low"
    task = await session.get(Task,pending["approval_task_id"])
    assert task.status=="pending" and task.kind=="approve" and task.node_id=="scenario_review"
    assigned = list(await session.scalars(select(TaskAssignment.principal).where(TaskAssignment.task_id==task.id)))
    assert other.username in assigned and proposer.username not in assigned
    with pytest.raises(tasks.TaskRefused):
        await tasks.respond(task.id,other,decision="approve")
    assert (await client.post(url,json=choice("low"),headers=idem)).json()["id"] == pending["id"]
    assert (await client.post(url,json=choice("baseline"),headers=idem)).status_code == 409
    assert (await client.post(url,json=choice("low"),headers=headers())).status_code == 409
    assert not await session.scalar(select(func.count()).select_from(ActionRecord).where(ActionRecord.run_id==task.run_id))
