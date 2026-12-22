"""A connection edit cannot carry previously sealed access into a different database."""
from __future__ import annotations

import json
import sqlite3

import pytest

from app.core.artifact_store import load
from app.data.engine import engines
from app.db.base import SessionLocal
from app.db.models import DataSource
from app.db.models_investigation import Investigation
from app.monitoring.investigations import advance
from app.monitoring.source_identity import source_revision
from tests.test_investigations import start
from tests.test_monitoring_case_search import approve, draft_case, later_run, recall  # noqa: F401
from tests.test_monitoring_cases import reviewed_source, watch_case  # noqa: F401
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


async def rebind(session, sid, path):
    source = await session.get(DataSource, sid)
    with sqlite3.connect(source.database) as original, sqlite3.connect(str(path)) as replacement:
        original.backup(replacement)
    source.database = str(path)
    await session.commit()
    await engines.invalidate(sid, broadcast=False)


@pytest.mark.asyncio
async def test_connection_edit_prevents_dispatched_investigation_and_cached_reads(watch_source, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    db, client, sid, key = watch_source
    report = await diagnosis(client, key)
    run = report["diagnosis_run_id"]
    response = await start(client, run)
    assert response.status_code == 202
    jid = response.json()["id"]
    await rebind(db, sid, tmp_path / "same-values-different-binding.sqlite")
    assert await advance(jid)
    async with SessionLocal() as other:
        row = await other.get(Investigation, jid)
        assert (row.queries, row.stop_reason) == (0, "permission_changed")
    for reply in (await client.get(f"checks/{run}"), await client.get(f"investigations/{jid}"), await start(client, run)):
        assert reply.status_code == 403 and "62.22" not in reply.text
    source = await db.get(DataSource, sid)
    ctx = load(report["fact_bundle"])["context"]
    policy = ctx["source_policies"][sid]
    assert len(policy["connection_revision"]) == 64
    assert source_revision(source) != policy["connection_revision"]
    assert "sealed-source.db" not in json.dumps(ctx)


@pytest.mark.asyncio
async def test_identical_replacement_does_not_inherit_historical_methods(draft_case, tmp_path):
    case, admin, author, _, draft = draft_case
    await approve(admin, author, draft)
    first = await later_run(admin, draft["source"])
    assert (await recall(admin, first)).json()["items"]
    async with SessionLocal() as session:
        await rebind(session, case.source, tmp_path / "replacement.sqlite")
    current = await later_run(admin, draft["source"])
    assert not (await recall(admin, current)).json()["items"]


@pytest.mark.asyncio
async def test_fresh_snapshot_requires_new_check_before_continuation(watch_source, monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    db, client, sid, key = watch_source
    report = await diagnosis(client, key)
    run = report["diagnosis_run_id"]
    job = (await start(client, run)).json()
    source = await db.get(DataSource, sid)
    source.current_snapshot_id = "f" * 64
    await db.commit()
    historical = (await client.get(f"checks/{run}")).json()
    assert historical["supersession"] == {"current": False, "reason": "source_snapshot_changed"}
    assert (await start(client, run)).status_code == 409
    assert await advance(job["id"])
    receipt = (await client.get(f"investigations/{job['id']}")).json()
    assert not receipt["current"] and receipt["stop_reason"] == "input_changed"
    assert receipt["usage"]["source_requests"] == 0


@pytest.mark.asyncio
async def test_rebind_between_approval_and_materializing_source_dispatches_nothing(watch_source, tmp_path, monkeypatch):
    from app.monitoring import investigations as service

    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    _, client, sid, key = watch_source
    report = await diagnosis(client, key)
    job = (await start(client, report["diagnosis_run_id"])).json()
    reread = service.reread

    async def interleaved(*args, **kwargs):
        async with SessionLocal() as db:
            await rebind(db, sid, tmp_path / "late-replacement.sqlite")
        return await reread(*args, **kwargs)

    monkeypatch.setattr(service, "reread", interleaved)
    assert await advance(job["id"])
    async with SessionLocal() as db:
        item = await db.get(Investigation, job["id"])
        assert item.queries == 0 and item.state == "limited"
