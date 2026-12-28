"""Observe the managed reader with synthetic SQLite sources under a real Turn."""
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import sqlite3

import pytest
from sqlalchemy import delete, update

from app.data import engine
from app.data.guard import SqlRejected
from app.db.base import new_id, utcnow
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import TallyEvent, TallyLearningAction as Action, TallyStudy
from app.tally.contracts import Refusal, digest
from app.tally.host import learn_signing, learning, learning_checks, learning_turn, trials
from app.tally.host.learn_guard_reads import current_read
from app.tally.host.trials import Trial
from tests.test_tally_learning_runtime import task, turn, unsigned_proposal
from tests.test_tally_trial_feedback import study


@pytest.fixture
async def sources(task, tmp_path):
    sid, snapshot = new_id(), new_id()
    other = DataSource(name=sid, id=sid, kind="sqlite", origin="upload",
                       schema_cache=task.src.schema_cache, current_snapshot_id=snapshot)
    second = SourceSnapshot(id=snapshot, source_id=sid, schema_cache=task.src.schema_cache)
    task.s.add_all([other, second])
    for snap, count in ((task.snap, 3), (second, 4)):
        path = tmp_path / (snap.id + ".sqlite")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE events (day DATE, seq INTEGER PRIMARY KEY)")
            db.executemany("INSERT INTO events(day) VALUES (?)", [(f"2030-03-0{i+1}",) for i in range(count)])
        db.close()
        snap.db_path, snap.db_sha256 = str(path), sha256(path.read_bytes()).hexdigest()
    await task.s.commit()
    chosen = [task.body.sources[0], learning.Source(source_id=sid, table="events")]
    # A changed source vector starts a distinct, unconfirmed study. Never edit a sealed revision.
    task.body = task.body.model_copy(update={"sources": chosen})
    initial = await unsigned_proposal(task.s, task.p, task.body)
    saved = await learning.save(task.s, task.p, None, initial)
    task.uid = saved["id"]
    task.row = await learning.study(task.s, task.p, task.uid)
    task.state = deepcopy(task.row.state)
    assert not saved["progress"]["can_submit"]
    task.links = {t: learning.projection(tab, ["day"]) for t, tab in task.state["tables"].items()}
    first = task.src.id
    yield task
    for source_id in (first, sid):
        await engine.engines.invalidate(source_id, broadcast=False)


def callback(t, *, modify=None):
    async def read():
        raw, receipts, vector = await learning_checks.read_projection(t.s, t.p, t.links)
        if modify:
            modify(receipts)
        return {"summary": {k: len(v) for k, v in raw.items()}, "receipts": receipts, "vector": vector}

    return read


async def stored(op, t):
    async with t.sessions() as s:
        action = await s.get(Action, op.action_id)
        receipt = next(r for r in await learning_turn.actions(s, t.p) if r["action"] == op.action_id)
        assert "2030-03-" not in json.dumps(receipt) and "SELECT " not in json.dumps(receipt)
        return action, receipt["counts"]


async def test_managed_probe_cites_the_physical_query_and_reuse(sources):
    t = sources
    op = turn(t, share_values=True)
    await op.reserve()
    profile = learning_checks.make_tools(t.s, t.p, op.state, op)[0]
    result = await profile.ainvoke(dict(table="T1", columns=["day"]))
    assert result == await profile.ainvoke(dict(table="T1", columns=["day"]))
    assert result["summary"]["day"]["distinct"] == 3
    action, counts = await stored(op, t)
    read, reused = action.usage["reads"]
    assert read["status"] == "received" and read["complete"] and read["adopted"]
    assert reused["status"] == "reused" and not reused["dispatched"] and reused["source"] == op.action_id
    query, = read["queries"]
    value = op.state["probes"][0]
    receipt, = value["receipts"]
    assert query["query_id"] == receipt["query_id"] and receipt["execution_id"] == op.action_id
    assert query["statement_hash"] == receipt["statement_hash"] and read["vector"] == digest(value["vector"])
    assert counts["adopted_rows"] == counts["rows"] == 3
    assert counts["cache_hits"] == counts["queries"] == counts["reads"] == 1
    assert not counts["read_unknown"] and not counts["query_unknown"] and not current_read.get()
    await op.abort(RuntimeError())


async def test_manual_trial_uses_same_reader_and_references_saved_original(study):
    s, p, state, _ = study
    uid = (await learning.save(s, p, None, state))["id"]
    try:
        first = await trials.trial(s, p, uid, Trial(revision=1))
        result, = first["trial"]["feedback"]["results"]
        assert result["value"] == "14" and result["proof"]["complete"]
        receipt, = first["trial"]["receipts"]
        assert receipt["row_count"] == 6 and receipt["execution_id"] == first["resources"]["action"]
        another = await trials.trial(s, p, uid, Trial(revision=2))
        assert another["trial"]["receipts"] == [receipt]
        counts = another["resources"]["used"]
        assert counts["cache_hits"] == counts["reads"] == counts["queries"] == counts["receipts"] == 1
        assert counts["rows"] == counts["adopted_rows"] == 6 and not counts["steps"]
    finally:
        await s.execute(delete(Action).where(Action.study_id == uid))
        await s.execute(delete(TallyEvent).where(TallyEvent.subject_id == uid))
        await s.execute(delete(TallyStudy).where(TallyStudy.id == uid))
        await s.commit()


async def test_no_read_without_probe_permission_and_no_cross_purpose_cache(sources):
    t = sources
    op = turn(t)
    await op.reserve()
    profile = learning_checks.make_tools(t.s, t.p, op.state, op)[0]
    value = await profile.ainvoke(dict(table="T1", columns=["day"]))
    assert value["status"] == "permission"
    assert op.resources["used"]["denied"] == 1 and not op.usage["reads"]
    await op.evidence("trial", {"key": 1}, callback(t))
    with pytest.raises(Refusal) as exc:
        await op.evidence("probe", {"key": 1}, callback(t))
    assert exc.value.status == 403
    assert op.resources["used"]["queries"] == 2 and op.resources["used"]["cache_hits"] == 0
    assert not op.usage["reads"][-1]["dispatched"]
    await op.abort(exc.value)


async def test_learning_projection_cannot_bypass_the_reservation(sources):
    from agentlab_harness.agent.structured import invocation_meter

    t = sources
    op = turn(t)
    await op.reserve()
    token = invocation_meter.set(op.invoke)
    try:
        with pytest.raises(Refusal) as exc:
            await callback(t)()
        assert exc.value.code == "trial_receipt" and not op.resources["used"]["queries"]
    finally:
        invocation_meter.reset(token)
    await op.abort(ValueError())


@pytest.mark.parametrize("invalid", ["column", "source", "snapshot", "table"])
async def test_projection_must_be_within_catalog_before_query(sources, invalid):
    t = sources
    op = turn(t, share_values=True)
    await op.reserve()
    edit = {"source": {"source_id": new_id()}, "column": {"date_column": "reserved"},
            "snapshot": {"snapshot_id": None}, "table": {"table": "absent"}}
    t.links["T2"] = t.links["T2"].model_copy(update=edit[invalid])
    with pytest.raises(Refusal) as exc:
        await op.evidence("trial", {}, callback(t))
    assert exc.value.status == 403 and not op.resources["used"]["queries"]
    assert not op.resources["used"]["read_unknown"]
    await op.abort(exc.value)


@pytest.mark.parametrize("second", ["truncated", "shape", "refused", "driver", "cancel", "timeout", "revoked"])
async def test_partial_reads_survive_refusal_abort_and_reopen(sources, second, monkeypatch):
    t = sources
    op = turn(t, request_id="original")
    await op.reserve()
    calls = []
    original = engine.run_query

    async def run(source, *args, **kwargs):
        calls.append(source.id)
        if len(calls) == 1:
            return await original(source, *args, **kwargs)
        # The previous query is durable while the next engine call is in progress.
        action, counts = await stored(op, t)
        assert counts["rows"] == 3 and counts["receipts"] == 1 and action.status == "active"
        if second == "refused":
            raise SqlRejected("forbidden SQL text")
        if second == "driver":
            raise OSError("private filesystem diagnostic")
        if second == "timeout":
            raise TimeoutError()
        if second == "cancel":
            raise asyncio.CancelledError()
        if second == "revoked":
            async with t.sessions() as other:
                await other.execute(update(DataSource).where(DataSource.id == source.id).values(enabled=False))
                await other.commit()
        result = await original(source, *args, **kwargs)
        if second == "shape":
            result.columns.pop()
        if second == "truncated":
            result.truncated = True
        return result

    monkeypatch.setattr(engine, "run_query", run)
    with pytest.raises(asyncio.CancelledError if second == "cancel" else Refusal) as exc:
        await op.evidence("trial", {"purpose": "compute"}, callback(t))
    assert not current_read.get()
    await op.abort(exc.value)
    action, counts = await stored(op, t)
    received = second in ("truncated", "shape", "revoked")
    uncertain = second in ("driver", "cancel", "timeout")
    assert action.status == ("unknown" if uncertain else "failed")
    assert counts["queries"] == len(calls) == 2
    assert counts["rows"] == (7 if received else 3) and not counts["adopted_rows"]
    assert counts["receipts"] == (2 if received else 1)
    assert counts["query_unknown"] == counts["read_unknown"] == int(uncertain)
    assert counts["truncated"] == int(second == "truncated")
    assert not action.evidence and not action.usage["reads"][0]["adopted"]
    assert "private" not in json.dumps(action.usage)
    if uncertain:
        await t.s.refresh(t.row)
        with pytest.raises(Refusal) as blocked:
            await turn(t, request_id="retry").reserve()
        assert blocked.value.code == "outcome_unknown"
        retry = turn(t, request_id="retry", acknowledge_action=op.action_id)
        await retry.reserve()
        assert retry.resources["used"]["rows"] == 3 and retry.resources["used"]["query_unknown"] == 1
        assert retry.usage["attempt"] == 2
        await retry.abort(RuntimeError())


@pytest.mark.parametrize("failure", ["summary", "forged"])
async def test_complete_read_is_not_necessarily_adopted(sources, failure):
    t = sources
    op = turn(t)
    await op.reserve()

    def edit(receipts):
        if failure == "summary":
            raise Refusal("summary", "unusable")
        receipts[0]["row_count"] += 1

    with pytest.raises(Refusal) as exc:
        await op.evidence("trial", {}, callback(t, modify=edit))
    await op.abort(exc.value)
    action, counts = await stored(op, t)
    assert action.status == "failed" and action.usage["reads"][0]["complete"]
    assert counts["read_refused"] == 1 and counts["rows"] == 7 and counts["adopted_rows"] == 0
    assert not action.evidence and not counts["read_unknown"]


async def test_pinned_reuse_must_match_original_action_and_digest(sources):
    t = sources
    saved = await trials.trial(t.s, t.p, t.uid, Trial(revision=1))
    assert not saved["progress"]["can_submit"]
    issue = saved["trial"]["feedback"]["results"][0]["issue"]
    assert issue["code"] == "population_gap" and issue["proof"]["observed"] == 3
    original = await learning.study(t.s, t.p, t.uid, revision=2)
    assert original.learning_head == learn_signing.projection(original)["head"]
    action = await t.s.get(Action, saved["resources"]["action"], populate_existing=True)
    data = deepcopy(action.evidence)
    entry, = data.values()
    assert entry["value"]["receipts"] == saved["trial"]["receipts"]
    # Corrupt the returned count and its local digest, leaving the dispatch receipt untouched.
    entry["value"]["feedback"]["results"][0]["issue"]["proof"]["observed"] = 99
    entry["digest"] = digest(entry["value"])
    action.evidence = data
    await t.s.commit()
    with pytest.raises(Refusal) as exc:
        await trials.trial(t.s, t.p, t.uid, Trial(revision=2))
    assert exc.value.code == "invalid_evidence"


async def test_old_window_cannot_borrow_the_current_windows_original(sources):
    t = sources
    early = {"start": "2030-03-01", "end": "2030-03-03"}
    late = {"start": "2030-03-02", "end": "2030-03-04"}
    first = await trials.trial(t.s, t.p, t.uid, Trial(revision=1, period=early))
    assert not first["progress"]["can_submit"]
    second = await trials.trial(t.s, t.p, t.uid, Trial(revision=2, period=late))
    assert not second["progress"]["can_submit"]
    for saved, period in ((first, early), (second, late)):
        feedback = saved["trial"]["feedback"]
        assert feedback["period"] == period and feedback["results"][0]["value"] == "2"
        assert {r["execution_id"] for r in saved["trial"]["receipts"]} == {saved["resources"]["action"]}
    assert second["resources"]["used"]["reads"] == 2 and not second["resources"]["used"]["cache_hits"]
    # Lose only the earlier original. Both dispatch receipts and the later original still exist.
    action = await t.s.get(Action, first["resources"]["action"], populate_existing=True)
    assert action.evidence
    action.evidence = {}
    await t.s.commit()
    async with t.sessions() as session:
        current = await learning.study(session, t.p, t.uid, revision=3)
        assert current.learning_head == learn_signing.projection(current)["head"]
        assert current.state["trial"] == second["trial"] and not learning.view(current)["progress"]["can_submit"]
        with pytest.raises(Refusal) as exc:
            await trials.trial(session, t.p, t.uid, Trial(revision=3, period=early))
        assert exc.value.code == "invalid_evidence"
        failed = await session.get(Action, exc.value.details["action"], populate_existing=True)
        assert failed.status == "failed" and not failed.usage["reads"]
        reopened = await learning.study(session, t.p, t.uid, revision=3)
        assert reopened.state["trial"] == second["trial"] and not learning.view(reopened)["progress"]["can_submit"]


async def test_one_turn_rejects_overlapping_read_and_late_lease(sources):
    t = sources
    op = turn(t)
    await op.reserve()
    gate = asyncio.Event()
    resumed = asyncio.Event()

    async def paused():
        gate.set()
        await resumed.wait()
        return await callback(t)()

    running = asyncio.create_task(op.evidence("trial", {}, paused))
    await asyncio.wait_for(gate.wait(), 3)
    with pytest.raises(Refusal) as parallel:
        await op.evidence("trial", {}, callback(t))
    assert parallel.value.code == "busy_study"
    async with t.sessions() as s:
        await s.execute(update(Action).where(Action.id == op.action_id).values(expires_at=utcnow()))
        await s.commit()
    retry = turn(t, request_id="new", acknowledge_action=op.action_id)
    await retry.reserve()
    resumed.set()
    with pytest.raises(Refusal) as late:
        await running
    assert late.value.code == "expired_turn"
    prior, counts = await stored(op, t)
    assert prior.status == "abandoned" and not counts["queries"]
    assert retry.resources["used"]["reads"] == 1 and retry.resources["used"]["read_unknown"] == 1
    await retry.abort(RuntimeError())


async def test_probe_cache_is_not_permission_for_a_later_turn(sources):
    t = sources
    first = turn(t, share_values=True, request_id="first")
    await first.reserve()
    await first.evidence("probe", {"projection": "events"}, callback(t))
    state = await first.finish({**first.state, "progress": {"status": "review"}})
    await learning.save(t.s, t.p, t.row, state, turn=first)
    later = turn(t, share_values=False, request_id="next")
    await later.reserve()
    with pytest.raises(Refusal) as exc:
        await later.evidence("probe", {"projection": "events"}, callback(t))
    assert exc.value.status == 403 and not later.resources["used"]["cache_hits"]
    await later.abort(exc.value)


async def test_revocation_during_checkpoint_is_a_known_non_dispatch(sources, monkeypatch):
    t = sources
    op = turn(t)
    await op.reserve()
    persist = op.persist

    async def revoke(*args, **kwargs):
        await persist(*args, **kwargs)
        if any(q["status"] == "reserved" for q in op.usage["reads"][0].get("queries", ())):
            async with t.sessions() as s:
                await s.execute(update(DataSource).where(DataSource.id == t.src.id).values(enabled=False))
                await s.commit()

    monkeypatch.setattr(op, "persist", revoke)
    with pytest.raises(Refusal) as exc:
        await op.evidence("trial", {}, callback(t))
    assert exc.value.code == "scope_changed"
    await op.abort(exc.value)
    action, counts = await stored(op, t)
    assert action.status == "failed" and not counts["queries"]
    assert counts["rows"] == counts["query_unknown"] == counts["read_unknown"] == 0


async def test_released_concurrent_slot_cannot_hide_a_completed_charge(task, monkeypatch):
    paused, resume = asyncio.Event(), asyncio.Event()
    contender = turn(task, request_id="late")
    check = contender.check

    async def race():
        paused.set()
        await resume.wait()
        return await check()

    monkeypatch.setattr(contender, "check", race)
    pending = asyncio.create_task(contender.reserve())
    await asyncio.wait_for(paused.wait(), 3)
    async with task.sessions() as s:
        first = learning_turn.Turn(s, task.p, task.state, task.row, turn(task, request_id="early").body, "answer")
        await first.reserve()

        async def read():
            return {"receipts": [{"rows": 5}]}

        await first.evidence("trial", {}, read)
        await first.abort(RuntimeError())
    resume.set()
    with pytest.raises(Refusal) as conflict:
        await pending
    assert conflict.value.code == "busy_study"
    await task.s.refresh(task.row)
    retry = turn(task, request_id="late")
    await retry.reserve()
    assert retry.resources["used"]["rows"] == 5 and retry.usage["attempt"] == 2
    await retry.abort(RuntimeError())
