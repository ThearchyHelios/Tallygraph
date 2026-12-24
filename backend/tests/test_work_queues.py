"""Work dashboard returns only rows the caller can act on, including the oldest matches."""
from contextlib import aclosing
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.base import utcnow
from app.db.models import Run
from app.db.models_modeling import ModelingCandidate, ModelingQuestion, ModelingWorkspace
from app.db.models_process import Task, TaskAssignment
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_work_page_browser import _open_items


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_work_queue_finds_old_authorized_rows_and_respects_roles(iso_env, scene):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    await _open_items(session, sid, scene[1])
    now = utcnow()
    session.add_all(ModelingWorkspace(name=f"已完成{i}", owner="reader", status="draft")
                    for i in range(57))
    for user, role in [("reader", "tech_builder"), ("colleague", "business_owner")]:
        ws = ModelingWorkspace(name=role, owner=user, status="awaiting_confirmation")
        session.add(ws)
        await session.flush()
        session.add(ModelingQuestion(workspace_id=ws.id, question_key="scope", title="需要确认",
                                     assigned_role=role, status="open"))
    run = Run(status="interrupted")
    session.add(run)
    await session.flush()
    for index in range(8):
        task = Task(title=f"回款复核{index}", due_at=now + timedelta(days=index), run_id=run.id)
        session.add(task)
        await session.flush()
        session.add(TaskAssignment(task_id=task.id, principal_kind="user", principal="reader" if index else "colleague"))
    await session.commit()
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        await auth_env.make_user("reader", "user", password=password)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": False})).is_success
        async with aclosing(await auth_env.login("reader", password=password)) as reader:
            regular = await reader.get("/api/modeling/workspaces")
            assert len(regular.json()["items"]) == 50 and "待核对" not in regular.text
            for area in ("requests", "proposals", "maintenance", "capacity"):
                assert (await reader.get("/api/work/" + area)).status_code == 403

            async def work(area, **params):
                response = await reader.get("/api/work/" + area, params=params)
                assert response.is_success and response.headers["cache-control"] == "no-store"
                assert all(key not in response.text for key in ("eligible_total", "facts", "SELECT", "scope_hash"))
                return response.json()

            modeling = await work("modeling")
            assert [i["title"] for i in modeling["items"]] == [scene[1] + "待核对"]
            assert (await work("modeling", q="%"))["items"] == []
            answered = await session.scalar(select(ModelingQuestion).filter_by(title=scene[1] + "是否含撤销记录？"))
            answered.status = "answered"
            session.add(ModelingCandidate(workspace_id=answered.workspace_id, kind="metric", candidate_key="total",
                                          label="月报总数", status="confirmed"))
            await session.commit()
            trial = (await work("modeling"))["items"]
            assert len(trial) == 1 and trial[0]["action"] == "核对试算结果" and trial[0]["to"].endswith("tab=verify")
            assert (await work("incidents"))["items"][0]["action"] == "复核异常"
            assert not (await work("incidents", q="不会匹配"))["items"]
            first = await work("inbox", q="回款")
            other = await work("inbox", q="回款", cursor=first["next_cursor"])
            assert [i["title"] for i in first["items"] + other["items"]] == [f"回款复核{i}" for i in range(1, 8)]
            assert other["next_cursor"] is None
            assert (await reader.get("/api/work/inbox?cursor=-1")).status_code == 422
        load = await admin.get("/api/work/capacity")
        assert load.is_success and load.headers["cache-control"] == "no-store"
        assert len(load.json()["classes"]) == 6 and "reader" not in load.text
        assert len((await admin.get("/api/work/modeling")).json()["items"]) == 3
        assert (await admin.get("/api/work/maintenance")).json()["items"][0]["priority"]
    finally:
        await admin.aclose()
        remember_settings({})
