"""Readers suggest business explanations. Authorized maintainers review, publish and undo them."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

import pytest
from sqlalchemy import delete, func, select

from app.auth import remember_settings
from app.db.models import Run
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, ENDPOINT, prepare_guide
from tests.test_ledger_nlchange import _no_internals
from tests.test_modeling_onboarding import iso_env  # noqa: F401

MAINTAIN = ENDPOINT + "/maintenance"
EXAMPLES = {
    "retail": ("顾客完成付款并结算", "顾客撤销付款", "收款核对组"),
    "support": ("问题已解决且未重开", "问题已重新打开", "服务质量组"),
    "subscriptions": ("会员付费后仍在有效期内", "会员已过期", "会员运营组"),
}


@asynccontextmanager
async def _team(session, group):
    """Use the actual local login, group and application grants on the isolated app database."""
    async with AsyncExitStack() as stack:
        stack.callback(remember_settings, {})
        admin = await auth_env.turn_on_local(admin="editor")
        stack.push_async_callback(admin.aclose)
        enabled = await admin.put("/api/auth/settings", json={"user_can_chat": True})
        assert enabled.status_code == 200 and enabled.json()["user_can_chat"]
        clients = {}
        for name in ("reader", "reviewer", "builder"):
            await auth_env.make_user(name, "builder" if name == "builder" else "user")
            clients[name] = await auth_env.login(name)
            stack.push_async_callback(clients[name].aclose)
        created = await admin.post("/api/groups", json={"name": group})
        assert created.status_code == 201, created.text
        members = f"/api/groups/{created.json()['id']}/members"
        assert (await admin.put(members, json={"members": ["reviewer"]})).status_code == 200
        aid = await session.scalar(select(AppGrant.app_id).filter_by(principal="reader"))
        session.add(AppGrant(app_id=aid, principal_kind="user", principal="reviewer", role="use"))
        await session.commit()
        yield clients["reader"], clients["reviewer"], clients["builder"], admin, members


async def _catalog(client, sid, refs=()):
    result = await client.post(ENDPOINT, json={"datasource_ids": [sid], "refs": list(refs)})
    assert result.status_code == 200, result.text
    return {item["kind"]: item for item in result.json()["items"]}


async def _request(client, target, action="state", **fields):
    return await client.post(MAINTAIN, json={**target, "action": action, **fields})


async def _ok(client, target, action="state", **fields):
    result = await _request(client, target, action, **fields)
    assert result.status_code == 200, result.text
    return result.json()


async def _preview(client, target, **fields):
    preview = await _ok(client, target, "preview", **fields)
    assert preview["receipt"]
    return {**fields, "receipt": preview["receipt"]}


@pytest.mark.parametrize("scene,kind,group", [
    (CASES[0], "metric", "domain_owner"),
    (CASES[1], "published", "caliber_owner"),
    (CASES[2], "metric", "caliber_owner"),
], ids=["retail", "support", "subscriptions"])
async def test_reader_suggests_owner_reviews_and_builder_restores_original(iso_env, scene, kind, group):
    session, _, _ = iso_env
    sid, asset = await prepare_guide(iso_env, scene)
    count = select(func.count()).select_from(Run)
    runs = await session.scalar(count)
    example, counterexample, owner = EXAMPLES[scene[0]]
    changes = {"definition": "供月末核对" + scene[1] + "使用", "owner": owner}
    if kind == "metric":
        changes.update(example=example, counterexample=counterexample, inclusions=scene[-1], exclusions=counterexample)
    reason = "同名月报用途容易混淆，补充适用场景和核对人"
    async with _team(session, group) as (reader, reviewer, builder, admin, members):
        items = await _catalog(reader, sid)
        refs = [item["ref"] for item in items.values()]
        original = await _catalog(reader, sid, refs)
        ref = items[kind]["ref"]
        target = {"datasource_ids": [sid], "ref": ref}
        state = await _ok(reader, target)
        assert not state["can_publish"] and state["current"]["ref"] == ref
        assert (await _ok(reviewer, target))["can_publish"]
        assert (await _ok(builder, target))["can_publish"]
        preview = await _ok(reader, target, "preview", changes=changes, reason=reason)
        assert preview["reason"] == reason and preview["impact"] == {"scope": "restricted"}
        assert preview["delta"] == {
            field: {"before": original[kind].get(field, ""), "after": value}
            for field, value in changes.items()
        }
        suggestion = {"changes": changes, "reason": reason, "receipt": preview["receipt"]}
        assert (await _request(reader, target, "publish", **suggestion)).status_code == 403
        assert (await _ok(reader, target))["history"] == []
        await _ok(reader, target, "submit", **suggestion)
        assert (await _catalog(reader, sid))[kind]["pending"]
        assert (await _catalog(reviewer, sid))[kind]["pending"]
        review = await _ok(reviewer, target)
        proposal, = review["pending"]
        assert proposal["changes"] == changes and proposal["reason"] == reason
        assert await _catalog(reader, sid, refs) == original
        approval = await _preview(reviewer, target, proposal_id=proposal["id"])
        # Group changes take effect even with a valid preview in an open browser tab.
        assert (await admin.put(members, json={"members": []})).status_code == 200
        assert (await _request(reviewer, target, "publish", **approval)).status_code == 403
        assert not (await _catalog(reviewer, sid))[kind]["pending"]
        assert (await _ok(reviewer, target))["history"] == []
        assert (await _request(reviewer, target, "submit", **suggestion)).status_code == 409
        assert (await admin.put(members, json={"members": ["reviewer"]})).status_code == 200
        approval = await _preview(reviewer, target, proposal_id=proposal["id"])
        published = await _ok(reviewer, target, "publish", **approval)
        assert published["ref"] != ref
        assert (await _request(reviewer, target, "publish", **approval)).status_code == 409
        assert (await _request(reader, target)).status_code == 409
        target["ref"] = published["ref"]
        refs = [published["ref"] if old == ref else old for old in refs]
        seen = await _catalog(reader, sid, refs)
        sibling = "metric" if kind == "published" else "published"
        assert seen[sibling] == original[sibling]
        assert all(seen[kind][field] == value for field, value in changes.items())
        for field in ("edition", "date_basis", "calculation", "grain", "inclusion", "aliases"):
            assert seen[kind][field] == original[kind][field]
        state = await _ok(reader, target)
        _no_internals([state], workflow_id=asset["workflow_id"])
        assert not state["pending"]
        assert not (await _catalog(reader, sid))[kind]["pending"]
        release, = [event for event in state["history"] if event["action"] == "publish"]
        assert release["reason"] == reason and release["proposal_id"] == proposal["id"]
        assert not release["can_restore"] and not state["restore_id"]
        assert release["delta"] == preview["delta"]
        assert release["actor"] == "reviewer" and release["verified"] and release["number"] == 1
        restore = await _preview(builder, target, restore_id=release["id"], reason="业务组要求恢复原说明")
        undone = await _ok(builder, target, "publish", **restore)
        assert undone["ref"] not in refs + [ref]
        assert (await _request(builder, target, "publish", **restore)).status_code == 409
        target["ref"] = undone["ref"]
        restored = await _ok(reviewer, target)
        assert sorted(e["action"] for e in restored["history"]) == ["publish", "publish", "submit"]
        rollback, retained, submitted = restored["history"]
        assert retained["id"] == release["id"] and submitted["actor"] == "reader"
        assert rollback["restore_id"] == release["id"] and rollback["actor"] == "builder"
        reread = (await _catalog(reader, sid, [undone["ref"]]))[kind]
        assert reread == {**original[kind], "ref": undone["ref"], "revision_number": 2}
        assert await session.scalar(count) == runs


async def test_pending_suggestion_can_be_withdrawn_or_rejected_but_never_revived(iso_env):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    async with _team(session, "domain_owner") as (reader, reviewer, _, _, _):
        ref = (await _catalog(reader, sid))["published"]["ref"]
        target = {"datasource_ids": [sid], "ref": ref}
        original = await _catalog(reader, sid, [ref])
        for decision, owner in (("withdraw", "客服组"), ("reject", "客户体验组")):
            fields = await _preview(reader, target, changes={"owner": owner}, reason="明确月末核对人")
            await _ok(reader, target, "submit", **fields)
            proposal, = (await _ok(reviewer, target))["pending"]
            pid = proposal["id"]
            approval = await _preview(reviewer, target, proposal_id=pid)
            assert (await _request(reviewer, target, "withdraw", proposal_id=pid)).status_code == 403
            denied = await _request(reader, target, "reject", proposal_id=pid, reason="还需核实")
            assert denied.status_code == 403
            if decision == "withdraw":
                await _ok(reader, target, "withdraw", proposal_id=pid)
            else:
                assert (await _request(reviewer, target, "reject", proposal_id=pid)).status_code == 422
                await _ok(reviewer, target, "reject", proposal_id=pid, reason="还需核实")
            assert (await _request(reviewer, target, "publish", **approval)).status_code == 409
            state = await _ok(reader, target)
            assert not state["pending"] and not (await _catalog(reader, sid))["published"]["pending"]
            assert state["history"][0]["action"] == decision and state["history"][0]["proposal_id"] == pid
            if decision == "reject":
                assert state["history"][0]["reason"] == "还需核实"
                assert (await _request(reader, target, "withdraw", proposal_id=pid)).status_code == 409
        history = (await _ok(reviewer, target))["history"]
        assert sorted(e["action"] for e in history) == ["reject", "submit", "submit", "withdraw"]
        assert await _catalog(reader, sid, [ref]) == original
        await session.execute(delete(AppGrant).filter_by(principal="reviewer"))
        await session.commit()
        denied = await _request(reviewer, target)
        assert denied.status_code == 409 and "客户体验组" not in denied.text


async def test_confirmation_covers_exact_text_reason_target_and_native_edition(iso_env):
    session, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[2])
    items = await _catalog(client, sid)
    target = {"datasource_ids": [sid], "ref": items["metric"]["ref"]}
    other = {**target, "ref": items["published"]["ref"]}
    changes = {"owner": "会员运营组"}
    reason = "核对续费情况"
    for invalid in (
        {"changes": changes}, {"changes": changes, "reason": "  "},
        {"changes": {"definition": "核对有效付费会员"}, "reason": reason},
        {"changes": {"example": "有效会员", "counterexample": "有效会员"}, "reason": reason},
        {"changes": {"inclusions": "试用会员", "exclusions": "试用会员"}, "reason": reason},
        {"changes": {"definition": "SELECT visitor FROM facts"}, "reason": reason},
        {"changes": changes, "reason": "核对 biz_day"},
        {"changes": {"date_basis": "会员到期日"}, "reason": reason},
    ):
        assert (await _request(client, target, "preview", **invalid)).status_code == 422
    approved = await _preview(client, target, changes=changes, reason=reason)
    assert (await _request(client, target, "publish", changes=changes, reason=reason)).status_code == 409
    for entry, override in ((other, {}), (target, {"reason": "改为核对退款"}),
                            (target, {"changes": {"owner": "财务组"}})):
        refused = await _request(client, entry, "publish", **{**approved, **override})
        assert refused.status_code == 409, refused.text
        assert not (await _ok(client, entry))["history"]
    target["ref"] = (await _ok(client, target, "publish", **approved))["ref"]
    update = await _preview(client, target, changes={"owner": "会员组"}, reason="核对人调整")
    metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
    metric.version += 1
    await session.commit()
    stale = await _request(client, target, "publish", **update)
    assert stale.status_code == 409 and "会员运营组" not in stale.text
    replacement = (await _catalog(client, sid))["metric"]["ref"]
    assert replacement != target["ref"]
    current = await _ok(client, {**target, "ref": replacement})
    assert current["current"]["owner"] == "" and not current["restore_id"]
    assert current["history"][0]["changes"] == changes
    refused = await _request(client, {**target, "ref": replacement}, "preview",
                             restore_id=current["history"][0]["id"], reason="恢复原值")
    assert refused.status_code == 409


async def test_retrying_a_submission_leaves_only_one_suggestion_to_review(iso_env):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    async with _team(session, "caliber_owner") as (reader, reviewer, _, _, _):
        ref = (await _catalog(reader, sid))["metric"]["ref"]
        target = {"datasource_ids": [sid], "ref": ref}
        draft = await _preview(reader, target, changes={"owner": "核账组"}, reason="核对人轮班")
        responses = await asyncio.gather(*(_request(reader, target, "submit", **draft) for _ in range(2)))
        assert all(r.status_code == 200 and r.json()["ref"] == ref for r in responses)
        state = await _ok(reviewer, target)
        assert len(state["pending"]) == 1 and len(state["history"]) == 1
        assert state["pending"][0]["id"] == state["history"][0]["id"]
        assert state["current"]["owner"] == ""


async def test_undo_preserves_earlier_explanations_and_rejects_an_outdated_undo(iso_env):
    _, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    ref = (await _catalog(client, sid))["published"]["ref"]
    target = {"datasource_ids": [sid], "ref": ref}
    basis = {"definition": "服务周会核对工单处理量", "owner": "服务组"}
    preview = await _ok(client, target, "preview", changes=basis, reason="周会核对")
    assert preview["impact"]["scope"] == "workflow" and preview["impact"]["apps"] == 1
    saved = await _ok(client, target, "publish", changes=basis, reason="周会核对", receipt=preview["receipt"])
    target["ref"] = saved["ref"]
    earlier = await _ok(client, target)
    update = await _preview(client, target, changes={"owner": "工单组", "example": "月末结单"}, reason="交接")
    target["ref"] = (await _ok(client, target, "publish", **update))["ref"]
    later = await _ok(client, target)
    assert later["current"]["definition"] == basis["definition"]
    assert later["current"]["owner"] == "工单组" and later["current"]["example"] == "月末结单"
    assert [event["can_restore"] for event in later["history"]] == [True, False]
    outdated = await _request(client, target, "preview", restore_id=earlier["restore_id"], reason="撤销周会核对")
    assert outdated.status_code == 409
    restore = await _preview(client, target, restore_id=later["restore_id"], reason="交接推迟")
    target["ref"] = (await _ok(client, target, "publish", **restore))["ref"]
    restored = await _ok(client, target)
    assert restored["current"] == {**earlier["current"], "ref": target["ref"], "revision_number": 3}
    assert [event["number"] for event in restored["history"]] == [3, 2, 1]


async def test_undoing_one_owner_change_leaves_a_later_example_intact(iso_env):
    _, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[2])
    ref = (await _catalog(client, sid))["metric"]["ref"]
    target = {"datasource_ids": [sid], "ref": ref}
    owner = await _preview(client, target, changes={"owner": "续费组"}, reason="确认日常答疑人")
    target["ref"] = (await _ok(client, target, "publish", **owner))["ref"]
    owner_id = (await _ok(client, target))["history"][0]["id"]
    example = "会员续费后仍在有效期内"
    note = await _preview(client, target, changes={"example": example}, reason="培训新同事")
    target["ref"] = (await _ok(client, target, "publish", **note))["ref"]
    undo = {"restore_id": owner_id, "reason": "答疑分工尚未确认"}
    preview = await _ok(client, target, "preview", **undo)
    assert preview["delta"] == {"owner": {"before": "续费组", "after": ""}}
    response = await _ok(client, target, "publish", receipt=preview["receipt"], **undo)
    target["ref"] = response["ref"]
    state = await _ok(client, target)
    assert state["current"]["owner"] == "" and state["current"]["example"] == example
    assert state["history"][0]["restore_id"] == owner_id
    assert state["history"][0]["delta"] == preview["delta"]
    assert [event["can_restore"] for event in state["history"]] == [True, True, False]
    update = await _preview(client, target, changes={"owner": "会员组"}, reason="确认新分工")
    target["ref"] = (await _ok(client, target, "publish", **update))["ref"]
    assert (await _request(client, target, "preview", **undo)).status_code == 409
    current = (await _ok(client, target))["current"]
    assert current["owner"] == "会员组" and current["example"] == example


async def test_two_confirmations_from_the_same_revision_cannot_overwrite_each_other(iso_env):
    _, client, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[0])
    ref = (await _catalog(client, sid))["metric"]["ref"]
    target = {"datasource_ids": [sid], "ref": ref}
    proposals = [await _preview(client, target, changes={"owner": group}, reason="调整核对分工")
                 for group in ("门店核对组", "结算核对组")]
    results = await asyncio.gather(*(_request(client, target, "publish", **data) for data in proposals))
    assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
    winner, response = next((p, r) for p, r in zip(proposals, results) if r.status_code == 200)
    target["ref"] = response.json()["ref"]
    state = await _ok(client, target)
    event, = state["history"]
    assert event["action"] == "publish" and state["current"]["owner"] == winner["changes"]["owner"]
