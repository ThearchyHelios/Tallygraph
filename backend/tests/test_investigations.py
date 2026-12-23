from datetime import timedelta
import json
import os
from pathlib import Path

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


def receipt(name, data):
    """Optional non-production acceptance evidence from these fixtures only."""
    if folder := os.getenv("MONITORING_SYNTHETIC_INVESTIGATION_OUT"):
        output = Path(folder)
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (output / f"{name}.json").open("x", encoding="utf-8") as dest:
            json.dump(data, dest, ensure_ascii=False, indent=2)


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
async def test_manual_dispatch_receipt_claims_only_the_requested_step(watch_source, monkeypatch):
    from app.monitoring import investigations as service

    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    job = (await start(client, run)).json()
    worker = service.process
    callbacks = []

    async def delayed(jid, token):
        callbacks.append((jid, token))

    monkeypatch.setattr(service, "process", delayed)
    dispatched = (await action(client, job, "advance", "first")).json()
    assert dispatched["state"] == "running" and "advance" not in dispatched["allowed_actions"]
    assert (await action(client, job, "advance", "first")).json()["revision"] == dispatched["revision"]
    assert (await action(client, dispatched, "advance", "second")).status_code == 409
    paused = (await action(client, dispatched, "pause", "pause")).json()
    resumed = (await action(client, paused, "resume", "resume")).json()
    assert len(callbacks) == 1
    assert not await worker(*callbacks[0])
    snapshot = (await client.get(f"investigations/{job['id']}")).json()
    assert snapshot["state"] == "queued" and snapshot["revision"] == resumed["revision"]
    assert snapshot["usage"]["source_requests"] == 0 and not snapshot["steps"]
    monkeypatch.setattr(service, "process", worker)
    assert (await action(client, snapshot, "advance", "next")).status_code == 200
    after = (await client.get(f"investigations/{job['id']}")).json()
    assert after["state"] == "queued" and len(after["steps"]) == 1


@pytest.mark.asyncio
async def test_deadline_allows_new_revision_without_scheduler(watch_source):
    import asyncio

    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    first = (await start(client, run, budget={"max_seconds": 1})).json()
    paused = (await action(client, first, "pause", "p")).json()
    assert paused["state"] == "paused"
    assert (await start(client, run, "premature", previous_id=first["id"])).status_code == 409
    await asyncio.sleep(1.05)
    expired = (await client.get(f"checks/{run}/investigations")).json()["item"]
    assert expired["state"] == "limited" and expired["stop_reason"] == "budget_timeout"
    assert not expired["allowed_actions"]
    assert (await action(client, paused, "resume", "late")).status_code == 409
    next_job = await start(client, run, "renew", previous_id=first["id"])
    assert next_job.status_code == 202 and next_job.json()["previous_id"] == first["id"]
    assert (await start(client, run, "duplicate", previous_id=first["id"])).status_code == 409
    original = (await client.get(f"investigations/{first['id']}")).json()
    assert original["stop_reason"] == "budget_timeout" and not original["steps"]
    assert original["usage"]["source_requests"] == 0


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
    records = []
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
        assert result["usage"]["source_requests"] == sum(row["source_requests"] for row in result["attempts"])
        assert all(row["state"] == "sealed" for row in result["attempts"])
        initial.append(result["steps"][0]["output"]["checked_values"])
        records.append(result)
    values = [13000 / 180, 11200 / 180] if industry == "mfg" else [90, 80]
    assert list(map(float, initial[0])) == pytest.approx(values)
    assert initial[0] == initial[1] == initial[2]
    receipt(industry, {"synthetic": True, "model": "offline", "run": run, "expected": values,
                       "report_revision": check["report_revision"], "metric_version": check["metric_version"],
                       "scope": check["scope"], "definition_hash": check["definition_hash"], "jobs": records})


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
    assert report["steps"] == [] and report["usage"]["pending_source_requests"] == 0
    assert report["usage"]["source_requests"] == report["usage"]["late_results"] == 1
    assert report["state"] == "paused"
    await action(client, report, "resume", "r")
    await advance(jid)
    after = (await client.get(f"investigations/{jid}")).json()
    assert after["steps"] == [] and after["stop_reason"] == "uncertain_dispatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("events_first", [True, False])
async def test_controlled_planner_cannot_bypass_evidence(watch_source, monkeypatch, events_first):
    from types import SimpleNamespace
    from app.monitoring import ai_runtime

    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    calls = []

    choices = [{"category": "event", "tool": "inspect_events"},
               {"category": "structure", "tool": "verify_factors"}]
    if not events_first:
        choices.reverse()

    class Planner:
        async def ainvoke(self, args):
            calls.append(args)
            return SimpleNamespace(content=json.dumps([
                {"tool": "free_sql", "category": "data"}, choices[0], choices[0], choices[1],
            ]))

    async def resolve(*args, **kw):
        return Planner(), {}

    monkeypatch.setenv("AGENTLAB_INVESTIGATION_MODEL", "1")
    monkeypatch.setattr(ai_runtime, "resolve_monitoring_llm", resolve)
    job = (await start(client, run, manual=False, mode="autonomous", budget={"max_llm_calls":1})).json()
    result = (await client.get(f"investigations/{job['id']}")).json()
    assert len(calls) == result["usage"]["llm_calls"] == 1
    tools = [r["tool"] for r in result["steps"]]
    assert tools[:4] == ["verify_metric", "plan", *[r["tool"] for r in choices]]
    assert len(tools) == len(set(tools))
    assert "free_sql" not in str(result)
    assert "factory_code" not in str(calls)


@pytest.mark.asyncio
async def test_scheduler_skips_waiting_manual_backlog_and_preserves_sealed_stop(watch_source):
    from app.monitoring.investigations import recover

    db, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    queued = (await start(client, run)).json()
    assert not await claim(queued["id"], recovering=True)
    item = await db.get(Investigation, queued["id"])
    # Simulate a process interruption after a terminal step sealed but before the lease was released.
    item.state, item.token, item.expires = "running", "lost", base.utcnow() - timedelta(seconds=1)
    db.add(InvestigationStep(investigation_id=item.id, ordinal=1, tool="verify_metric",
                             reservation_id=base.new_id(), output={"stop": "input_changed"}))
    for i in range(34):
        db.add(Investigation(run_id=base.new_id(), actor_ref="local", context={"manual": True}, limits=item.limits,
                             digest=item.digest, request_key=base.new_id(), deadline=item.deadline,
                             created_at=item.created_at - timedelta(seconds=i+1)))
    await db.commit()
    assert await recover() == ["investigation:" + item.id]
    data = (await client.get(f"investigations/{item.id}")).json()
    assert data["stop_reason"] == "input_changed"
    assert len(data["steps"]) == 1 and data["usage"]["source_requests"] == 0
    assert data["status_url"] == f"/api/monitoring/investigations/{item.id}"


@pytest.mark.asyncio
async def test_owner_is_checked_again_after_role_change(watch_source, monkeypatch):
    from app.api import deps
    from app.db.models_identity import User

    db, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    owner = User(username="investigator", role="builder")
    other = User(username="other_builder", role="builder")
    db.add_all([owner, other])
    await db.commit()

    def identity(account):
        return deps.Principal(username=account.username, user_id=account.id, mode="local",
                              role="builder", verified=True)

    actor = identity(owner)
    monkeypatch.setattr(deps, "current_principal", lambda: actor)
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")
    reply = await start(client, run, question="仅供发起者查看")
    assert reply.status_code == 202, reply.text
    job = reply.json()
    actor = identity(other)
    for response in (await client.get(f"investigations/{job['id']}"), await action(client, job, "pause", "p")):
        assert response.status_code == 404 and "仅供发起者查看" not in response.text
    actor = identity(owner)
    owner.role = "user"
    await db.commit()
    assert (await client.get(f"investigations/{job['id']}")).status_code == 404
    assert await advance(job["id"])
    async with base.SessionLocal() as session:
        record = await session.get(Investigation, job["id"])
        assert (record.stop_reason, record.queries) == ("permission_changed", 0)


@pytest.mark.asyncio
async def test_bound_dimension_and_comparison_are_sealed_before_dispatch(watch_source):
    from app.api import deps
    from app.monitoring.projection import resolve_report

    db, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    _, bundle = await resolve_report(db, run_id=run, principal=deps.current_principal(), current=True)
    axis = next(row["object_path"]["axis"] for row in bundle["facts"].values() if row["kind"] == "slice")
    assert (await start(client, run, "bad", dimensions=[axis, "unbound_axis"])).status_code == 422
    reply = await start(client, run, "good", dimensions=[axis], manual=False)
    assert reply.status_code == 202, reply.text
    initial = reply.json()
    assert initial["comparison"]["anomaly_window"]["start"] < initial["comparison"]["anomaly_window"]["end"]
    assert initial["comparison"]["event_windows"] and not initial["steps"]
    latest = (await client.get(f"investigations/{initial['id']}")).json()
    assert latest["comparison"] == initial["comparison"]
    result = next(step["output"] for step in latest["steps"] if step["tool"] == "drill_dimension")
    assert {entry["axis"] for entry in result["components"]} == {axis}
    assert "NIGHT" in {entry["subject"] for entry in result["components"]}
    assert latest["usage"]["depth"] == 1


@pytest.mark.asyncio
async def test_late_worker_audits_dispatch_without_publishing_or_reissuing(watch_source, monkeypatch):
    import asyncio
    from app.monitoring import investigations as service
    from app.data.request_budget import reserve_source_request

    _, client, _, key = watch_source
    run = (await diagnosis(client, key))["diagnosis_run_id"]
    jid = (await start(client, run, budget={"max_queries": 1})).json()["id"]
    dispatched, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def delayed(*_, **kw):
        reserve_source_request()
        calls.append(1)
        dispatched.set()
        await release.wait()
        return {"support": ["late private payload"]}

    monkeypatch.setattr(service, "reread", delayed)
    task = asyncio.create_task(advance(jid))
    try:
        await asyncio.wait_for(dispatched.wait(), timeout=8)
        async with base.SessionLocal() as db:
            job = await db.get(Investigation, jid)
            job.expires = base.utcnow()-timedelta(seconds=1)
            await db.commit()
        assert await advance(jid)
        before = (await client.get(f"investigations/{jid}")).json()
    finally:
        release.set()
        await task
    after = (await client.get(f"investigations/{jid}")).json()
    assert before["stop_reason"] == after["stop_reason"] == "uncertain_dispatch"
    assert before["revision"] == after["revision"] and not after["steps"]
    assert before["usage"]["pending_source_requests"] == 1
    assert after["usage"]["pending_source_requests"] == 0
    assert after["usage"]["source_requests"] == after["usage"]["queries"] == len(calls) == 1
    assert after["usage"]["late_results"] == 1
    assert after["attempts"][0]["state"] == "late_ignored"
    assert "late private payload" not in str(after)
    receipt("lease", {"synthetic": True, "model": "offline", "dispatched": len(calls), "before": before, "after": after})
