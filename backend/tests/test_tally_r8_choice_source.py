"""An amendment to a directly evidenced condition is distinct from a vote."""
from copy import deepcopy

import pytest

from app.db.base import SessionLocal
from app.tally.host import learning
from app.tally.host.learn_sources import Sources
from tests.test_tally_r5_logic_trial import study, wire  # noqa: F401
from tests.test_tally_r8_choice_retraction import DOMAINS as CHOICES
from tests.test_tally_r8_choice_retraction import advance, compare, preview, selected


DOMAINS = [("reach", "species", "west", "finch"), ("shape", "glaze", "bowl", "jade")]
HEADER = ("统计记录数。records 为实际明细表。register 是独立应报清单。"
          "业务日 stamp。唯一键 serial。两表按相同业务日和完整标识逐项对应。")


def original(t):
    first, second = (dict(field=field, op="eq", values=[value]) for field, value in zip(t.names, t.rows[0][2:]))
    rule = dict(quote="统计记录数。", meaning="记录数", left=dict(op="count"))
    if t.names[0] == "reach":
        text = "总体只计 reach=west。第一输入只计 species=finch。"
        rule["population"] = first
        rule["left"]["where"] = second
        path, role, operand, members = "population.reach", "总体", t.operands[0], {"0", "2"}
    else:
        text = "第一输入只计 shape=bowl。第一输入只计 glaze=jade。"
        rule["left"]["where"] = {"all": [first, second]}
        path, role, operand, members = "left.glaze", "第一输入", t.operands[1], {"0", "1"}
    return t.body.model_copy(update={"materials": HEADER + text}), dict(t.plan, variants=[rule]), (
        path, role, operand, members)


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


def check_execution(t, state, members, population):
    rule, = state["proposal"]["variants"]
    assert rule["left"]["op"] == "count" and not rule["right"]

    def included(row, expr):
        if not expr:
            return True
        branch, = expr
        assert all(a["op"] == "eq" and a["field"] in t.names for a in branch)
        return all(a["values"] == [row[t.names.index(a["field"]) + 2]] for a in branch)

    actual = [r for r in t.rows if included(r, rule["population"])]
    assert {r[1] for r in actual} == population
    assert {r[1] for r in actual if included(r, rule["left"]["where"])} == members
    result, = state["trial"]["feedback"]["results"]
    assert result["proof"]["complete"] and result["proof"]["expected"] == result["proof"]["observed"] == 4
    assert result["value"] == str(len(members))


@pytest.mark.parametrize("study", DOMAINS, indirect=True, ids=["population", "conjunction"])
@pytest.mark.parametrize("mode", ["T", "E", "D", "F", "G", "X", "N", "O", "R", "V", "Q", "U", "B", "A", "Y"])
async def test_retract_only_a_current_source_condition(study, mode):
    t = study
    body, plan, (path, role, operand, members) = original(t)
    all_keys = {"0", "1", "2", "3"}
    other = "第一输入" if role == "总体" else "总体"
    address = other if mode == "N" else role
    literal = operand.split("=")[0] + "=other" if mode == "X" else operand
    text = {"O": "我撤回第一项。", "R": "我撤回原决定。"}.get(
        mode, ("" if mode == "E" else "我") + f"撤回{address} {literal}。")
    if mode == "A":
        body = body.model_copy(update={"materials": body.materials + f"{role}只计 {operand}。"})
    if mode == "Y":
        text = f"我撤回2034年{role} {operand}。"
    amended = plan if mode == "F" else edit_plan(plan, mode)
    if mode == "D":
        direct, _ = await advance(t, None, body.model_copy(update={"materials": body.materials + text}), amended)
        assert direct["progress"]["can_submit"], (direct["progress"], direct["knowledge"]["gaps"])
        check_execution(t, direct, members, all_keys)
        await preview(t, direct, True)
        return

    prior, receipt = await advance(t, None, body, plan)
    assert prior["progress"]["can_submit"], (prior["progress"], prior["knowledge"]["gaps"])
    assert not prior["knowledge"]["answers"] and not prior["knowledge"]["issues"]
    check_execution(t, prior, {"0"}, {"0", "1"} if role == "总体" else all_keys)
    await preview(t, prior, True)
    tests = [b for b in prior["knowledge"]["bindings"].values() if b["kind"] == "test"]
    assert len(tests) == (3 if mode == "A" else 2)
    bindings = {b["slot"]: b["ref"] for b in tests}
    assert len(bindings) == 2 and path in bindings
    keep, = bindings.keys() - {path}
    assert Sources(prior).disposition(*bindings[path][:2])["active"]
    request = learning.Continue(revision=1, consent=body.consent, response=text, scope=other if mode == "Q" else path,
                                answer_kind="decision" if mode == "V" else "correction")
    current, _ = await advance(t, prior["id"], request, amended)
    ledger = current["knowledge"]
    answer, = ledger["answers"]
    book = Sources(current)
    status = book.disposition(*bindings[path][:2])
    assert book.disposition(*bindings[keep][:2])["active"]
    assert not ledger["excluded"] and "choice" not in answer and "withdraws" not in answer
    assert not current["resources"]["used"]["interviews"]
    assert await preview(t, prior, False) == "stale_study"
    async with SessionLocal() as s:
        historical = await learning.begin(s, t.p, receipt)
        assert historical["historical"] and not historical["progress"]["can_submit"]
        assert historical["knowledge"] == prior["knowledge"]
    allowed = mode in ("T", "E")
    await preview(t, current, allowed)
    assert current["progress"]["can_submit"] is allowed
    if mode in ("T", "E", "F", "G", "U", "B"):
        assert not status["active"] and status["currency"] == "retired"
        notice, = status["opposition"]
        assert text.rstrip("。") in book.read(notice)
        assert answer["change"] == "changed" and answer["applies"] == [path] and not answer["issue_id"], answer
    else:
        assert not answer["applies"] and not answer.get("edit")
    if allowed:
        check_execution(t, current, members, all_keys)
        assert not ledger["issues"]
        retained, = [b for b in ledger["bindings"].values() if b["kind"] == "test"]
        assert retained["slot"] == keep and retained["ref"] == bindings[keep]


@pytest.mark.parametrize("study", CHOICES, indirect=True, ids=["dispute", "alternative"])
async def test_retiring_a_vote_does_not_authorize_removing_the_source_condition(study):
    t = study
    body, plan, path, side, code, _ = compare(t)
    initial, _ = await advance(t, None, body, plan)
    vote = learning.Continue(revision=1, consent=body.consent, response="我选择第一项。", scope=path,
                             issue_id=initial["progress"]["issue_id"], answer_kind="decision")
    first, _ = await advance(t, initial["id"], vote, selected(plan, 0))
    await preview(t, first, True)
    text = f"我撤回{side} {path.split('.')[1]}={code}。"
    change = learning.Continue(revision=2, consent=body.consent, response=text, scope=path, answer_kind="correction")
    unchecked = dict(plan, question="", variants=[dict(quote="统计记录数。", meaning="记录数", left=dict(op="count"))])
    current, _ = await advance(t, initial["id"], change, unchecked)
    old, last = current["knowledge"]["answers"]
    assert old["state"] == "withdrawn" and last["withdraws"] == 2 and not last.get("edit")
    assert not current["progress"]["can_submit"] and current["progress"]["open"]
    await preview(t, current, False)
