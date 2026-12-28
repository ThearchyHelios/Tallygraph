"""Only the acknowledged unresolved operation can precede a new local trial."""
import asyncio

import pytest

from app.db.base import SessionLocal
from app.tally.contracts import Refusal
from app.tally.host import learning, learning_turn, trials
from tests.test_tally_r4_guard_models import wire  # noqa: F401
from tests.test_tally_r5_flow import example  # noqa: F401


async def test_confirm_the_current_action_before_a_new_local_trial(example):
    actor, first, transport, body, _ = await example([("AA", "XX"), ("BB", "AA")])
    uid = first["id"]
    assert first["progress"]["can_submit"]
    assert "trial_after" not in first["progress"]["verification"]
    started = asyncio.Event()

    async def disconnect(_):
        started.set()
        await asyncio.Future()

    transport.responses[:] = [disconnect]
    answer = learning.Continue(consent=body.consent, revision=1, response="补充说明", request_id="lost")
    async with SessionLocal() as s:
        sending = asyncio.create_task(learning.respond(s, actor, uid, answer))
        try:
            await asyncio.wait_for(started.wait(), 5)
            async with SessionLocal() as other:
                active = (await learning_turn.actions(other, actor))[0]
                assert active["status"] == "active"
                busy = learning.view(await learning.study(other, actor, uid))["progress"]
                assert not busy["can_submit"] and not busy["verification"]["trial_basis"]
                with pytest.raises(Refusal, match="正在处理"):
                    await trials.trial(other, actor, uid, trials.Trial(
                        revision=1, request_id="too-early", acknowledge_action=active["action"]))
        finally:
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending

    n = len(transport.requests)
    async with SessionLocal() as s:
        last = (await learning_turn.actions(s, actor))[0]
        assert last["status"] == "unknown" and last["action"] == active["action"]
        row = await learning.study(s, actor, uid)
        blocked = learning.view(row)["progress"]
        check = blocked["verification"]
        assert not check["trial_basis"] and not check["submit"] and not blocked["can_submit"]
        assert check.get("trial_after") == last["action"]
        assert "trial_after" not in row.state["progress"]
        for ack, code in [("", "outcome_unknown"), ("other", "stale_confirmation")]:
            with pytest.raises(Refusal) as err:
                await trials.trial(s, actor, uid, trials.Trial(
                    revision=1, request_id="local", acknowledge_action=ack))
            assert err.value.code == code
        manual = trials.Trial(revision=1, request_id="local", acknowledge_action=last["action"])
        new = await trials.trial(s, actor, uid, manual)
        assert new["revision"] == 2 and new["progress"]["can_submit"]
        assert "trial_after" not in new["progress"]["verification"]
        assert new["resources"]["used"]["model_unknown"] == 1
        assert new["materials"] == first["materials"]
        assert (await trials.trial(s, actor, uid, manual))["revision"] == 2
        history = [r for r in await learning_turn.actions(s, actor) if r["study"] == uid]
        assert [a["status"] for a in history] == ["saved", "abandoned", "saved"]
        assert history[0]["usage"]["acknowledged"] == last["action"]
        assert len(transport.requests) == n
