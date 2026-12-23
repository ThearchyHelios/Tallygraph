"""Reviewers can handle existing requests without obtaining access to Ask Data."""
import pytest
from sqlalchemy import delete

from app.db.models_apps import AppGrant
from tests.test_definition_guide import CASES, ENDPOINT, prepare_guide
from tests.test_definition_maintenance import _catalog, _ok, _request, _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
@pytest.mark.parametrize("group", ["caliber_owner", "domain_owner"])
async def test_review_existing_guidance_with_chat_disabled(iso_env, scene, group):
    session, _, _ = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    async with _team(session, group) as (reader, reviewer, _, admin, members):
        item = (await _catalog(reader, sid))["metric"]
        target = dict(ref=item["ref"], datasource_ids=[sid])
        edits = dict(changes={"owner": "业务核对组"}, reason="更新复核负责人")
        token = (await _ok(reader, target, "preview", **edits))["receipt"]
        await _ok(reader, target, "submit", **edits, receipt=token)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": False})).is_success
        assert (await reader.post(ENDPOINT, json={"datasource_ids": [sid]})).status_code == 403
        assert (await reviewer.get("/api/auth/me")).json()["can_review_definitions"]
        assert (await reviewer.get("/api/conversations")).status_code == 403
        assert (await _request(reviewer, target, "suggest", message="指定财务组负责")).status_code == 403
        assert (await _request(reviewer, target, "preview", changes={"population": "all"})).status_code == 403
        proposal, = (await _ok(reviewer, target))["pending"]
        args = dict(proposal_id=proposal["id"])
        confirm = (await _ok(reviewer, target, "preview", **args))["receipt"]
        target["ref"] = (await _ok(reviewer, target, "publish", **args, receipt=confirm))["ref"]
        assert (await _ok(reviewer, target))["current"]["owner"] == "业务核对组"
        await session.execute(delete(AppGrant).where(AppGrant.principal == "reviewer"))
        await session.commit()
        assert not await _catalog(reviewer, sid)
        assert (await _request(reviewer, target)).status_code == 409
        assert (await admin.put(members, json={"members": []})).is_success
        assert (await reviewer.post(ENDPOINT, json={"datasource_ids": [sid]})).status_code == 403
