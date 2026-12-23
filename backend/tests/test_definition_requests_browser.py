"""Exercise the production browser routes, real role grants and native metric state changes."""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_business_request_in_browser(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    await prepare_guide(iso_env, scene)
    industry, name, *_ = scene
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "requests" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
    try:
        for username, role in (("reader", "user"), ("reviewer", "user"), ("maintainer", "builder")):
            await auth_env.make_user(username, role, password=password)
        enabled = await admin.put("/api/auth/settings", json={"user_can_chat": True})
        assert enabled.status_code == 200 and enabled.json()["user_can_chat"]
        created = await admin.post("/api/groups", json={"name": "domain_owner"})
        assert created.status_code == 201
        members = f"/api/groups/{created.json()['id']}/members"
        assert (await admin.put(members, json={"members": ["reviewer"]})).status_code == 200
        aid = await session.scalar(select(AppGrant.app_id).filter_by(principal="reader"))
        session.add(AppGrant(app_id=aid, principal_kind="user", principal="reviewer", role="use"))
        await session.commit()
        monkeypatch.setenv("AGENTLAB_REQUEST_LOGIN", password)
        await _run_browser(out, industry, name, script="check-definition-requests.mjs")
        session.expire_all()
        metric = await session.scalar(select(SemanticMetric).filter_by(key="eligible_total"))
        if industry == "subscriptions":
            assert metric is None
        else:
            assert metric and metric.status == "enabled" and metric.version == 3
    finally:
        await admin.aclose()
        remember_settings({})
