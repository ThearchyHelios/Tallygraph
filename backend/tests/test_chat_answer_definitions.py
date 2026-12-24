"""A correction follows the actual definition and never replaces the historical answer."""
from contextlib import aclosing
import os

import pytest
from sqlalchemy import delete, select

from app.db.models import AuditEvent, Run, RunEvent
from app.db.models_apps import AppGrant
from app.semantics.execution import BINDINGS
from tests.fakes import auth_env
from tests.test_chat_multi_object_scope import _companion
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_definition_maintenance import _ok, _preview, _request
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _source(turn):
    return {"turn_id": turn["id"], "run_id": turn["run_id"]}


def _path(turn):
    return f"/api/chat/turns/{turn['id']}/answer-definitions?run_id={turn['run_id']}"


async def _checked(session, turn, queries=1):
    assert turn["run_id"] and turn["meta"]["queries"] == queries and turn["meta"]["evidence"], turn["answer"]
    run = await session.get(Run, turn["run_id"])
    assert run.started_by == "reader" and run.status == "succeeded"
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"]["usage"]["copilot"]["output_tokens"] > 0
        events = await session.scalars(select(RunEvent.data).filter_by(run_id=run.id, type="llm.end"))
        assert any(model in e["model"] and e["output_tokens"] > 0 for e in events)
    return run.options[BINDINGS]


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["manufacturing", "retail", "logistics"])
async def test_reader_asks_for_a_correction_owner_reviews_and_undo_preserves_the_original(
        iso_env, daily_objects):
    session = iso_env[0]
    ask, label, term, value = daily_objects
    turn = await ask(f"1050{label}12月22日的{term}是多少？")
    binding = (await _checked(session, turn))["reported_value"]
    source = _source(turn)
    assert f"{value}{turn['meta']['questionScope']['unit']}" in turn["answer"].replace(" ", "")
    async with (aclosing(await auth_env.login("reader")) as reader,
                aclosing(await auth_env.login("reviewer")) as colleague,
                aclosing(await auth_env.login("builder")) as builder):
        url = _path(turn)
        assert (await colleague.get(url)).status_code == 403
        response = await reader.get(url)
        assert response.is_success and response.headers["cache-control"] == "no-store", response.text
        item, = response.json()["items"]
        assert item["name"].casefold() == term and item["ref"] == binding["definition_ref"]
        assert str(binding["metric_version"]) == item["edition"] == "1"
        assert not any(v in response.text for v in ("L_A", "reported_value", "SUM(", "biz_day", "management"))
        target = {"ref": item["ref"]}
        fields = dict(answer=source, changes={"definition": f"核对{label}日报中已确认的有效记录"},
                      reason="补充核对范围，避免与全部记录混用")
        assert (await _request(colleague, target, "preview", **fields)).status_code == 403
        review = await _ok(reader, target, "preview", **fields)
        origin = {"edition": 1, "revision_number": 0}
        assert review["answer_origin"] == origin and not review["change_policy"]["recalculates"]
        assert (await _request(reader, target, "publish", receipt=review["receipt"], **fields)).status_code == 403
        assert (await _request(reader, target, "submit", receipt=review["receipt"],
                               changes=fields["changes"], reason=fields["reason"])).status_code == 409
        await _ok(reader, target, "submit", receipt=review["receipt"], **fields)
        pending, = (await _ok(builder, target))["pending"]
        assert pending["answer_origin"] == origin and pending["delta"] == review["delta"]
        assert not any(v in str(pending) for v in (*source.values(), "1050", "L_A"))
        vote = {"proposal_id": pending["id"]}
        check = await _ok(builder, target, "preview", **vote)
        assert check["delta"] == review["delta"] and check["answer_origin"] == origin
        saved = await _ok(builder, target, "publish", receipt=check["receipt"], **vote)
        state = await _ok(builder, saved)
        assert state["current"]["definition"] == fields["changes"]["definition"]
        assert state["history"][0]["answer_origin"] == origin
        event = await session.get(AuditEvent, state["history"][0]["id"])
        assert event.data["answer_origin"] == {**source, **origin, **target}
        assert (await reader.get(url)).status_code == 409
        undo = await _preview(builder, saved, restore_id=state["restore_id"], reason="恢复原有说明")
        restored = await _ok(builder, saved, "publish", **undo)
        current = await _ok(reader, restored)
        assert current["current"]["definition"] == item["definition"]
        assert current["current"]["revision_number"] == 2
        assert (await reader.get(url)).status_code == 409
        historical = (await reader.get(f"/api/chat/turns/{turn['id']}")).json()["turn"]
        assert historical["answer"] == turn["answer"] and historical["run_id"] == turn["run_id"]


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True)
async def test_multi_measure_correction_is_bound_to_one_answer_and_cannot_outlive_its_grant(
        iso_env, daily_objects, monkeypatch):
    session = iso_env[0]
    ask, label, metric, _ = daily_objects
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _checked(session, first)
    second, _, _ = await _companion(session, label, monkeypatch)
    turn = await ask(f"1050{label}12月22日的{metric}和{second}分别是多少？")
    bindings = await _checked(session, turn, queries=2)
    async with aclosing(await auth_env.login("reader")) as reader:
        result = await reader.get(_path(turn))
        assert result.is_success, result.text
        items = {item["name"]: item["ref"] for item in result.json()["items"]}
        assert items == {metric: bindings["reported_value"]["definition_ref"],
                         second: bindings["companion"]["definition_ref"]}
        target = {"ref": items[second]}
        fields = dict(changes={"owner": "门店对账组"}, reason="明确收银对账负责人")
        assert (await _request(reader, target, "preview", answer=_source(first), **fields)).status_code == 409
        wrong_run = {**_source(turn), "run_id": first["run_id"]}
        assert (await _request(reader, target, "preview", answer=wrong_run, **fields)).status_code == 409
        change = await _preview(reader, target, answer=_source(turn), **fields)
        assert (await _request(reader, {"ref": items[metric]}, "submit", **change)).status_code == 409
        await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
        await session.commit()
        assert (await reader.get(_path(turn))).status_code == 409
        assert (await _request(reader, target, "submit", **change)).status_code == 409
        assert not await session.scalar(select(AuditEvent.id).filter_by(action="definition.submit"))
