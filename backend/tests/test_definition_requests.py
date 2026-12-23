"""Review and execution of business requests must be independent, authorized decisions."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, select

from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from tests.test_definition_guide import CASES, ENDPOINT, prepare_guide
from tests.test_definition_maintenance import _catalog, _team
from tests.test_ledger_nlchange import _no_internals
from tests.test_metric_directory import _assign
from tests.test_modeling_onboarding import iso_env  # noqa: F401

URL = ENDPOINT + "/requests"


async def _post(client, action, *, code=200, **fields):
    result = await client.post(URL, json=dict(action=action, **fields))
    assert result.status_code == code, result.text
    return result.json()


async def _commit(client, action, **fields):
    preview = await _post(client, action, **fields)
    assert preview["receipt"]
    return (await _post(client, action, **fields, receipt=preview["receipt"]))["id"]


async def _start(reader, sid, operation="disable", kind="metric"):
    ref = (await _catalog(reader, sid))[kind]["ref"]
    return await _commit(reader, "submit", ref=ref, operation=operation, reason="月度核对改用新规则")


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_disabled_metric_stays_out_of_chat_but_can_be_restored_from_its_original_request(iso_env, scene):
    session, _, _ = iso_env
    sid, asset = await prepare_guide(iso_env, scene)
    async with _team(session, "domain_owner") as (reader, reviewer, builder, admin, members):
        key = await _start(reader, sid)
        assert await _start(reader, sid) == key
        assert "metric" in await _catalog(reader, sid)
        await _post(reader, "approve", request_id=key, code=403)
        await _post(reader, "execute", request_id=key, code=403)
        await _post(builder, "execute", request_id=key, code=409)
        review = await _post(reviewer, "approve", request_id=key)
        assert review["impact"] == {"scope": "restricted"}
        assert (await admin.put(members, json={"members": []})).status_code == 200
        assert (await _post(reviewer, "list"))["items"] == []
        await _post(reviewer, "approve", request_id=key, receipt=review["receipt"], code=403)
        assert (await admin.put(members, json={"members": ["reviewer"]})).status_code == 200
        await _commit(reviewer, "approve", request_id=key)
        await _post(reviewer, "execute", request_id=key, code=403)
        assert "metric" in await _catalog(reader, sid)
        receipt = (await _post(builder, "execute", request_id=key))["receipt"]
        assert "metric" in await _catalog(reader, sid)
        await _post(builder, "execute", request_id=key, receipt=receipt)
        assert "metric" not in await _catalog(reader, sid)
        await _post(builder, "execute", request_id=key, receipt=receipt, code=409)
        state = await _post(reader, "state", request_id=key)
        _no_internals([state], workflow_id=asset["workflow_id"])
        assert state["can_restore"] and not state["ref"] and not state["allowed"]
        assert [item["actor"] for item in state["history"]] == ["reader", "reviewer", "builder"]
        restore = await _commit(reader, "submit", operation="restore", restore_of=key, reason="新规则暂缓启用")
        assert restore != key and "metric" not in await _catalog(reader, sid)
        await _commit(reviewer, "approve", request_id=restore)
        await _commit(builder, "execute", request_id=restore)
        assert (await _catalog(reader, sid))["metric"]["edition"] == "3"
        assert not (await _post(reader, "state", request_id=key))["can_restore"]
        await _post(reader, "submit", operation="restore", restore_of=key, reason="重复申请", code=409)


async def test_changed_impact_blocks_deletion_and_source_revocation_hides_decided_requests(iso_env):
    session, _, _ = iso_env
    sid, asset = await prepare_guide(iso_env, CASES[0])
    async with _team(session, "caliber_owner") as (reader, reviewer, builder, *_):
        key = await _start(reader, sid, "delete")
        await _commit(reviewer, "approve", request_id=key)
        confirm = await _post(builder, "execute", request_id=key)
        watch = MetricWatch(name="月报预警", metric_key="eligible_total")
        session.add(watch)
        await session.commit()
        await _post(builder, "execute", request_id=key, receipt=confirm["receipt"], code=409)
        state = await _post(builder, "state", request_id=key)
        assert state["impact"]["watches"] == 1 and "execute" not in state["allowed"] and state["changed"]
        await _commit(reviewer, "approve", request_id=key)
        await _post(builder, "execute", request_id=key, code=409)
        watch.state = "archived"
        await session.commit()
        await _post(builder, "execute", request_id=key, code=409)
        await _commit(reviewer, "approve", request_id=key)
        await _commit(builder, "execute", request_id=key)
        assert not await session.scalar(select(SemanticMetric.id).filter_by(key="eligible_total"))
        result = await _post(reader, "state", request_id=key)
        _no_internals([result], workflow_id=asset["workflow_id"])
        assert not result["can_restore"] and result["history"][-1]["result"] == "deleted"
        await _post(reader, "submit", operation="restore", restore_of=key, reason="尝试恢复", code=409)
        await session.execute(delete(AppGrant).filter_by(principal="reader"))
        await session.commit()
        assert not (await _post(reader, "list"))["items"]
        await _post(reader, "state", request_id=key, code=404)


async def test_chat_disabled_reviewer_rechecks_live_grants_and_cannot_repurpose_a_receipt(iso_env):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    async with _team(session, "domain_owner") as (reader, reviewer, builder, admin, members):
        ref = (await _catalog(reader, sid))["metric"]["ref"]
        draft = dict(ref=ref, reason="业务暂停")
        receipt = (await _post(reader, "submit", operation="disable", **draft))["receipt"]
        await _post(reader, "submit", operation="delete", receipt=receipt, code=409, **draft)
        await _post(reader, "submit", operation="restore", receipt=receipt, code=422, **draft)
        await _post(reader, "submit", operation="disable", reason="SELECT amount FROM facts", ref=ref, code=422)
        key = (await _post(reader, "submit", operation="disable", receipt=receipt, **draft))["id"]
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": False})).is_success
        await _post(reader, "list", code=403)
        preview = await _post(reviewer, "approve", request_id=key)
        await _post(builder, "approve", request_id=key, receipt=preview["receipt"], code=409)
        await session.execute(delete(AppGrant).filter_by(principal="reviewer"))
        await session.commit()
        await _post(reviewer, "approve", request_id=key, receipt=preview["receipt"], code=404)
        assert not (await _post(reviewer, "list"))["items"]
        assert (await admin.put(members, json={"members": []})).is_success
        await _post(reviewer, "state", request_id=key, code=403)
        assert (await _post(builder, "state", request_id=key))["status"] == "submit"


@pytest.mark.parametrize("kind", ["metric", "published"])
async def test_linked_assets_keep_their_own_governance_and_decisions_are_terminal(iso_env, kind):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[1])
    await _assign(session, sid, legacy=True)
    async with _team(session, "domain_owner") as (reader, reviewer, builder, *_):
        key = await _start(reader, sid, "delete", kind)
        await _commit(reviewer, "approve", request_id=key)
        state = await _post(builder, "state", request_id=key)
        assert state["blocked"] and state["ref"] and "execute" not in state["allowed"]
        await _post(builder, "execute", request_id=key, code=409)
        await _post(reviewer, "withdraw", request_id=key, code=409)
        await _commit(reviewer, "reject", request_id=key, reason="请先核对原发布记录")
        assert (await _post(reader, "state", request_id=key))["history"][-1]["reason"] == "请先核对原发布记录"
        await _post(reviewer, "approve", request_id=key, code=409)
        again = await _start(reader, sid, "disable", kind)
        await _commit(reader, "withdraw", request_id=again)
        await _post(reviewer, "approve", request_id=again, code=409)
        assert len(await _catalog(reader, sid)) == 2


async def test_withdraw_and_approval_cannot_both_consume_same_decision_or_overwrite_new_version(iso_env):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, CASES[2])
    async with _team(session, "domain_owner") as (reader, reviewer, builder, *_):
        key = await _start(reader, sid)
        calls = []
        for client, action in ((reader, "withdraw"), (reviewer, "approve")):
            receipt = (await _post(client, action, request_id=key))["receipt"]
            calls.append(client.post(URL, json={"action": action, "request_id": key, "receipt": receipt}))
        assert sorted(r.status_code for r in await asyncio.gather(*calls)) == [200, 409]
        key = await _start(reader, sid, "delete")
        await _commit(reviewer, "approve", request_id=key)
        receipt = (await _post(builder, "execute", request_id=key))["receipt"]
        row = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
        row.version += 1
        await session.commit()
        await _post(builder, "execute", request_id=key, receipt=receipt, code=409)
        state = await _post(reader, "state", request_id=key)
        assert state["stale"] and "execute" not in state["allowed"]
