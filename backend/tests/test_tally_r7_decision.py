"""Replay observations and supplements against sealed, unsigned events."""
from copy import deepcopy

import pytest

from app.tally.contracts import Refusal
from app.tally.host import active_learning, agent, learn_coverage, learn_inventory, learn_signing, learning
from tests.m6_interviews import interview, single, wire  # noqa: F401
from tests.test_tally_r6_decision import first_proposal, proposal, ratio_from_start, unresolved
from tests.test_tally_r7_decision_lifecycle import read_only, temperature


async def damaged(flow, current, mutate):
    async with flow.sessions() as session:
        row = await learning.study(session, flow.actor, current.view["id"], current.view["revision"])
        session.expunge(row)
    mutate(row.state)
    with pytest.raises(Refusal) as error:
        learn_signing.projection(row)
    assert error.value.code == "invalid_history"
    await read_only(flow, current)


@pytest.mark.parametrize("index", [0, 1])
async def test_read_current_vote_from_events_not_last_draft_or_cached_rows(interview, index):
    initial = await temperature(interview)
    saved = await proposal(interview, initial, initial, ("采用第一项", "温度 > 6")[index], index)
    def replace_cached(state):
        state["proposal"]["variants"] = [initial.state["proposal"]["variants"][1-index]]
        state["answers"].clear()
        state["inquiry"]["decisions"].clear()
    await damaged(interview, saved, replace_cached)
    changed = await proposal(interview, initial, saved, ("改选第二项", "改选第一项")[index], 1-index, kind="correction")
    await damaged(interview, changed, lambda state: state.update(proposal=saved.state["proposal"]))
    await damaged(interview, changed, lambda state: state.pop("proposal"))
    assert changed.events[:-1] == saved.events
    assert changed.state["answers"][-1]["prior_head"] == saved.event["head"]


async def test_current_label_and_answer_location_must_agree_with_execution(interview):
    before, prior = await first_proposal(interview)
    # Rewording a proposed label cannot change the rule or its source location.
    for label in ("冷藏箱统计", "温度 > 6", "温度 >= 6"):
        candidate = deepcopy(single(interview.plan, 0))
        candidate["variants"][0]["meaning"] = label
        parsed = active_learning.candidate(prior.state, candidate)
        assert parsed["proposal"]["variants"][0]["left"] == before.options[0]["execution"]["left"]
        assert parsed["locations"] == prior.state["locations"]
    await damaged(interview, prior, lambda state: state["proposal"]["variants"][0].update(meaning="温度 > 6"))
    await damaged(interview, prior, lambda state: state["answers"][0].update(response="选择第二项"))


async def ratio_reply(flow, partial):
    before, plan = await ratio_from_start(flow)
    left, right = "分子温度 >= 6", "分母暂缓" if partial else "分母重量 > 3"
    claims = [dict(kind="condition", slot="left.温度", quote=plan["issues"][0]["quote"], op="ge", values=[6])]
    if not partial:
        claims.append(dict(kind="condition", slot="right.重量", quote=plan["issues"][1]["quote"], op="gt", values=[3]))
    proposed = dict(single(plan, 0), issues=plan["issues"][1:] if partial else [],
                    grounding=dict(version=1, claims=claims))
    current = await flow.answer(before, left+"，"+right, plan=proposed)
    current.offered_only(before, 0)
    assert [n["slot"] for n in current.state["notices"]] == (["right.重量"] if partial else [])
    return current, proposed, left, right


@pytest.mark.parametrize("partial", [False, True])
async def test_ratio_only_the_effective_answer_part_has_authority(interview, partial):
    current, plan, _, _ = await ratio_reply(interview, partial)
    wrong = deepcopy(plan)
    wrong["variants"][0]["right"].pop("where")
    if partial:
        checked = active_learning.candidate(current.state, wrong)
        assert checked["notices"] == current.state["notices"]
    else:
        with pytest.raises(agent.Repair, match="引文声明"):
            active_learning.candidate(current.state, wrong)
    left_removed = deepcopy(plan)
    left_removed["variants"][0]["left"].pop("where")
    left_removed.pop("grounding")
    held = await interview.answer(current, "撤回之前的决定", scope="left", kind="correction", plan=left_removed)
    assert held.results[0]["inputs"]["left"]["support"] == 4
    assert held.results[0]["inputs"]["right"] == current.results[0]["inputs"]["right"]
    assert held.state["notices"] == current.state["notices"]
    assert held.events[:-1] == current.events
    await read_only(interview, held)


@pytest.mark.parametrize("partial", [False, True])
async def test_invalid_answer_spans_use_one_filter_on_save_and_replay(interview, partial):
    current, plan, left, right = await ratio_reply(interview, partial)
    later = await interview.answer(current, "撤回原决定", kind="correction", plan=plan)
    for saved in (current, later):
        snapshot = deepcopy(saved.state)
        inputs = learn_inventory._inputs(saved.view["id"], saved.state)
        source = "answer-"+current.event["action_id"]
        unit, = [u for u in learn_coverage.inventory(**inputs)["units"] if u["source_id"] == source]
        refs = [dict(item_id=role, unit_id=unit["id"], source_id=source, version=unit["version"],
                     position=dict(start=start, end=start+len(text)), value=text)
                for role, start, text in (("left", 0, left), ("right", len(left)+1, right))]
        report = learn_coverage.check(**inputs, citations=refs)
        assert [r["item_id"] for r in report["partial"]] == ["left", "right"]
        for i in (0, 1):
            bad = deepcopy(refs)
            bad[i]["position"] = bad[1-i]["position"]
            result = learn_coverage.check(**inputs, citations=bad)
            assert result["partial"] == [report["partial"][1-i]]
            assert [r["index"] for r in result["rejected"]] == [i]
        assert saved.state == snapshot
    assert (await interview.reload(later.view)).events[:-1] == current.events


async def test_challenge_is_pending_not_a_second_decision_gap(interview):
    initial, first = await first_proposal(interview)
    after = await unresolved(interview, initial, first, "我反对第一项", "unspecified")
    assert len(after.decisions) == 1 and after.decisions[0]["id"] == initial.decisions[0]["id"]
    assert [g["position"] for g in after.state["inquiry"]["gaps"]] == ["registration"]
    await read_only(interview, after)
