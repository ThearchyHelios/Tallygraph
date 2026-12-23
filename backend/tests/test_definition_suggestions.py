"""Follow AI-assisted edits through the ordinary business review, trial and undo APIs."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage
import pytest
from sqlalchemy import delete, select

from app.chat import definition_assistant
from app.db.models import AuditEvent
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import EXAMPLES, _catalog, _ok, _preview, _request, _team
from tests.test_definition_rules import SUPPORT, SUBSCRIPTIONS, _check_answer, _trial
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def _script(monkeypatch, changes, quotes, *, questions=(), during_inference=None):
    """Replace only the external provider. The parser, meter, database and grants are real."""
    answers = [{"field": key, "value": value, "citation": quotes[key]} for key, value in changes.items()]
    requests = []

    async def invoke(messages):
        requests.append(json.loads(messages[-1].content))
        if during_inference:
            await during_inference()
        return AIMessage(content=json.dumps({"changes": answers, "questions": questions}, ensure_ascii=False),
                         usage_metadata={"input_tokens": 51, "output_tokens": 26, "total_tokens": 77})

    model = SimpleNamespace(ainvoke=invoke)
    meta = {"model_name": "integration-test", "is_real_llm": True}
    monkeypatch.setattr(definition_assistant, "resolve_monitoring_llm", AsyncMock(return_value=(model, meta)))
    return requests


@pytest.mark.parametrize("scene,kind", [
    (CASES[0], "metric"), (CASES[1], "published"), (CASES[2], "metric"),
], ids=["retail", "support", "subscriptions"])
async def test_only_adopted_changes_survive_review_and_undo_keeps_the_original_evidence(
    iso_env, monkeypatch, scene, kind,
):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    example, counterexample, owner = EXAMPLES[scene[0]]
    edits = dict(owner=owner, example=example, counterexample=counterexample)
    quotes = dict(owner="负责人改为" + owner, example="正例是" + example, counterexample="反例是" + counterexample)
    private = "内部讨论暂时只供个人参考"
    message = "，".join(quotes.values()) + "。" + private
    calls = _script(monkeypatch, edits, quotes)
    async with _team(session, "domain_owner") as (reader, reviewer, builder, _, _):
        items = await _catalog(reader, sid)
        target = dict(datasource_ids=[sid], ref=items[kind]["ref"])
        original = await _ok(reader, target)
        draft = await _ok(reader, target, "suggest", message=message)
        assert draft["suggestion_id"] and draft["changes"] == edits and not draft["questions"]
        assert draft["citations"] == quotes and draft["reasons"].keys() == edits.keys()
        assert draft["audit"]["usage"]["calls"] == 1
        request, = calls
        assert request["message"] == message and not request["options"]
        assert not any(key in str(request) for key in (sid, target["ref"], "eligible_total", "biz_day", "visitor"))
        assert await _ok(reader, target) == original
        assert not (await _ok(reviewer, target))["pending"]
        stored = await session.scalar(select(AuditEvent).filter_by(subject_id=draft["suggestion_id"]))
        assert stored and private not in str(stored.data)
        await session.rollback()

        # Edit the proposed owner, accept the example, discard the counterexample,
        # and independently add a manual field. Only two fields should claim AI evidence.
        changes = dict(owner=owner + "值班人", example=example, definition="用于月末核对" + scene[1])
        adopted = dict(suggestion_id=draft["suggestion_id"], adopted=["owner", "example"])
        request = dict(changes=changes, reason="明确核对范围与答疑人", **adopted)
        expected = {
            "suggestion_id": draft["suggestion_id"], "model_name": "integration-test",
            "fields": {key: dict(reason=draft["reasons"][key], citation=quotes[key], revised=key == "owner")
                       for key in adopted["adopted"]},
        }
        preview = await _ok(reader, target, "preview", **request)
        assert preview["ai"] == expected
        assert {k: delta["after"] for k, delta in preview["delta"].items()} == changes
        assert (await _ok(reader, target, "preview", **{**request, "adopted": list(edits)}))["ai"] == expected
        assert not (await _ok(reader, target, "preview", changes=changes, reason=request["reason"])).get("ai")
        confirmation = dict(request, receipt=preview["receipt"])
        tampered = await _request(reader, target, "submit", **{**confirmation, "adopted": ["example"]})
        assert tampered.status_code == 409 and not (await _ok(reader, target))["history"]
        await _ok(reader, target, "submit", **confirmation)
        review = await _ok(reviewer, target)
        proposal, = review["pending"]
        assert proposal["ai"] == expected and proposal["changes"] == changes
        assert private not in str(review) and counterexample not in str(review)
        assert review["current"] == original["current"]
        proposal_id = proposal["id"]
        invalid = await _request(reviewer, target, "preview", proposal_id=proposal_id, **adopted)
        assert invalid.status_code == 422
        approval = await _ok(reviewer, target, "preview", proposal_id=proposal_id)
        assert approval["ai"] == expected
        published = await _ok(reviewer, target, "publish", receipt=approval["receipt"], proposal_id=proposal_id)
        target["ref"] = published["ref"]
        state = await _ok(builder, target)
        release, submitted = state["history"]
        assert release["ai"] == submitted["ai"] == expected
        assert release["actor"] == "reviewer" and submitted["actor"] == "reader"
        assert not state["pending"] and all(state["current"][k] == v for k, v in changes.items())
        stale = dict(request, changes={"owner": owner})
        assert (await _request(reader, target, "preview", **stale)).status_code == 409

        undo = dict(restore_id=release["id"], reason="答疑分工有调整，先恢复原有说明")
        assert (await _request(builder, target, "preview", **undo, **adopted)).status_code == 422
        revert = await _ok(builder, target, "preview", **undo)
        assert not revert.get("ai")
        target["ref"] = (await _ok(builder, target, "publish", **undo, receipt=revert["receipt"]))["ref"]
        restored = await _ok(reader, target)
        assert all(restored["current"].get(key, "") == original["current"].get(key, "") for key in changes)
        undo_event, original_event, request_event = restored["history"]
        assert not undo_event.get("ai") and undo_event["restore_id"] == release["id"]
        assert original_event["ai"] == request_event["ai"] == expected
        assert len(calls) == 1


async def test_cannot_reuse_another_users_adoption_or_rebind_it_to_a_same_name_definition(iso_env, monkeypatch):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    quote = "负责人改为服务质量组"
    changes = {"owner": "服务质量组"}
    _script(monkeypatch, changes, {"owner": quote})
    async with _team(session, "caliber_owner") as (reader, reviewer, _, _, _):
        items = await _catalog(reader, sid)
        target = dict(datasource_ids=[sid], ref=items["metric"]["ref"])
        sibling = dict(target, ref=items["published"]["ref"])
        draft = await _ok(reader, target, "suggest", message=quote)
        request = dict(changes=changes, reason="确定答疑人", suggestion_id=draft["suggestion_id"], adopted=["owner"])
        for client, entry, overrides in (
            (reviewer, target, {}), (reader, sibling, {}), (reader, target, {"suggestion_id": "0" * 32}),
            (reader, target, {"adopted": ["definition"]}), (reader, target, {"adopted": []}),
            (reader, target, {"suggestion_id": ""}),
        ):
            denied = await _request(client, entry, "preview", **{**request, **overrides})
            assert denied.status_code == 409 and quote not in denied.text
            assert not (await _ok(client, entry))["history"]
        valid = await _preview(reader, target, **request)
        assert (await _request(reviewer, target, "publish", **valid)).status_code == 409


async def test_retry_is_idempotent_but_identical_text_with_other_evidence_requires_withdrawal(iso_env, monkeypatch):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    quote = "负责人改为收款核对组"
    change = dict(changes={"owner": "收款核对组"}, reason="核对日常收款")
    _script(monkeypatch, change["changes"], {"owner": quote})
    async with _team(session, "domain_owner") as (reader, reviewer, _, _, _):
        target = dict(datasource_ids=[sid], ref=(await _catalog(reader, sid))["metric"]["ref"])
        first, second = [await _ok(reader, target, "suggest", message=quote) for _ in range(2)]
        assert first["suggestion_id"] != second["suggestion_id"]
        initial = await _preview(reader, target, **change, suggestion_id=first["suggestion_id"], adopted=["owner"])
        await _ok(reader, target, "submit", **initial)
        await _ok(reader, target, "submit", **initial)
        alternate = await _preview(reader, target, **change, suggestion_id=second["suggestion_id"], adopted=["owner"])
        manual = await _preview(reader, target, **change)
        for replacement in (alternate, manual):
            refused = await _request(reader, target, "submit", **replacement)
            assert refused.status_code == 409
        pending, = (await _ok(reviewer, target))["pending"]
        assert pending["ai"]["suggestion_id"] == first["suggestion_id"]
        await _ok(reader, target, "withdraw", proposal_id=pending["id"])
        await _ok(reader, target, "submit", **alternate)
        pending, = (await _ok(reviewer, target))["pending"]
        assert pending["ai"]["suggestion_id"] == second["suggestion_id"]


@pytest.mark.parametrize("scene,key,value,quote,old,new", [
    (CASES[0], "population", "all", "统计全部记录", 53, 853),
    (SUPPORT, "aggregation", "average", "计算平均处理时长", 53, 26.5),
    (SUBSCRIPTIONS, "aggregation", "count", "统计非空记录数，不去重", 1, 2),
], ids=["retail", "support", "subscriptions"])
async def test_accepting_a_calculation_still_requires_an_independent_ledger_and_a_fresh_undo_trial(
    iso_env, monkeypatch, scene, key, value, quote, old, new,
):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])
    changes = {key: value}
    calls = _script(monkeypatch, changes, {key: quote})
    draft = await _ok(client, target, "suggest", message=quote)
    assert draft["changes"] == changes
    assert calls[0]["options"] == (await _ok(client, target))["options"]
    body = dict(changes=changes, reason="与台账统计方式一致", suggestion_id=draft["suggestion_id"], adopted=[key])
    assert (await _request(client, target, "preview", **body)).status_code == 422
    assert (await _request(client, target, "preview", **body, trial=_trial(old))).status_code == 422
    await _check_answer(session, old, 1)
    preview = await _ok(client, target, "preview", **body, trial=_trial(new))
    assert preview["ai"]["fields"] == {key: dict(reason=draft["reasons"][key], citation=quote, revised=False)}
    publication = await _ok(client, target, "publish", **body, trial=_trial(new), receipt=preview["receipt"])
    target["ref"] = publication["ref"]
    await _check_answer(session, new, 2)
    event, = (await _ok(client, target))["history"]
    assert event["ai"] == preview["ai"]
    undo = dict(restore_id=event["id"], reason="业务台账继续使用旧口径")
    assert (await _request(client, target, "preview", **undo)).status_code == 422
    approved = await _preview(client, target, **undo, trial=_trial(old))
    target["ref"] = (await _ok(client, target, "publish", **approved))["ref"]
    await _check_answer(session, old, 3)
    restored, earlier = (await _ok(client, target))["history"]
    assert not restored.get("ai") and earlier["ai"] == preview["ai"] and len(calls) == 1


async def test_uncertainty_or_missing_model_creates_no_suggestion_and_manual_edit_remains_available(
    iso_env, monkeypatch,
):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[2])
    target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])
    _script(monkeypatch, {}, {}, questions=["owner"])
    uncertain = await _ok(client, target, "suggest", message="谁来负责还不确定")
    assert uncertain["questions"] and not uncertain["suggestion_id"] and not uncertain["changes"]
    monkeypatch.setattr(definition_assistant, "resolve_monitoring_llm",
                        AsyncMock(return_value=(None, {"is_real_llm": False})))
    missing = await _request(client, target, "suggest", message="负责人改成会员运营组")
    assert missing.status_code == 503 and "手工" in missing.text
    assert not (await _ok(client, target))["history"]
    assert not await session.scalar(select(AuditEvent.id).filter_by(action="definition.suggest"))
    approval = await _preview(client, target, changes={"owner": "会员运营组"}, reason="本月答疑安排")
    target["ref"] = (await _ok(client, target, "publish", **approval))["ref"]
    event, = (await _ok(client, target))["history"]
    assert not event.get("ai") and event["changes"] == {"owner": "会员运营组"}


async def test_replace_metric_while_model_is_working_discards_answer_and_audit_record(iso_env, monkeypatch):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    target = dict(datasource_ids=[sid], ref=(await _catalog(client, sid))["metric"]["ref"])

    async def replace():
        metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
        metric.version += 1
        await session.commit()

    message = "负责人改为收款核对组"
    calls = _script(monkeypatch, {"owner": "收款核对组"}, {"owner": message}, during_inference=replace)
    refused = await _request(client, target, "suggest", message=message)
    assert len(calls) == 1 and refused.status_code == 409 and "收款核对组" not in refused.text
    assert not await session.scalar(select(AuditEvent.id).filter_by(action="definition.suggest"))
    current = (await _catalog(client, sid))["metric"]["ref"]
    assert current != target["ref"]
    state = await _ok(client, dict(target, ref=current))
    assert not state["history"] and not state["current"]["owner"]


async def test_access_revoked_during_inference_discards_suggestion_and_prevents_retry(iso_env, monkeypatch):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])

    async def revoke():
        await session.execute(delete(AppGrant).filter_by(principal="reader"))
        await session.commit()

    message = "负责人改为客服组"
    calls = _script(monkeypatch, {"owner": "客服组"}, {"owner": message}, during_inference=revoke)
    async with _team(session, "domain_owner") as (reader, _, _, _, _):
        target = dict(datasource_ids=[sid], ref=(await _catalog(reader, sid))["published"]["ref"])
        for _ in range(2):
            denied = await _request(reader, target, "suggest", message=message)
            assert denied.status_code == 409 and "客服组" not in denied.text
        assert len(calls) == 1
        assert not await session.scalar(select(AuditEvent.id).filter_by(action="definition.suggest"))
