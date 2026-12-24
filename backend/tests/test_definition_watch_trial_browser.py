"""Follow the same reminder from the metric directory without modifying it."""
import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.auth import remember_settings
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _catalog
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.test_watch_version_binding import _save


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_business_owner_compares_trigger_dates_before_changing_rules(iso_env, scene, monkeypatch):
    _, _, tmp = iso_env
    sid, _ = await prepare_guide(iso_env, scene)
    industry, name, *_ = scene
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "effects" / industry
    out.mkdir(parents=True, exist_ok=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        ref = (await _catalog(admin, sid))["metric"]["ref"]
        path = await _save(admin, ref)
        before = (await admin.get(path)).json()
        monkeypatch.setenv("AGENTLAB_DIRECTORY_LOGIN", password)
        await _run_browser(out, industry, name, script="check-definition-watch-trial.mjs")
        assert (await admin.get(path)).json() == before
        assert (await _catalog(admin, sid))["metric"]["ref"] == ref
    finally:
        await admin.aclose()
        remember_settings({})
