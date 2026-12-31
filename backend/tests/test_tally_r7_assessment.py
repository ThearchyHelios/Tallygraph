"""Read-only assessments over real, unsigned trials and pinned synthetic profiles."""
from copy import deepcopy

import pytest

from app.tally.host import learn_eligibility as gate, learn_signing, learning, learning_turn, trials
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.m6_studies import example, manual, reload_study, supplement  # noqa: F401
from tests.test_tally_r5_flow import profile


async def mapped(example, request):
    _, x, y = request.node.callspec.params["example"]
    probe = profile("T1", x, y)
    before = await example([("AA", "XX"), ("BB", "AA")], mapping=True, tools=[probe])
    sample, = before.view["probes"]
    assert sample["summary"][x]["common"] == [["AA", 1], ["BB", 1]]
    assert sample["summary"][y]["common"] == [["XX", 1], ["AA", 1]]
    assert before.results[0]["value"] == "1" and before.results[0]["proof"]["complete"]
    return before, probe


async def test_projection_and_receipt_replay_are_read_only(example, request, interview):
    before, _ = await mapped(example, request)
    current = await manual(interview, before, request_id="first-measurement")
    uid = current.view["id"]
    calls = len(interview.transport.requests)
    async with interview.sessions() as session:
        row = await learning.study(session, interview.actor, uid)
        state = deepcopy(row.state)
        actions = await learning_turn.actions(session, interview.actor)
        for _ in range(2):
            report = learning.view(row)["progress"]["verification"]
            assert report == current.view["progress"]["verification"]
            assert report["trial_basis"] and report["period"] == state["trial"]["feedback"]["period"]
            assert not report["submit"] and report["gaps"] and gate.receipts_match(state["trial"])
            assert not gate.current(row) and row.state == state and "progress" not in state
        replay = await trials.trial(session, interview.actor, uid,
                                    trials.Trial(revision=before.view["revision"], request_id="first-measurement"))
        assert replay == current.view and row.state == state
        assert await learning_turn.actions(session, interview.actor) == actions
    assert len(interview.transport.requests) == calls
    await reload_study(interview, current.view, "trial")


@pytest.mark.parametrize("attribute", [
    "independence", "claim", "head", "lost_probe", "probe_change", "reference", "snapshot", "receipt",
    "log_actor", "version", "support", "other_study",
])
async def test_resealing_a_stale_claim_or_self_consistent_digest_is_insufficient(example, request, interview, attribute):
    before, _ = await mapped(example, request)
    current = await manual(interview, before)
    async with interview.sessions() as session:
        row = await learning.study(session, interview.actor, current.view["id"])
        assert row.learning_head == current.event["head"] and gate.receipts_match(row.state["trial"])
        # Keep the original anchor in the synthetic database. Mutate only a
        # detached read, never supply an authority or construct a new event.
        session.expunge(row)
        state = row.state
        trial = state["trial"]
        if attribute == "independence":
            state["grounding"]["claims"][1]["quote"] = state["grounding"]["claims"][-1]["quote"]
        elif attribute == "claim":
            state["grounding"]["claims"][4]["values"] = ["BB"]
        elif attribute == "head":
            state["review_basis"] = before.event["head"]
        elif attribute == "lost_probe":
            state["probes"].clear()
        elif attribute == "probe_change":
            state["probes"][0]["table"] = "T2"
        elif attribute == "reference":
            state["source_log"][0]["end"] -= 1
        elif attribute == "log_actor":
            state["source_log"][0]["actor"] = "another"
        elif attribute == "version":
            state["inventory"].pop("version")
        elif attribute == "support":
            trial["feedback"]["results"][0]["inputs"]["left"]["support"] += 1
        elif attribute == "snapshot":
            for record in trial["receipts"]:
                record["snapshot"] = "other"
            for source in trial["vector"].values():
                source["snapshot"] = "other"
            assert gate.receipts_match(trial)
        elif attribute == "receipt":
            trial["receipts"][0]["truncated"] = True
            assert not gate.receipts_match(trial)
        elif attribute == "other_study":
            row.id = "another"
        trial["binding"] = trials._binding(row, trial)
        await learn_signing.authenticate(session, row, interview.actor)
        if attribute in ("lost_probe", "probe_change"):
            # Raw probe traces are outside the signed projection. The measured
            # trial and the durable event are independent of this display cache.
            assert row.learning_head == current.event["head"]
            assert learn_signing.projection(row)["current"] == current.state
            assert state["probes"] != current.view["probes"]
        else:
            assert row.learning_head is None and row.learning_gap == "invalid_history"
        assert not gate.current(row) and not learning.view(row)["progress"]["verification"]["submit"]
    await reload_study(interview, current.view, "trial")


async def test_irrelevant_or_partial_profile_cannot_replace_present_observation(example, request, interview):
    before, probe = await mapped(example, request)
    original, = deepcopy(before.view["probes"])
    assert gate.receipts_match(original)
    for change in ("row", "missing", "snapshot", "permission", "subset"):
        stale = deepcopy(original)
        if change == "row":
            stale["receipts"][0]["row_count"] += 1
        elif change == "missing":
            stale["receipts"].clear()
        elif change == "snapshot":
            stale["receipts"][0]["snapshot"] = "outdated"
        elif change == "permission":
            stale["status"] = "permission"
        else:
            stale["args"]["where"] = {}
        if change in ("missing", "snapshot"):
            assert not gate.receipts_match(stale)
        for order in ([stale, original], [original, stale]):
            before.view["probes"] = order
            async with interview.sessions() as session:
                actual = await learning.study(session, interview.actor, before.view["id"])
                assert learning.view(actual)["probes"] == [original]
    next_view = await supplement(interview, before, "核对本批原列。", kind="fact",
                                 tools=[profile("T2", "serial"), probe])
    unrelated, reused = next_view.view["probes"]
    assert reused == original and unrelated["table"] == "T2" and "serial" in unrelated["summary"]
    assert next_view.view["resources"]["used"]["probes"] == 2
    assert next_view.view["resources"]["used"]["cache_hits"] >= 1
    assert next_view.results == before.results
