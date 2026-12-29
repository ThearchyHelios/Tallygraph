"""An unresolved action blocks a local trial. No acknowledgement is issued."""
import asyncio

import pytest

from app.db.base import new_id
from app.tally.contracts import Refusal
from app.tally.host import learning, learning_turn, trials
from tests.m6_interviews import interview, predicate, wire  # noqa: F401


@pytest.fixture(params=[("滤片", "shade", "backing"), ("排期", "stage", "room")], ids=["optics", "theatre"])
async def example(request, interview):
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
    return interview, first


async def test_confirm_the_current_action_before_a_new_local_trial(example):
    flow, first = example
    assert "trial_after" not in first.view["progress"]["verification"]
    # Use an independent, unblocked study as the positive control for a fresh
    # and idempotent manual trial. It must not clear the disputed operation.
    async with flow.sessions() as session:
        flow.script(flow.plan)
        control = await learning.begin(session, flow.actor, flow.body.model_copy(update={"request_id": new_id()}))
    normal = await flow.reload(control)
    assert control["id"] != first.view["id"] and normal.state["materials"] == first.state["materials"]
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
                busy = learning.view(await learning.study(other, flow.actor, uid))["progress"]
                assert not busy["can_submit"] and not busy["verification"]["trial_basis"]
                with pytest.raises(Refusal) as error:
                    await trials.trial(other, flow.actor, uid, trials.Trial(revision=1, request_id="too-early"))
                assert error.value.code == "busy_study"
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
