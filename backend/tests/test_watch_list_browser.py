"""Exercise the ordinary reader's list beyond one page and late detail responses."""
import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.auth import remember_settings
from app.db.base import utcnow
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_watch_list_in_browser(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    await prepare_guide(iso_env, scene)
    when = utcnow()
    for n in range(1, 55):
        session.add(MetricWatch(
            id=f"rule-{n:02}", owner="reader" if n < 54 else "editor", name=f"{scene[1]}提醒 {n:02}",
            created_at=when, metric_key="eligible_total", draft_config={
                "metric_key": "eligible_total", "explicit_all_scope": True,
                "baseline": {"kind": "previous_period"}, "rule": {"threshold_delta": n},
                "schedule": {"cron": "0 7 * * *"},
            },
        ))
    await session.commit()
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "watch-list" / scene[0]
    out.mkdir(exist_ok=True, parents=True)
    password = uuid4().hex
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        await auth_env.make_user("reader", "user", password=password)
        await auth_env.make_user("observer", "user", password=password)
        # Keep all watches in draft so the list and filter assertions still cover the same 53 rows.
        path = "/api/monitoring/watches/rule-50"
        revision = (await admin.get(path)).json()["revision"]
        version = await admin.post(path + "/versions", json={"expected_revision": revision})
        assert version.is_success and version.json()["version"] == 1, version.text
        monkeypatch.setenv("AGENTLAB_WATCH_LOGIN", password)
        await _run_browser(out, scene[0], scene[1], script="check-watch-list.mjs")
    finally:
        await admin.aclose()
        remember_settings({})
