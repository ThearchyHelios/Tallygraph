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


async def request_approval(client, key):
    url, control, data, item = await sheet(client,key)
    link = f"scenarios/{item['id']}/decisions"
    response = await client.post(link, json=choice(), headers=headers())
    assert response.status_code == 200, response.text
    pending = response.json()
    review = f"{link}/{pending['id']}/actions"
    action = dict(action="approve", expected_revision=item["revision"],
                  receipt_hash=pending["receipt_hash"], note="只批准固定假设内的试验")
    return url, control, data, item, pending, review, action


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict",["approve","reject"])
async def test_bind_exact_revision_and_approver(watch_source, scenarios, monkeypatch, verdict):
    session, client, _, key = watch_source
    proposer, other, builder = await participants(session,monkeypatch)
    url, _, _, item, pending, review, data = await request_approval(client,key)
    data["action"] = verdict
    for unauthorized in (proposer,builder):
        monkeypatch.setattr(deps, "current_principal", lambda: unauthorized)
        assert (await client.post(review,json=data,headers=headers())).status_code == 403
    monkeypatch.setattr(deps, "current_principal", lambda: other)
    assert (await client.get(url)).json()["sheet"]["decision"]["can_review"]
    for invalid in (dict(receipt_hash="b"*64), dict(expected_revision=3)):
        assert (await client.post(review,json=data|invalid,headers=headers())).status_code==409
    assert (await client.post(review,json=dict(data, choice="low"),headers=headers())).status_code==422
    idem = headers()
    saved = await client.post(review,json=data,headers=idem)
    assert saved.is_success, saved.text
    receipt = saved.json()
    assert receipt["state"] == ("approved" if verdict=="approve" else "rejected")
    assert receipt["approved"] == (verdict=="approve") and receipt["reviewed_by"] == other.username
    assert receipt["receipt_hash"] == pending["receipt_hash"]
    assert (await client.post(review,json=data,headers=idem)).json()==receipt
    assert (await client.post(review,json=dict(data,note="changed"),headers=idem)).status_code==409
    assert (await client.post(review,json=data,headers=headers())).status_code==409
    task = await session.get(Task,pending["approval_task_id"],populate_existing=True)
    assert task.status=="resolved" and task.resolved_by==other.username
    if verdict == "approve":
        assert 0 < task.outcome["source_check"]["source_requests"] <= 32
    else:
        assert "source_check" not in task.outcome
    assert not await session.scalar(select(ActionRecord.id).where(ActionRecord.run_id==task.run_id))
    monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS","0")
    old = (await client.get(f"scenarios/{item['id']}")).json()
    assert old["decision"]["state"] == receipt["state"] and not old["decision"]["current"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed",["control","parameters","metric","expiry","proposer","disabled","source"])
async def test_pending_must_be_revalidated(watch_source, scenarios, monkeypatch, changed):
    from datetime import timedelta

    from app.data.semantic_metrics import get_metric
    from app.db.base import utcnow
    from app.db.models import DataSource
    from app.monitoring import scenarios as routes

    session, client, source, key = watch_source
    proposer, other, _ = await participants(session,monkeypatch)
    url, control, data, item, pending, review, action = await request_approval(client,key)
    if changed=="control":
        assert (await client.post(url+"/control",json=dict(control,prior_revision=1,maximum=4),headers=headers())).is_success
    elif changed=="parameters":
        assert (await client.post(url,json=dict(data,prior_revision=1,high=5),headers=headers())).is_success
    elif changed=="metric":
        (await get_metric(session,key)).version += 1
        await session.commit()
    elif changed=="expiry":
        monkeypatch.setattr(routes,"utcnow",lambda:utcnow()+timedelta(days=2))
    elif changed=="proposer":
        (await session.get(User,proposer.user_id)).disabled=True
        await session.commit()
    elif changed=="source":
        (await session.get(DataSource,source)).current_snapshot_id = "0" * 64
        await session.commit()
    else:
        monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS","0")
    monkeypatch.setattr(deps,"current_principal",lambda:other)
    before = (await client.get(f"scenarios/{item['id']}")).json()["decision"]
    assert not before["can_review"] and not before["current"]
    response=await client.post(review,json=action,headers=headers())
    assert response.status_code==409, (changed,response.text)
    state = (await client.get(f"scenarios/{item['id']}")).json()["decision"]
    assert not state["approved"] and state["state"]=="needs_revalidation"
    task=await session.get(Task,pending["approval_task_id"],populate_existing=True)
    assert task.status==("pending" if changed=="disabled" else "cancelled")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same_ratio", "different_rate", "unavailable"])
async def test_reconcile_approval_with_current_counts(watch_source, scenarios, monkeypatch, change):
    import sqlite3
    from pathlib import Path

    from app.db.models import DataSource

    session, client, source, key = watch_source
    _, other, _ = await participants(session, monkeypatch)
    _, _, _, item, pending, review, data = await request_approval(client, key)
    monkeypatch.setattr(deps, "current_principal", lambda: other)
    source_path = Path((await session.get(DataSource, source)).database)
    assert source_path.name == "sealed-source.db"
    if change == "unavailable":
        from app.monitoring import reconcile

        async def unavailable(*args, **kwargs):
            raise TimeoutError("unavailable")
        monkeypatch.setattr(reconcile, "run_query", unavailable)
    else:
        # Two production rows, four scrap units. 112/180 and 224/360 have the same rate.
        with sqlite3.connect(source_path) as db:
            result = db.execute(
                "UPDATE mfg_shift_prod SET gross_qty=gross_qty+?, theory_qty=? "
                "WHERE factory_code='F01' AND line_code='L01' AND prod_date='2026-11-30'",
                (56, 360) if change == "same_ratio" else (1, 180),
            )
            assert result.rowcount == 2
        db.close()
    response = await client.post(review, json=data, headers=headers())
    assert response.status_code == (503 if change == "unavailable" else 409), response.text
    current = (await client.get(f"scenarios/{item['id']}")).json()
    assert current["baseline"] == item["baseline"]
    assert not current["decision"]["approved"]
    task = await session.get(Task, pending["approval_task_id"], populate_existing=True)
    assert task.status == ("pending" if change == "unavailable" else "cancelled")


@pytest.mark.asyncio
async def test_catalog_refresh_is_not_a_new_data_snapshot(watch_source, scenarios, monkeypatch):
    from app.db.base import utcnow
    from app.db.models import DataSource

    session, client, source, key = watch_source
    _, reviewer, _ = await participants(session, monkeypatch)
    _, _, _, _, _, review, action = await request_approval(client, key)
    connection = await session.get(DataSource, source)
    connection.schema_synced_at = utcnow()
    await session.commit()
    monkeypatch.setattr(deps, "current_principal", lambda: reviewer)
    result = await client.post(review, json=action, headers=headers())
    assert result.status_code == 200, result.text
    assert result.json()["approved"]
