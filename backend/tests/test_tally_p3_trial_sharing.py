"""Isolated transport tests for the distinction between cache reuse and model access."""
from copy import deepcopy
import json

import pytest

from app.db.base import new_id
from app.db.models import Provider
from app.db.models_tally import TallyLearningAction
from app.tally.host import agent, learning
from app.tally.host.active_learning import without_hints
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.m6_studies import conflict, reload_study


async def again(flow, before, *, expected):
    request = flow.request(before, "核对同一批次。").model_copy(update=dict(
        share_trial=True, share_values=True, request_id=new_id()))
    start = len(flow.transport.requests)
    flow.script(flow.plan)
    async with flow.sessions() as s:
        with without_hints():
            view = await learning.respond(s, flow.actor, before.view["id"], request)
    after = await reload_study(flow, view)
    messages = [json.loads(r.content)["messages"] for r in flow.transport.requests[start:]]
    assert len(messages) == 2
    assert ("原候选试算差异" in str(messages[0])) is expected
    assert ("population_changed" in str(messages[0])) is expected
    assert "原候选试算差异" not in str(messages[1])
    assert after.state["trial"]["receipts"] == before.state["trial"]["receipts"]
    assert after.view["resources"]["used"]["cache_hits"] > before.view["resources"]["used"]["cache_hits"]
    return after


@pytest.mark.parametrize("change", ["none", "origin_denied", "destination", "intermediate_denied",
                                   "action_destination", "action_output"])
async def test_summary_stays_with_original_read_and_effective_destination(interview, change):
    first = await conflict(interview, "stage", "slot", "A", "B", share_trial=change != "origin_denied")
    if change == "destination":
        async with interview.sessions() as s:
            provider = Provider(name=new_id(), kind="openai_compatible",
                                base_url="https://different.invalid", default_model="unused")
            s.add(provider)
            await s.commit()
            await s.refresh(provider)
            interview.consent = agent.Consent(provider=provider.id, destination=agent.destination(provider),
                                               approved=True)
    after = await again(interview, first, expected=change not in ("destination", "origin_denied"))
    if change in ("action_destination", "action_output", "intermediate_denied"):
        target = after if change == "intermediate_denied" else first
        async with interview.sessions() as s:
            record = await s.get(TallyLearningAction, target.event["action_id"])
            usage = deepcopy(record.usage)
            if change == "action_output":
                usage["learning_output"]["target"] = "different-output"
            elif change == "action_destination":
                usage["destination"] = "different-destination"
            else:
                usage["share_trial"] = False
            record.usage = usage
            await s.commit()
    # Reusing a result in an intervening turn cannot launder authority at the original read.
    await again(interview, after, expected=change == "none")
