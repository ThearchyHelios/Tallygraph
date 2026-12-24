"""Retain both the checked answer revision and the reader's adopted assistant edits."""
from contextlib import aclosing
import os

import pytest

from app.db.models import AuditEvent
from tests.fakes import auth_env
from tests.test_chat_answer_definitions import _checked, _path, _source
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_definition_maintenance import _ok, _preview, _request
from tests.test_definition_suggestions import _script
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize(("daily_objects", "team"), [
    (SCENES[0], "设备运营组"), (SCENES[1], "收款核对组"), (SCENES[2], "物流交接组"),
], indirect=["daily_objects"], ids=["manufacturing", "retail", "logistics"])
async def test_ai_assisted_answer_correction_requires_adoption_and_review(iso_env, daily_objects, team, monkeypatch):
    session = iso_env[0]
    ask, label, term, _ = daily_objects
    turn = await ask(f"1050{label}12月22日的{term}是多少？")
    binding = (await _checked(session, turn))["reported_value"]
    message = f"请把这个指标的业务负责人改成{team}"
    model = os.getenv("AGENTLAB_WATCH_LIVE_MODEL")
    if not model:
        calls = _script(monkeypatch, {"owner": team}, {"owner": message})
    async with (aclosing(await auth_env.login("reader")) as reader,
                aclosing(await auth_env.login("builder")) as builder):
        answer = _source(turn)
        before = await reader.get(_path(turn))
        assert before.is_success, before.text
        item, = before.json()["items"]
        target = dict(ref=item["ref"])
        assert target["ref"] == binding["definition_ref"]
        suggestion = await _ok(reader, target, "suggest", message=message)
        assert suggestion["suggestion_id"] and suggestion["changes"] == {"owner": team}
        quote = suggestion["citations"]["owner"]
        assert team in quote and quote in message and not suggestion["questions"]
        audit = suggestion["audit"]
        assert audit["usage"]["calls"] == 1 and audit["usage"]["output_tokens"] > 0
        if model:
            assert audit["is_real_llm"] and model in audit["model_name"]
        else:
            request, = calls
            assert request["message"] == message
            assert not any(word in str(request) for word in (*answer.values(), "1050", "reported_value", "L_A"))
        assert not (await _ok(builder, target))["pending"]
        revised = team + "值班人"
        edits = dict(owner=revised, inclusions="日报复核")
        change = dict(answer=answer, changes=edits, reason="明确当日核对责任，补充适用场景",
                      adopted=["owner"], suggestion_id=suggestion["suggestion_id"])
        review = await _ok(reader, target, "preview", **change)
        origin = dict(edition=1, revision_number=0)
        ai = {"suggestion_id": suggestion["suggestion_id"], "model_name": audit["model_name"], "fields": {
            "owner": dict(revised=True, citation=quote, reason=suggestion["reasons"]["owner"])}}
        assert review["ai"] == ai and review["answer_origin"] == origin
        assert {k: pair["after"] for k, pair in review["delta"].items()} == edits
        unlinked = await _request(reader, target, "submit", receipt=review["receipt"],
                                  answer=answer, changes=edits, reason=change["reason"])
        assert unlinked.status_code == 409 and not (await _ok(builder, target))["pending"]
        await _ok(reader, target, "submit", receipt=review["receipt"], **change)
        state = await _ok(builder, target)
        proposal, = state["pending"]
        assert state["current"]["owner"] == item["owner"] and proposal["ai"] == ai
        vote = dict(proposal_id=proposal["id"])
        checked = await _ok(builder, target, "preview", **vote)
        assert checked["ai"] == ai and checked["answer_origin"] == origin
        assert not any(v in str(checked) for v in (*answer.values(), "1050", "L_A"))
        new = await _ok(builder, target, "publish", receipt=checked["receipt"], **vote)
        published = await _ok(builder, new)
        assert published["current"]["owner"] == revised and published["current"]["inclusions"] == "日报复核"
        event = await session.get(AuditEvent, published["restore_id"])
        assert event.data["ai"] == ai and event.data["answer_origin"] == {**answer, **target, **origin}
        reverse = await _preview(builder, new, restore_id=published["restore_id"], reason="轮值安排调整，恢复之前的负责人")
        restored = await _ok(builder, new, "publish", **reverse)
        final = await _ok(reader, restored)
        undo, release, submission = final["history"]
        assert undo["restore_id"] == release["id"] and "ai" not in undo
        assert release["ai"] == submission["ai"] == ai
        assert release["answer_origin"] == submission["answer_origin"] == origin
        assert final["current"]["owner"] == item["owner"]
