"""Assistant only proposes quoted actions. Object selection and every write belong to the user."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.chat import definition_assistant
from app.chat.task_suggestions import validated
from app.db.models import AuditEvent, ConversationTurn
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401

PATH = "/api/chat/task-suggestions"


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_plan_only_uses_the_message_and_role(iso_env, scene, monkeypatch):
    db, _, _ = iso_env
    await prepare_guide(iso_env, scene)
    phrase = "请改一下" + scene[1] + "的口径"
    question = "以前的提醒会受影响吗"
    message = phrase + "，" + question
    output = json.dumps({"steps": [
        {"kind": "maintain", "quote": phrase}, {"kind": "inspect", "quote": question},
    ]})
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(
        content=output, usage_metadata={"input_tokens": 12, "output_tokens": 22}, response_metadata={})))
    meta = dict(model_name="reply-contract", is_real_llm=True)
    monkeypatch.setattr(definition_assistant, "resolve_monitoring_llm", AsyncMock(return_value=(model, meta)))
    async with _team(db, "caliber_owner") as (reader, reviewer, _, admin, _):
        result = await reader.post(PATH, json={"message": message})
        assert result.is_success, result.text
        assert [item["kind"] for item in result.json()["steps"]] == ["inspect", "maintain"]
        body = json.loads(model.ainvoke.await_args.args[0][1].content)
        assert body["message"] == message and set(body) == {"message", "allowed"}
        assert not {"disable", "delete", "restore", "plan"}.intersection(body["allowed"])
        assert not (await reader.post(PATH, json={"message": "不要修改口径或删除提醒"})).json()["steps"]
        assert (await reader.post(PATH, json={"message": message, "watch_id": "other"})).status_code == 422
        assert (await reader.post(PATH, json={"message": "修改联系人 13900001234"})).status_code == 422
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": False})).status_code == 200
        for actor in (reader, reviewer):
            assert (await actor.post(PATH, json={"message": message})).status_code == 403
        assert model.ainvoke.await_count == 1
        assert not await db.scalar(select(ConversationTurn))
        assert not await db.scalar(select(AuditEvent).where(AuditEvent.action.like("definition.%")))


@pytest.mark.parametrize("bad", [
    {"kind": "delete", "quote": "修改口径"}, {"kind": "inspect", "quote": "影响全部客户"},
    {"kind": "adjust", "quote": "修改口径，以前的提醒会受影响吗"},
    {"kind": "watch", "quote": "以前的提醒会受影响吗"},
    {"kind": "plan", "quote": "归因方案"}, {"kind": "maintain", "quote": "修改口径", "url": "/run"},
])
def test_fabricated_or_unauthorized_actions_are_not_returned(bad):
    with pytest.raises(ValueError):
        validated(json.dumps({"steps": [bad]}), "修改口径，以前的提醒会受影响吗，还想建归因方案", {"maintain", "inspect", "watch", "adjust"})
