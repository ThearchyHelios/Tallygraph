"""Review a rule and its explanation together, then ask against the live metric after each decision."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.data import catalog
from app.db.models_metrics import SemanticMetric
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _preview, _request, _team
from tests.test_ledger_nlchange import _acting, _keys_of, _no_internals
from tests.test_metric_maintenance import DAY, ask
from tests.test_modeling_onboarding import iso_env  # noqa: F401

SUPPORT = ("support", "工单处理时长", "分钟", "SUM(amount)", "求和", "有效工单用时")
SUBSCRIPTIONS = ("subscriptions", "会员访问量", "次", "COUNT(DISTINCT visitor)", "去重计数", "付费会员")
VALID = "仅计入目录确认的有效记录"


def _trial(value):
    return {"date_from": DAY, "date_to": DAY, "expected_value": str(value)}


async def _check_answer(session, expected, edition):
    query = select(SemanticMetric).filter_by(key="eligible_total").execution_options(populate_existing=True)
    row = await session.scalar(query)
    assert row.version == edition
    with _acting("reader"):
        assert await ask(row) == [[expected]]


@pytest.mark.parametrize("scene,key,choice,before,after,old,new,explanation", [
    (CASES[0], "population", "all", VALID, "全部记录", 53, 853, "收银交接时核对所有记录，含撤销款项"),
    (SUPPORT, "aggregation", "average", "求和", "算术平均值", 53, 26.5, "核对每张有效工单的平均处理时长"),
    (SUBSCRIPTIONS, "aggregation", "count", "去重计数", "统计非空记录数", 1, 2, "同一会员多次访问分别计入"),
], ids=["retail", "support", "subscriptions"])
async def test_publish_check_real_answer_and_reverse_rule_and_explanation(
    iso_env, scene, key, choice, before, after, old, new, explanation,
):
    session, _, _ = iso_env
    sid, asset = await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (reader, reviewer, builder, _, _):
        items = await _catalog(reader, sid)
        original = await _catalog(reader, sid, [item["ref"] for item in items.values()])
        metric, sibling = original["metric"], original["published"]
        assert sibling["name"] == metric["name"]
        target = {"datasource_ids": [sid], "ref": metric["ref"]}
        state = await _ok(builder, target)
        assert state["options"][key] and any(
            item["value"] == choice and item["label"] == after and not item["current"]
            for item in state["options"][key]
        )
        body = dict(changes={key: choice, "owner": "核账组", "definition": explanation},
                    reason="对齐业务台账与日常用法", trial=_trial(new))
        for limited in (reader, reviewer):
            assert not (await _ok(limited, target)).get("options")
            assert (await _request(limited, target, "preview", **body)).status_code == 403

        review = await _ok(builder, target, "preview", **body)
        assert review["delta"] == {
            key: {"before": before, "after": after}, "owner": {"before": "", "after": "核账组"},
            "definition": {"before": metric["definition"], "after": explanation},
        }
        assert (review["trial"]["previous_value"], review["trial"]["new_value"]) == (old, new)
        await _check_answer(session, old, 1)
        refused = await _request(reviewer, target, "publish", **body, receipt=review["receipt"])
        assert refused.status_code == 403
        publication = await _ok(builder, target, "publish", **body, receipt=review["receipt"])
        assert publication["ref"] != target["ref"]
        assert (await _request(builder, target, "publish", **body, receipt=review["receipt"])).status_code == 409
        target["ref"] = publication["ref"]
        state = await _ok(builder, target)
        event, = state["history"]
        assert event["id"] == state["restore_id"] and event["can_restore"]
        assert event["trial"] == review["trial"] and event["delta"] == review["delta"]
        assert event["actor"] == "builder" and event["reason"] == body["reason"]
        field = "inclusion" if key == "population" else "calculation"
        seen = await _catalog(reader, sid, [target["ref"], sibling["ref"]])
        assert seen["published"] == sibling
        assert seen["metric"][field] == after and seen["metric"]["definition"] == explanation
        assert seen["metric"]["owner"] == "核账组"
        await _check_answer(session, new, 2)
        for limited in (reader, reviewer):
            restricted = await _ok(limited, target)
            _no_internals([restricted], workflow_id=asset["workflow_id"])
            assert not restricted.get("options")
            assert _keys_of(restricted).isdisjoint({
                "trial", "previous_value", "new_value", "expected_value", "review_id", "inverse", "rule_context",
            })
            assert not restricted["restore_id"] and not any(item["can_restore"] for item in restricted["history"])

        undo = dict(restore_id=event["id"], reason="本月仍按原口径对账")
        assert (await _request(builder, target, "preview", **undo)).status_code == 422
        undo["trial"] = _trial(old)
        reverse = await _ok(builder, target, "preview", **undo)
        assert (reverse["trial"]["previous_value"], reverse["trial"]["new_value"]) == (new, old)
        assert reverse["delta"] == {k: {"before": d["after"], "after": d["before"]}
                                    for k, d in review["delta"].items()}
        restored = await _ok(builder, target, "publish", receipt=reverse["receipt"], **undo)
        target["ref"] = restored["ref"]
        state = await _ok(builder, target)
        restoration, earlier = state["history"]
        assert earlier["id"] == event["id"] == restoration["restore_id"]
        assert earlier["trial"] == review["trial"] and restoration["trial"] == reverse["trial"]
        seen = await _catalog(reader, sid, [target["ref"], sibling["ref"]])
        assert seen["published"] == sibling
        for item in ("definition", "owner", "inclusion", "calculation", "aliases", "date_basis"):
            assert seen["metric"][item] == metric[item]
        await _check_answer(session, old, 3)


async def test_tampered_ledger_or_meaning_does_not_publish_even_the_explanation(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    items = await _catalog(client, sid)
    target = {"datasource_ids": [sid], "ref": items["metric"]["ref"]}
    changes = {"population": "all", "owner": "核账组"}
    reason = "与收银明细核对"
    trial = _trial(853)
    wrong = await _request(client, target, "preview", changes=changes, reason=reason, trial=_trial(53))
    assert wrong.status_code == 422 and "不一致" in wrong.text
    review = await _preview(client, target, changes=changes, reason=reason, trial=trial)
    wrong = await _request(client, target, "publish", **{**review, "trial": _trial(852)})
    assert wrong.status_code == 422 and "不一致" in wrong.text
    for altered in [
        {"changes": {**changes, "owner": "代班组"}},
        {"trial": {**_trial(924), "date_to": "2026-12-21"}},
    ]:
        result = await _request(client, target, "publish", **{**review, **altered})
        assert result.status_code == 409, result.text
    prior = await _ok(client, target)
    assert not prior["history"] and prior["current"]["owner"] == ""
    assert prior["current"]["inclusion"] == VALID
    sibling = {**target, "ref": items["published"]["ref"]}
    assert not (await _ok(client, sibling)).get("options")
    assert (await _request(client, sibling, "preview", changes=changes, trial=trial, reason=reason)).status_code == 422
    entry = await catalog.read_entry(session, sid, "facts")
    notes = {**entry.notes, "valid_filter": catalog.make_item("eligible = 1 AND amount > 0", "human", "confirmed")}
    await catalog.write_entry(session, sid, "facts", notes, if_version=entry.version, actor="editor")
    assert (await _request(client, target, "publish", **review)).status_code == 409
    assert not (await _ok(client, target))["history"]


async def test_restoring_valid_rows_cannot_reinterpret_a_replaced_catalog_condition(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    target = {"datasource_ids": [sid], "ref": (await _catalog(client, sid))["metric"]["ref"]}
    approval = await _preview(client, target, changes={"population": "all"}, reason="核对全部收款", trial=_trial(853))
    target["ref"] = (await _ok(client, target, "publish", **approval))["ref"]
    restore_id = (await _ok(client, target))["restore_id"]
    assert restore_id
    entry = await catalog.read_entry(session, sid, "facts")
    notes = {**entry.notes, "valid_filter": catalog.make_item("eligible = 0", "human", "confirmed")}
    await catalog.write_entry(session, sid, "facts", notes, if_version=entry.version, actor="editor")
    # A fresh check would agree with this amount, but that is not the population originally published.
    response = await _request(client, target, "preview", restore_id=restore_id, reason="恢复原口径", trial=_trial(800))
    assert response.status_code == 409, response.text
    state = await _ok(client, target)
    assert len(state["history"]) == 1 and state["current"]["inclusion"] == "全部记录"
    assert not state["restore_id"] and not state["history"][0]["can_restore"]


async def test_boolean_confirmation_cannot_stand_in_for_one_unique_member(iso_env):
    _, client, _ = iso_env
    scene = ("subscriptions", "会员访问量", "人", "COUNT(visitor)", "统计非空记录数", "付费会员")
    sid, _ = await prepare_guide(iso_env, scene)
    target = {"datasource_ids": [sid], "ref": (await _catalog(client, sid))["metric"]["ref"]}
    change = dict(changes={"aggregation": "distinct_count"}, reason="按会员去重")
    valid = await _ok(client, target, "preview", **change, trial={**_trial(1), "expected_value": 1})
    assert valid["trial"]["previous_value"] == 2 and valid["trial"]["new_value"] == 1
    refused = await _request(client, target, "preview", **change, trial={**_trial(1), "expected_value": True})
    assert refused.status_code == 422
