"""An administrator reading a watch result still needs the watch's execution to remain authorized."""
from __future__ import annotations

import pytest

from app.db.base import SessionLocal
from app.db.models import DataSource, User
from app.db.models_investigation import Investigation
from app.monitoring.investigations import advance
from tests.test_monitoring_case_search import approve, draft_case  # noqa: F401
from tests.test_watch_context import watch_source  # noqa: F401
from tests.test_monitoring_cases import ROUTE, get_cases, reviewed_source, submit, watch_case  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disabled", "grant_lost", "row_policy"])
async def test_read_and_dispatch_recheck_original_watch_actor(draft_case, monkeypatch, change):
    case, admin, author, worker, draft = draft_case
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    monkeypatch.setenv("AGENTLAB_MONITORING_SCENARIOS", "1")
    await approve(admin, author, draft)
    run = draft["source"]["run_id"]
    route = f"/checks/{run}/investigations"
    payload = {"expected_revision": 1, "manual": True}
    response = await submit(admin, route, payload, "audit")
    assert response.status_code == 202, response.text
    jid = response.json()["id"]
    paths = [f"/checks/{run}", route, f"/investigations/{jid}", f"/checks/{run}/scenarios"]
    for path in paths:
        assert (await admin.get(ROUTE + path)).is_success
    async with SessionLocal() as db:
        user = await db.get(User, worker.id)
        if change == "disabled":
            user.disabled = True
        elif change == "grant_lost":
            user.role = "user"
        else:
            source = await db.get(DataSource, case.source)
            source.options = {"rls_policies": [{"column": "factory_code", "table": "mfg_shift_prod",
                                                "bypass_roles": ["admin"], "allow_values": ["F02"]}]}
        await db.commit()
    assert await advance(jid)
    async with SessionLocal() as db:
        job = await db.get(Investigation, jid)
        assert (job.queries, job.stop_reason) == (0, "permission_changed")
    for path in paths:
        denied = await admin.get(ROUTE + path)
        assert denied.status_code == 403 and "62.22" not in denied.text and "L01" not in denied.text
    assert (await submit(admin, route, payload, "audit")).status_code == 403
    assert not (await get_cases(admin))["items"]


@pytest.mark.asyncio
async def test_local_projection_distinguishes_revoked_missing_and_partial(watch_source, monkeypatch):
    from app.db.models import Artifact
    from tests.test_monitoring_facts import diagnosis

    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "off")
    db, client, sid, key = watch_source
    report = await diagnosis(client, key)
    run = report["diagnosis_run_id"]
    location = f"checks/{run}"
    source = await db.get(DataSource, sid)
    source.enabled = False
    await db.commit()
    denied = await client.get(location)
    assert denied.status_code == 403 and "62.22" not in denied.text
    source.enabled = True
    await db.delete(await db.get(Artifact, (report["fact_bundle"], run)))
    await db.commit()
    incomplete = await client.get(location)
    assert incomplete.status_code == 503 and "62.22" not in incomplete.text
    await db.delete(await db.get(Artifact, (report["report_artifact"], run)))
    await db.commit()
    absent = await client.get(location)
    assert absent.status_code == 404 and "62.22" not in absent.text
