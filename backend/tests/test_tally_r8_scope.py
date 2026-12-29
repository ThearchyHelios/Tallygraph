"""Compare independently supplied scope with actual membership on disposable uploads.

The reference is a second proposed interpretation. Neither the prose nor agreement
between both interpretations grants a signature or advances the study to review.
"""
import pytest

from app.db.base import SessionLocal, new_id
from app.tally.contracts import Refusal, digest
from app.tally.host import learn_eligibility, learn_reextract, learn_signing, learning, trials
from tests.test_tally_r5_logic_trial import scripted, study, wire  # noqa: F401


def scenario(t, version, plan):
    x, y = t.names
    p, q = t.rows[0][2:]
    ratio = x == "plot"
    role = "分母" if ratio else "总体"
    quote = "分子计数。分母计数。" if ratio else "第一输入计数。"
    text = ("records 为实际明细表。register 是独立应报清单。业务日 stamp。唯一键 serial。"
            "两表按相同业务日和完整标识逐项对应。" + quote + f"分子只计 {y}={q}。")
    atom = f"{role} {x}={p}"
    old = f"{role}只计 {x}={p}"
    restore, again = "重新确认" + atom, "再次确认" + atom
    actions = dict(P=old, W="撤回" + atom, S=restore, X="撤销" + atom, R=again,
                   U=f"撤销分子 {x}={p}", H="旧版撤销" + atom)
    text += "。".join([f"旧版{role}只计 {x}=other", *(actions[k] for k in version)]) + "。"
    body = t.body.model_copy(update=dict(materials=text, request_id=new_id()))
    left = dict(field=y, op="eq", values=[q])
    test = dict(field=x, op="ne" if plan == "inverse" else "eq", values=[p])
    rule = dict(quote=quote, meaning="符合条件的记录比率" if ratio else "符合条件的记录数",
                left=dict(op="count", where=left))
    if ratio:
        rule["right"] = dict(op="count")
    if plan == "shift":
        rule["left"]["where"] = {"all": [left, test]}
    elif plan != "omit":
        if ratio:
            rule["right"]["where"] = test
        else:
            rule["population"] = test
    proposal = dict(t.plan, name="记录比率" if ratio else "记录数", variants=[rule])
    return body, proposal, actions, ratio


def check_members(result, ratio, plan):
    # Independently enumerate the four day/serial keys, including rows outside scope.
    all_rows = {0, 1, 2, 3}
    scope = {"keep": {0, 1}, "inverse": {2, 3}, "omit": all_rows, "shift": all_rows}[plan]
    population = all_rows if ratio else scope
    sides = {"left": ({0} if plan == "shift" else {0, 2}) & population}
    if ratio:
        sides["right"] = scope
    members = []
    for i in sorted(all_rows):
        state = dict(population=i in population, scope=i in population)
        if i in population:
            state.update(values={side: "1" for side, keys in sides.items() if i in keys},
                         **{side: i in keys for side, keys in sides.items()})
        members.append((("2033-07-09", str(i)), state))
    proof = result["proof"]
    assert proof["expected"] == proof["observed"] == 4 and proof["complete"]
    assert proof["membership"] == digest(members)
    assert proof["qualified"] == {side: len(keys) for side, keys in sides.items()}
    if ratio:
        assert result["value"] == {"keep": "1", "inverse": "1", "omit": "1/2", "shift": "1/4"}[plan]
    else:
        assert result["value"] == str(len(sides["left"]))


def second_reading(t, *, scoped, citation=None):
    # Construct the independent proposal from the scenario annotation, not
    # by inverting, copying or parsing the first proposed expression.
    ratio = t.names[0] == "plot"
    x, y = t.names
    p, q = t.rows[0][2:]
    condition = dict(field=x, op="eq", values=[p])
    quote = "分子计数。分母计数。" if ratio else "第一输入计数。"
    rule = dict(quote=citation or quote, meaning="符合条件的记录比率" if ratio else "符合条件的记录数",
                left=dict(op="count", where=dict(field=y, op="eq", values=[q])))
    if ratio:
        rule["right"] = dict(op="count", where=condition if scoped else None)
    elif scoped:
        rule["population"] = condition
    link = dict(day="stamp", keys=["serial"])
    return dict(name="记录比率" if ratio else "记录数", unit="", axes={}, variants=[rule],
                fact=dict(table="T1", **link), roster=dict(table="T2", **link))


async def examine(t, body, proposal, plan, *, scoped, citation=None, unresolved=None):
    second = second_reading(t, scoped=scoped, citation=citation)
    if unresolved:
        second["unresolved"] = [unresolved]
    scripted(t, proposal, second)
    item = await learning.begin(t.s, t.p, body)
    assert not item["progress"]["can_submit"]
    calls = len(t.wire.requests)
    async with SessionLocal() as session:
        same = await learning.begin(session, t.p, body)
        row = await learning.study(session, t.p, item["id"], item["revision"])
        assert same == learning.view(row) == item
        assert not learn_eligibility.current(row) and not row.live_signature
        state = learn_signing.projection(row)["current"]
        await learn_signing._independent_receipt(session, row, state)
        review = learn_reextract.review(state)
        assert review["status"] == "compared"
        paths = {d["path"] for d in review["pending"]}
        expected = {"grounding.claims"}
        ratio = t.names[0] == "plot"
        if (plan == "keep") != scoped or plan == "inverse":
            expected.add("variants[0].right" if ratio else "variants[0].population")
        if plan == "shift":
            expected.add("variants[0].left")
        if citation:
            first = proposal["variants"][0]["quote"]
            assert item["locations"] == [[body.materials.index(first), body.materials.index(first) + len(first)]]
            start = body.materials.index(citation)
            assert state["independent_extraction"]["positions"] == [[start, start + len(citation)]]
            if first != citation:
                expected.add("variants[0].position")
        if unresolved:
            expected.add("unresolved")
        assert paths == expected
        assert not item["progress"]["verification"]["submit"]
        decision = trials.Decision(revision=item["revision"], index=0, independent=False, basis="未登记的范围")
        with pytest.raises(Refusal) as refused:
            await trials.decide(session, t.p, row.id, decision, preview=True)
        assert refused.value.code == "pending_knowledge"
    assert len(t.wire.requests) == calls == item["resources"]["used"]["model_dispatches"] == 2
    assert not t.wire.responses
    check_members(item["trial"]["feedback"]["results"][0], ratio, plan)
    return item


@pytest.mark.parametrize("version,active,plan", [
    ("PWSX", "", "keep"), ("PWSX", "", "omit"),
    ("PW", "", "omit"), ("PW", "", "keep"),
    ("PWS", "S", "keep"), ("PWS", "S", "omit"),
    ("PWSXR", "R", "keep"), ("PWSXR", "R", "omit"),
    ("PWSW", "", "keep"), ("PWSW", "", "omit"),
    ("PWSU", "S", "keep"), ("PWSH", "S", "keep"),
    ("PWS", "S", "inverse"), ("PWS", "S", "shift"),
])
async def test_retraction_and_fresh_authority(study, version, active, plan):
    t = study
    body, proposal, actions, ratio = scenario(t, version, plan)
    item = await examine(t, body, proposal, plan, scoped=bool(active))
    assert all(actions[token] in item["materials"] for token in version)
    trial = item["trial"]
    if version == "PWSX":
        update = trials.Trial(revision=item["revision"], request_id=new_id())
        latest = await trials.trial(t.s, t.p, item["id"], update)
        assert not latest["progress"]["can_submit"]
        check_members(latest["trial"]["feedback"]["results"][0], ratio, plan)
        assert await trials.trial(t.s, t.p, item["id"], update) == latest
        old = await learning.begin(t.s, t.p, body)
        assert old["historical"] and not old["progress"]["can_submit"]
        assert old["trial"] == trial and old["resources"] == item["resources"]
        with pytest.raises(Refusal) as exc:
            await learning.study(t.s, t.p, item["id"], item["revision"])
        assert exc.value.code == "stale_study"


@pytest.mark.parametrize("citation", ["S", "R"])
async def test_only_the_new_occurrence_supports_the_same_execution(study, citation):
    body, proposal, actions, ratio = scenario(study, "PWSXR", "keep")
    proposal["variants"][0]["quote"] = actions[citation]
    item = await examine(study, body, proposal, "keep", scoped=True, citation=actions["R"])
    assert body.materials.index(actions["S"]) < body.materials.index(actions["R"])
    assert item["progress"]["registration"]["confirmed_option"] is None
