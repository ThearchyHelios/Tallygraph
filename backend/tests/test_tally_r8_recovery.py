"""An unresolved action blocks a local trial. No acknowledgement is issued."""
import asyncio

import pytest

from app.db.base import new_id
from app.tally.contracts import Refusal
from app.tally.host import learning, learning_turn, trials
from tests.m6_interviews import interview, predicate, wire  # noqa: F401


@pytest.fixture(params=[("滤片", "shade", "backing"), ("排期", "stage", "room")], ids=["optics", "theatre"])
async def example(request, interview, monkeypatch):
    from tests.m6_metering import watch

    physical = watch(monkeypatch)
    title, x, y = request.param
    quote = f"第一输入按记录计数，第一输入只计 {x}=AA。"
    text = (f"计算{title}记录数。T1 为实际记录，T2 是独立应报清单。"
            "业务日 stamp。唯一键 serial。两表按业务日和完整标识逐项对应。" + quote)
    link = dict(day="stamp", keys=["serial"])
    plan = dict(name=title+"记录数", unit="", axes={}, fact=dict(table="T1", **link), roster=dict(table="T2", **link),
                variants=[dict(quote=quote, meaning="符合条件的记录数",
                               left=dict(op="count", field=None, where=predicate(x, "eq", "AA")))])
    first = await interview.begin(text, plan, {x: ["AA", "BB"], y: ["XX", "AA"]},
                                  day="stamp", key="serial", tables=("details", "schedule"))
    return interview, first, physical


async def test_confirm_the_current_action_before_a_new_local_trial(example):
    from tests.m6_metering import peer, reopen

    flow, first, physical = example
    other_actor = await peer(flow)
    await reopen(flow, first.view, physical, reads=1, hits=0, queries=2, rows=4)
    assert "trial_after" not in first.view["progress"]["verification"]
    # Use an independent, unblocked study as the positive control for a fresh
    # and idempotent manual trial. It must not clear the disputed operation.
    async with flow.sessions() as session:
        flow.script(flow.plan)
        control = await learning.begin(session, flow.actor, flow.body.model_copy(update={"request_id": new_id()}))
    normal = await flow.reload(control)
    assert control["id"] != first.view["id"] and normal.state["materials"] == first.state["materials"]
    await reopen(flow, control, physical, reads=1, hits=0, queries=2, rows=4)
    before = len(flow.transport.requests)
    async with flow.sessions() as session:
        body = trials.Trial(revision=1, request_id="local-control")
        measured = await trials.trial(session, flow.actor, control["id"], body)
        assert not measured["progress"]["can_submit"] and measured["revision"] == 2
        assert measured["trial"]["feedback"]["results"] == first.results
        assert measured["trial"]["feedback"]["results"][0]["value"] == "1"
        assert {r["execution_id"] for r in measured["trial"]["receipts"]} == {measured["resources"]["action"]}
        assert await trials.trial(session, flow.actor, control["id"], body) == measured
    assert len(flow.transport.requests) == before

    normal = await reopen(flow, measured, physical, reads=2, hits=0, queries=4, rows=8)
    assert len(physical) == 6
    uid = first.view["id"]
    started = asyncio.Event()

    async def disconnect(_):
        started.set()
        await asyncio.Future()

    flow.transport.responses.append(disconnect)
    answer = learning.Continue(consent=flow.consent, revision=1, response="补充说明", request_id="lost")
    async with flow.sessions() as session:
        sending = asyncio.create_task(learning.respond(session, flow.actor, uid, answer))
        try:
            await asyncio.wait_for(started.wait(), 5)
            async with flow.sessions() as other:
                active = next(a for a in await learning_turn.actions(other, flow.actor) if a["study"] == uid)
                assert active["status"] == "active"
                assert active["revision"] == 2 and active["usage"]["attempt"] == 1
                assert not active["usage"]["reads"] and not active["usage"].get("acknowledged")
                assert len(physical) == 6 and len(flow.transport.requests) == before + 1
                with pytest.raises(Refusal) as repeated:
                    await learning.respond(other, flow.actor, uid, answer)
                assert repeated.value.code == "already_dispatched" and repeated.value.details["state"] == "active"
                assert repeated.value.details["action"] == active["action"]
                with pytest.raises(Refusal) as denied:
                    await learning.study(other, other_actor, uid)
                assert denied.value.code == "study_missing" and not await learning_turn.actions(other, other_actor)
                busy = learning.view(await learning.study(other, flow.actor, uid))["progress"]
                assert not busy["can_submit"] and not busy["verification"]["trial_basis"]
                with pytest.raises(Refusal) as error:
                    await trials.trial(other, flow.actor, uid, trials.Trial(revision=1, request_id="too-early"))
                assert error.value.code == "busy_study" and error.value.details["action"] == active["action"]
                assert len(physical) == 6 and len(flow.transport.requests) == before + 1
        finally:
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
    calls = len(flow.transport.requests)
    async with flow.sessions() as session:
        last = next(a for a in await learning_turn.actions(session, flow.actor) if a["study"] == uid)
        assert last["status"] == "unknown" and last["action"] == active["action"]
        row = await learning.study(session, flow.actor, uid)
        blocked = learning.view(row)["progress"]
        check = blocked["verification"]
        assert not check["trial_basis"] and not check["submit"] and not blocked["can_submit"]
        assert check["trial_after"] == last["action"] and "progress" not in row.state
        with pytest.raises(Refusal) as failure:
            await trials.trial(session, flow.actor, uid, trials.Trial(revision=1, request_id="local"))
        assert failure.value.code == "outcome_unknown"
        assert failure.value.details["action"] == last["action"]
        assert row.state["learning_events"] == first.events
        history = [a for a in await learning_turn.actions(session, flow.actor) if a["study"] == uid]
        assert [a["status"] for a in history] == ["unknown", "saved"]
        assert history[0]["counts"]["model_unknown"] == 1
        assert len(flow.transport.requests) == calls
        assert history[0]["counts"]["model_dispatches"] == 1 and history[0]["counts"]["model_returns"] == 0
        assert history[0]["counts"]["reads"] == history[0]["counts"]["retries"] == 0
        assert history[0]["counts"]["output_unknown"] == 1
        assert not history[0]["usage"].get("acknowledged")
    # Both real IDs are outside the disputed operation's active revision.
    # A valid acknowledgement is intentionally never constructed or issued.
    for wrong in (first.event["action_id"], normal.event["action_id"]):
        assert wrong != last["action"]
        async with flow.sessions() as session:
            attempt = trials.Trial(revision=1, request_id=new_id(), acknowledge_action=wrong)
            with pytest.raises(Refusal) as stale:
                await trials.trial(session, flow.actor, uid, attempt)
            assert (stale.value.status, stale.value.code) == (409, "stale_confirmation")
            row = await learning.study(session, flow.actor, uid, revision=1)
            assert row.state["learning_events"] == first.events and not row.live_signature
            progress = learning.view(row)["progress"]
            assert not progress["can_submit"] and progress["verification"]["trial_after"] == last["action"]
            assert [a for a in await learning_turn.actions(session, flow.actor) if a["study"] == uid] == history
            assert not await learning_turn.actions(session, other_actor)
        assert len(physical) == 6 and len(flow.transport.requests) == calls == before + 1
    async with flow.sessions() as session:
        assert await trials.trial(session, flow.actor, control["id"], body) == measured
        assert [a for a in await learning_turn.actions(session, flow.actor) if a["study"] == uid] == history
    assert len(physical) == 6 and len(flow.transport.requests) == calls
