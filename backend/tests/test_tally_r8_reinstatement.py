"""Reiterated source literals remain distinct from later amendments."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.test_tally_r5_decision_study import study  # noqa: F401
from tests.test_tally_r8_choice_retraction import advance, begin, history
from tests.test_tally_r8_choice_source import DOMAINS, amendment, check_execution, original, original_claims


@pytest.mark.parametrize("study", DOMAINS, indirect=True, ids=["population", "conjunction"])
@pytest.mark.parametrize("mode", ["T", "E", "F", "X", "U", "G", "B"])
async def test_original_basis_and_revival(study, mode):
    flow, _ = study
    materials, plan, path, role, operand = original(study, revival=True)
    prior = await begin(study, materials, plan)
    check_execution(prior, path, "F")
    assert not prior.state.get("answers") and not prior.decisions
    pointer, = [c for c in prior.state["grounding"]["claims"] if c["slot"] == path]
    refreshed = f"重新确认{role} {operand}"
    assert pointer["quote"] == refreshed
    assert pointer["start"] == materials.index(refreshed)
    assert materials.index(f"{role}只计 {operand}") < materials.index(f"撤回{role} {operand}") < pointer["start"]
    for wrong in (f"{role}只计 {operand}", f"撤回{role} {operand}"):
        replaced = deepcopy(plan)
        target, = [c for c in replaced["grounding"]["claims"] if c["slot"] == path]
        target["start"] = materials.index(wrong)
        with pytest.raises(agent.Repair, match="原文"):
            active_learning.candidate(prior.state, replaced)
    literal = operand.split("=")[0]+"=other" if mode == "X" else operand
    notice = ("" if mode == "E" else "我") + f"撤回{role} {literal}。"
    plan_after = amendment(plan, mode, path)
    current, _ = await advance(flow, prior, notice, plan_after, scope=path, kind="correction", addressed=False)
    original_claims(prior, current, path, mode, plan_after)
    check_execution(current, path, mode)
    await history(flow, prior)
    assert current.state["answers"][0]["response"] == notice
    assert current.events[0]["payload"]["grounding"] == prior.state["grounding"]
    assert current.view["progress"]["effort"]["restored"] == current.view["progress"]["effort"]["withdrawn"] == 0
    if mode == "X":
        assert literal not in current.state["materials"]
    elif mode in ("T", "E"):
        retained, = current.state["grounding"]["claims"]
        assert retained["slot"] != path and retained in prior.state["grounding"]["claims"]
        assert current.results[0]["value"] == "2"
