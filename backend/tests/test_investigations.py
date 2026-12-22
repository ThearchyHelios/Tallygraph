from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db import base
from app.db.models_investigation import Investigation, InvestigationStep
from app.monitoring.investigations import claim, process, advance
from tests.test_watch_context import watch_source  # noqa: F401
from tests.test_monitoring_facts import diagnosis
from tests.test_investigation_hypotheses import delivery_report


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    monkeypatch.delenv("AGENTLAB_INVESTIGATION_MODEL", raising=False)


async def start(client, run, key="job", **extra):
    return await client.post(f"checks/{run}/investigations", headers={"Idempotency-Key": key},
        json={"expected_revision": 1, "manual": True, **extra})


async def action(client, job, name, key):
    return await client.post(f"investigations/{job['id']}/actions", headers={"Idempotency-Key": key},
                             json={"action": name, "expected_revision": job["revision"]})


@pytest.mark.asyncio
async def test_pause_resume_cancel_and_idempotency(watch_source):
    session, client, _, key = watch_source
    rid = (await diagnosis(client, key))["diagnosis_run_id"]
    response = await start(client, rid)
    assert response.status_code == 202, response.text
    job = response.json()
    assert (await start(client, rid)).json()["id"] == job["id"]
    assert (await start(client, rid, mode="ai_assisted")).status_code == 409
    assert (await start(client, rid, key="other")).status_code == 409
    trial = (await client.post(f"checks/{rid}/investigations", headers={"Idempotency-Key": "s"},
                               json={"expected_revision": 1, "scope": {"line_code": "other"}}))
    assert trial.status_code in (403, 422)
    assert await advance(job["id"])
    job = (await client.get(f"investigations/{job['id']}")).json()
    assert job["usage"]["source_requests"] == 1
    paused = (await action(client, job, "pause", "p")).json()
    assert paused["state"] == "paused"
    assert (await action(client, job, "pause", "p")).json()["revision"] == paused["revision"]
    assert not await advance(job["id"])
    resumed = (await action(client, paused, "resume", "r")).json()
    assert resumed["state"] == "queued"
    assert await advance(job["id"])
    fresh = (await client.get(f"investigations/{job['id']}")).json()
    assert len(fresh["steps"]) == 2 and fresh["usage"]["source_requests"] == 1
    assert (await action(client, paused, "cancel", "stale")).status_code == 409
    cancelled = (await action(client, fresh, "cancel", "c")).json()
    assert cancelled["state"] == "cancelled"
    assert not await advance(job["id"])


@pytest.mark.asyncio
async def test_reclaimed_lease_refuses_late_worker_and_edited_input(watch_source):
    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    jid = (await start(client, run)).json()["id"]
    first = await claim(jid)
    assert first and not await claim(jid)
    async with base.SessionLocal() as db:
        row = await db.get(Investigation, jid)
        row.expires = base.utcnow() - timedelta(seconds=1)
        await db.commit()
    second = await claim(jid)
    assert second and first != second
    assert not await process(jid, first)
    assert await process(jid, second)
    async with base.SessionLocal() as db:
        assert len(list(await db.scalars(select(InvestigationStep)))) == 1
        from app.data.semantic_metrics import get_metric
        metric = await get_metric(db, key)
        metric.version += 1
        await db.commit()
    await advance(jid)
    async with base.SessionLocal() as db:
        assert (await db.get(Investigation, jid)).stop_reason == "input_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("industry", ["mfg", "logistics"])
async def test_same_facts_and_caps_in_three_modes(watch_source, tmp_path, industry):
    db, client, _, key = watch_source
    check = await diagnosis(client, key) if industry == "mfg" else await delivery_report(db, client, tmp_path)
    run = check["diagnosis_run_id"]
    initial = []
    for mode in ("deterministic", "ai_assisted", "autonomous"):
        response = await start(client, run, mode, mode=mode, budget={"max_queries": 2, "max_llm_calls": 1})
        assert response.status_code == 202, response.text
        jid = response.json()["id"]
        for _ in range(10):
            if not await advance(jid):
                break
        result = (await client.get(f"investigations/{jid}")).json()
        assert result["state"] in ("completed", "limited"), result
        assert result["usage"]["source_requests"] == 2
        assert result["usage"]["llm_calls"] == 0
        assert result["hypotheses"] and all(not r["confirmed"] for r in result["hypotheses"])
        initial.append(result["steps"][0]["output"]["checked_values"])
    assert initial[0] == initial[1] == initial[2]


@pytest.mark.asyncio
async def test_auto_recovery_real_budget_ceiling_and_revocation(watch_source):
    from app.monitoring.investigations import recover
    from app.db.models import DataSource

    db, client, source, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    reply = await start(client, run, manual=False, budget={"max_queries": 1, "max_hops": 0, "max_depth": 0})
    assert reply.status_code == 202
    jid = reply.json()["id"]
    result = (await client.get(f"investigations/{jid}")).json()
    assert result["state"] == "limited" and result["usage"]["source_requests"] == 1
    assert result["usage"]["hops"] == result["usage"]["depth"] == 0
    next_job = (await start(client, run, key="new", previous_id=jid)).json()
    lease = await claim(next_job["id"])
    assert lease
    async with base.SessionLocal() as other:
        job = await other.get(Investigation, next_job["id"])
        job.expires = base.utcnow()-timedelta(seconds=1)
        await other.commit()
    assert "investigation:"+next_job["id"] in await recover()
    src = await db.get(DataSource, source)
    src.enabled = False
    await db.commit()
    for response in [await client.get(f"investigations/{jid}"), await start(client, run, manual=False),
                     await action(client, next_job, "resume", "r")]:
        assert response.status_code in (403,404) and "72.22" not in response.text
    await advance(next_job["id"])
    async with base.SessionLocal() as other:
        job = await other.get(Investigation, next_job["id"])
        assert job.stop_reason == "permission_changed" and job.queries == 1


@pytest.mark.asyncio
async def test_late_result_cannot_seal_after_pause(watch_source, monkeypatch):
    import asyncio
    from app.monitoring import investigations as service
    from app.data.request_budget import reserve_source_request

    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    jid = (await start(client, run)).json()["id"]
    wait, started = asyncio.Event(), asyncio.Event()

    async def delayed(*_, **kw):
        reserve_source_request()
        started.set()
        await wait.wait()
        return {"support": ["late"]}

    monkeypatch.setattr(service, "reread", delayed)
    task = asyncio.create_task(advance(jid))
    await asyncio.wait_for(started.wait(), timeout=8)
    active = (await client.get(f"investigations/{jid}")).json()
    paused = (await action(client, active, "pause", "p")).json()
    assert paused["state"] == "paused"
    wait.set()
    await task
    report = (await client.get(f"investigations/{jid}")).json()
    assert report["steps"] == [] and report["usage"]["pending_source_requests"] == 1
    assert report["state"] == "paused"
    await action(client, report, "resume", "r")
    await advance(jid)
    after = (await client.get(f"investigations/{jid}")).json()
    assert after["steps"] == [] and after["stop_reason"] == "uncertain_dispatch"


@pytest.mark.asyncio
async def test_controlled_planner_cannot_bypass_evidence(watch_source, monkeypatch):
    from types import SimpleNamespace
    from app.monitoring import ai_runtime

    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    calls = []

    class Planner:
        async def ainvoke(self, args):
            calls.append(args)
            return SimpleNamespace(content='[{"category":"event","tool":"inspect_events"},{"tool":"free_sql","category":"data"}]')

    async def resolve(*args, **kw):
        return Planner(), {}

    monkeypatch.setenv("AGENTLAB_INVESTIGATION_MODEL", "1")
    monkeypatch.setattr(ai_runtime, "resolve_monitoring_llm", resolve)
    job = (await start(client, run, manual=False, mode="autonomous", budget={"max_llm_calls":1})).json()
    result = (await client.get(f"investigations/{job['id']}")).json()
    assert len(calls) == result["usage"]["llm_calls"] == 1
    assert [r["tool"] for r in result["steps"]][:3] == ["verify_metric", "plan", "inspect_events"]
    assert "free_sql" not in str(result)
    assert "factory_code" not in str(calls)
