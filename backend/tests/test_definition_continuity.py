"""Preserve what a reader reviewed across guidance, calculation and proposal changes."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.chat import job
from app.data.semantic_metrics import update_metric
from app.db.models_metrics import SemanticMetric
from tests.test_chat_clarification import _ask, _assert_asked
from tests.test_chat_definition_choice import click, definitions
from tests.test_chat_turns import _conversation
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _preview, _request, _team
from tests.test_definition_rules import SUBSCRIPTIONS, _check_answer, _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _target(client, sid, kind="metric"):
    return {"datasource_ids": [sid], "ref": (await _catalog(client, sid))[kind]["ref"]}


async def _publish(client, target, reason, **edits):
    reviewed = await _preview(client, target, reason=reason, **edits)
    result = await _ok(client, target, "publish", **reviewed)
    assert result["ref"] != target["ref"]
    target["ref"] = result["ref"]
    return await _ok(client, target)


async def test_undo_can_restore_a_native_description_longer_than_the_new_input_limit(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    original = "月度核对仅限有效结算记录，详情应与实际运营台账一致。" * 24
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    await update_metric(session, metric.id, {"description": original})
    await session.commit()
    target = await _target(client, sid)
    assert (await _ok(client, target))["current"]["definition"] == original
    result = await _publish(client, target, "按所有收款核对交接单",
                            changes={"definition": "核对所有收款", "population": "all"}, trial=_trial(853))
    assert result["history"][0]["can_restore"]
    await _check_answer(session, 853, 3)
    restored = await _publish(client, target, "恢复原交接方式", restore_id=result["restore_id"], trial=_trial(53))
    assert restored["current"]["definition"] == original
    assert restored["history"][0]["delta"]["definition"]["after"] == original
    await _check_answer(session, 53, 4)
    # Only the stored original may round-trip. New prose still has a length limit.
    refusal = await _request(client, target, "preview", changes={"definition": original + "新增说明"}, reason="补充")
    assert refusal.status_code == 422


async def test_rule_preview_retires_superseded_examples_and_undo_restores_them(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    target = await _target(client, sid)
    native = (await _ok(client, target))["current"]["definition"]
    notes = {
        "definition": "实收金额只统计已结算收款", "owner": "收款组",
        "inclusions": "结算完成的交易", "exclusions": "已撤销收款",
        "example": "成功收款并结算", "counterexample": "付款后当日撤销",
    }
    await _publish(client, target, "核对有效收款", changes=notes)
    changes = {"population": "all", "example": "收款及其撤销均列入交接单"}
    draft = dict(changes=changes, trial=_trial(853), reason="核对交接单")
    review = await _ok(client, target, "preview", **draft)
    assert "owner" not in review["delta"]
    expected = {"definition": native, "inclusions": "", "exclusions": "", "counterexample": "",
                "example": changes["example"]}
    for key, value in expected.items():
        assert review["delta"][key] == {"before": notes[key], "after": value}
    assert (await _ok(client, target))["current"]["exclusions"] == notes["exclusions"]
    target["ref"] = (await _ok(client, target, "publish", receipt=review["receipt"], **draft))["ref"]
    published = await _ok(client, target)
    assert published["history"][0]["delta"] == review["delta"]
    current = (await _catalog(client, sid, [target["ref"]]))["metric"]
    assert current["owner"] == notes["owner"] and current["inclusion"] == "全部记录"
    for key, value in expected.items():
        assert current.get(key, "") == value
    await _check_answer(session, 853, 2)
    restored = await _publish(client, target, "继续按原说明核对", restore_id=published["restore_id"], trial=_trial(53))
    assert all(restored["current"][key] == value for key, value in notes.items())
    await _check_answer(session, 53, 3)


async def test_reversing_successive_rule_edits_reopens_the_previous_decision(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, SUBSCRIPTIONS)
    target = await _target(client, sid)
    await _check_answer(session, 1, 1)
    all_visitors = await _publish(client, target, "统计全部到访会员", changes={"population": "all"}, trial=_trial(2))
    first = all_visitors["restore_id"]
    await _check_answer(session, 2, 2)
    visits = await _publish(client, target, "改按到访次数", changes={"aggregation": "count"}, trial=_trial(3))
    second = visits["restore_id"]
    await _check_answer(session, 3, 3)
    reopened = await _publish(client, target, "恢复每人一次", restore_id=second, trial=_trial(2))
    assert next(item for item in reopened["history"] if item["id"] == first)["can_restore"]
    await _check_answer(session, 2, 4)
    restored = await _publish(client, target, "恢复仅统计有效会员", restore_id=first, trial=_trial(1))
    assert [event["restore_id"] for event in restored["history"][:2]] == [first, second]
    assert restored["current"]["calculation"] == "去重计数"
    assert restored["current"]["inclusion"] == "仅计入目录确认的有效记录"
    await _check_answer(session, 1, 5)


async def test_an_older_reversal_cannot_overwrite_a_later_reversal_of_the_same_field(iso_env):
    _, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    target = await _target(client, sid)
    first = await _publish(client, target, "确认收款负责人", changes={"owner": "第一收款组"})
    second = await _publish(client, target, "交接收款事项", changes={"owner": "第二收款组"})
    third = await _publish(client, target, "交接延迟", restore_id=second["restore_id"])
    assert third["current"]["owner"] == "第一收款组"
    stale = await _preview(client, target, restore_id=third["restore_id"], reason="交接继续")
    fourth = await _publish(client, target, "暂不指定负责人", restore_id=first["restore_id"])
    latest, older = fourth["history"][:2]
    assert latest["number"] == 4 and latest["can_restore"]
    assert older["id"] == third["restore_id"] and not older["can_restore"]
    assert (await _request(client, target, "publish", **stale)).status_code == 409
    refused = await _request(client, target, "preview", restore_id=older["id"], reason="交接继续")
    assert refused.status_code == 409
    current = await _ok(client, target)
    assert current["current"]["owner"] == "" and current["history"] == fourth["history"]


@pytest.mark.parametrize("decision", ["withdraw", "reject"])
async def test_stale_suggestions_remain_visible_until_resolved_then_can_be_resubmitted(iso_env, decision):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    async with _team(session, "domain_owner") as (reader, reviewer, _, _, _):
        target = await _target(reader, sid)
        edits = dict(changes={"owner": "服务组"}, reason="确认答疑人")
        suggestion = await _preview(reader, target, **edits)
        await _ok(reader, target, "submit", **suggestion)
        old, = (await _ok(reviewer, target))["pending"]
        approval = await _preview(reviewer, target, proposal_id=old["id"])
        await _publish(reviewer, target, "补充培训例子", changes={"example": "已解决且未重开的工单"})
        for user in (reader, reviewer):
            assert (await _catalog(user, sid))["metric"]["pending"]
            pending, = (await _ok(user, target))["pending"]
            assert pending["id"] == old["id"] and pending["stale"]
        assert (await _request(reviewer, target, "preview", proposal_id=old["id"])).status_code == 409
        assert (await _request(reviewer, target, "publish", **approval)).status_code == 409
        if decision == "withdraw":
            await _ok(reader, target, "withdraw", proposal_id=old["id"])
        else:
            await _ok(reviewer, target, "reject", proposal_id=old["id"], reason="请按新说明核对")
        assert not (await _ok(reader, target))["pending"]
        assert not (await _catalog(reviewer, sid))["metric"]["pending"]
        updated = await _preview(reader, target, **edits)
        await _ok(reader, target, "submit", **updated)
        fresh, = (await _ok(reviewer, target))["pending"]
        assert fresh["id"] != old["id"] and not fresh.get("stale")
        approved = await _preview(reviewer, target, proposal_id=fresh["id"])
        target["ref"] = (await _ok(reviewer, target, "publish", **approved))["ref"]
        state = await _ok(reader, target)
        assert state["current"]["owner"] == "服务组" and state["current"]["example"] == "已解决且未重开的工单"


@pytest.mark.parametrize("kind", ["metric", "published"])
async def test_comparison_cannot_confirm_a_new_explanation_the_reader_never_saw(iso_env, monkeypatch, kind):
    _, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    target = await _target(client, sid, kind)
    await _publish(client, target, "核对月报", changes={"definition": "仅适用于月末核对"})
    cid = await _conversation(client)
    first = await _ask(client, cid, [sid], "2026年12月20日实收金额是多少？")
    await _assert_asked(first)
    options = await definitions(client, first)
    index = next(i for i, row in enumerate(options) if row["kind"] == kind)
    shown = options[index]
    assert shown["revision_number"] == 1 and shown["ref"] == target["ref"]
    changed = await _publish(client, target, "调整核对用途", changes={"definition": "只适用于月中报表"})
    assert changed["current"]["edition"] == shown["edition"] and changed["current"]["revision_number"] == 2
    refreshed = await client.get(f"/api/chat/turns/{first['id']}/definitions")
    assert refreshed.status_code == 409 and "items" not in refreshed.json()
    # A stale choice must be refused before dispatching a background query.
    monkeypatch.setattr(job.manager, "start", lambda _: pytest.fail("旧选择不应进入取数队列"))
    refused = await click(client, cid, [sid], first, index)
    assert refused.status_code == 409, refused.text
