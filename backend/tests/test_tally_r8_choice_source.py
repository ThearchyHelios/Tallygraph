"""Independent source restrictions and actual member changes in each proposed amendment."""
from copy import deepcopy

import pytest

from app.tally.host import active_learning, agent
from tests.m6_interviews import predicate, single, interview, wire  # noqa: F401
from tests.test_tally_r5_decision_study import study  # noqa: F401
from tests.test_tally_r8_choice_retraction import DOMAINS as CHOICES
from tests.test_tally_r8_choice_retraction import advance, base, begin, check_members, compare, history


DOMAINS = [("reach", "species", "west", "finch"), ("shape", "glaze", "bowl", "jade")]
HEADER = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
          "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。")
ALL = {"0", "1", "2", "3"}


def original(study, *, duplicate=False, revival=False):
    _, (x, y, a, b) = study
    first, second = predicate(x, "eq", a), predicate(y, "eq", b)
    rule = dict(quote="统计记录数。", meaning="记录数", left=dict(op="count"))
    if x == "reach":
        lines = ["总体只计 reach=west", "第一输入只计 species=finch"]
        rule["population"] = first
        rule["left"]["where"] = second
        slots = ["population.reach", "left.species"]
        path, role, operand = slots[0], "总体", f"{x}={a}"
    else:
        lines = ["第一输入只计 shape=bowl", "第一输入只计 glaze=jade"]
        rule["left"]["where"] = {"all": [first, second]}
        slots = ["left.shape", "left.glaze"]
        path, role, operand = slots[1], "第一输入", f"{y}={b}"
    text = HEADER + "。".join(lines) + "。"
    claims = [dict(kind="condition", slot=slot, quote=line, start=text.index(line), op="eq", values=[value])
              for slot, line, value in zip(slots, lines, (a, b), strict=True)]
    target, = [c for c in claims if c["slot"] == path]
    if duplicate:
        claims.append(dict(target, start=len(text)))
        text += target["quote"]+"。"
    if revival:
        text += f"撤回{role} {operand}。"
        target.update(quote=f"重新确认{role} {operand}", start=len(text))
        text += target["quote"]+"。"
    return text, dict(base(), variants=[rule], grounding=dict(version=1, claims=claims)), path, role, operand


def edit_plan(plan, mode):
    amended = deepcopy(plan)
    rule, = amended["variants"]
    if mode in ("U", "B"):
        if rule.get("population"):
            if mode == "B":
                rule["left"].pop("where")
            else:
                rule["population"]["op"] = "ne"
        elif mode == "B":
            rule["left"]["where"] = rule["left"]["where"]["all"][1]
        else:
            rule["left"]["where"]["all"][1]["op"] = "ne"
        return amended
    if not rule.pop("population", None):
        rule["left"]["where"] = rule["left"]["where"]["all"][0]
    if mode == "G":
        rule["left"].pop("where")
    return amended


def amendment(plan, mode, path):
    if mode == "F":
        return plan
    updated = edit_plan(plan, mode)
    # The diagnostic reads exercise the actual mutated rule. Submit no
    # borrowed claim about an occurrence that the mutation removed or changed.
    if mode in ("B", "G"):
        updated.pop("grounding")
    else:
        updated["grounding"]["claims"] = [c for c in updated["grounding"]["claims"] if c["slot"] != path]
    return updated


def check_execution(saved, path, mode):
    reach = path == "population.reach"
    default = {"0", "2"} if reach else {"0", "1"}
    members = {"F": {"0"}, "U": {"2"} if reach else {"1"}, "G": ALL,
               "B": {"0", "1"} if reach else {"0", "2"}}.get(mode, default)
    population = ({"F": {"0", "1"}, "B": {"0", "1"}, "U": {"2", "3"}}.get(mode, ALL)
                  if reach else ALL)
    rule, = saved.state["proposal"]["variants"]
    assert rule["left"]["op"] == "count" and not rule["right"]
    result, = saved.results
    check_members(result, members)
    assert result["proof"]["population"] == len(population)
    assert result["proof"]["in_scope"] == len(population)
    saved.charge(0)


def original_claims(prior, current, path, mode, amended):
    claims = prior.state["grounding"]["claims"]
    retained, = [c for c in claims if c["slot"] != path]
    if mode not in ("G", "B"):
        assert retained in current.state["grounding"]["claims"]
    if mode == "F":
        assert current.state["grounding"] == prior.state["grounding"]
        return
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(prior.state, dict(amended, grounding=prior.state["grounding"]))


@pytest.mark.parametrize("study", DOMAINS, indirect=True, ids=["population", "conjunction"])
@pytest.mark.parametrize("mode", ["T", "E", "D", "F", "G", "X", "N", "O", "R", "V", "Q", "U", "B", "A", "Y"])
async def test_retract_only_a_current_source_condition(study, mode):
    flow, _ = study
    materials, plan, path, role, operand = original(study, duplicate=mode == "A")
    other = "第一输入" if role == "总体" else "总体"
    address = other if mode == "N" else role
    literal = operand.split("=")[0] + "=other" if mode == "X" else operand
    text = {"O": "我撤回第一项。", "R": "我撤回原决定。"}.get(
        mode, ("" if mode == "E" else "我") + f"撤回{address} {literal}。")
    if mode == "Y":
        text = f"我撤回2034年{role} {operand}。"
    amended = amendment(plan, mode, path)
    if mode == "D":
        direct = await begin(study, materials + text, amended)
        check_execution(direct, path, mode)
        assert not direct.state.get("answers")
        assert [c["slot"] for c in direct.state["grounding"]["claims"]] == [
            c["slot"] for c in plan["grounding"]["claims"] if c["slot"] != path]
        return

    prior = await begin(study, materials, plan)
    check_execution(prior, path, "F")
    assert not prior.state.get("answers") and not prior.decisions
    claims = prior.state["grounding"]["claims"]
    assert len(claims) == (3 if mode == "A" else 2)
    assert len({c["start"] for c in claims}) == len(claims)
    assert len({c["slot"] for c in claims}) == 2 and any(c["slot"] == path for c in claims)
    current, _ = await advance(flow, prior, text, amended, scope=other if mode == "Q" else path,
                               kind="decision" if mode == "V" else "correction", addressed=False)
    check_execution(current, path, mode)
    original_claims(prior, current, path, mode, amended)
    assert current.view["progress"]["effort"]["withdrawn"] == 0
    await history(flow, prior)
    if mode in ("T", "E"):
        kept, = current.state["grounding"]["claims"]
        assert kept["slot"] != path and kept in claims
        assert materials.startswith(kept["quote"], kept["start"])
    else:
        assert current.events[0]["payload"]["grounding"]["claims"] == claims


@pytest.mark.parametrize("study", CHOICES, indirect=True, ids=["dispute", "alternative"])
async def test_retiring_a_vote_does_not_authorize_removing_the_source_condition(study):
    flow, _ = study
    initial, path, side, code = await compare(study)
    plan = flow.plan
    first, _ = await advance(flow, initial, "我选择第一项。", single(plan, 0), scope=path)
    first.offered_only(initial, 0)
    text = f"我撤回{side} {path.split('.')[1]}={code}。"
    unchecked = dict(plan, question="", variants=[dict(quote="统计记录数。", meaning="记录数", left=dict(op="count"))])
    claim = dict(kind="condition", slot=path, quote=plan["variants"][0]["quote"], op="eq", values=[code])
    with pytest.raises(agent.Repair, match="引文声明"):
        active_learning.candidate(first.state, dict(unchecked, grounding=dict(version=1, claims=[claim])))
    current, _ = await advance(flow, first, text, unchecked, scope=path, kind="correction", addressed=False)
    assert first.results[0]["value"] == "2"
    check_members(current.results[0], ALL)
    assert current.events[0]["payload"]["locations"] == initial.state["locations"]
    assert current.view["progress"]["effort"]["withdrawn"] == 0
    current.charge(1)
