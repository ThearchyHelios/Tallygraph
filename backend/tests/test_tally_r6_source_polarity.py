"""Two local studies. Equal data cannot authorize a denied choice of grain."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period
from app.tally.host import active_learning, agent, trials
from app.tally.tsm.graph import compile_rule
from tests.tally_logic_samples import Example, cite, distinguish, unsigned
from tests.tally_role_samples import role
from tests.tally_scope_samples import pending, requirement, unresolved


@pytest.fixture(params=["sailings", "rehearsals"])
def case(request):
    if request.param == "sailings":
        title, day, key, a, b = "航班靠泊", "dock_day", "berth_no", "F4", "G7"
    else:
        title, day, key, a, b = "乐团排练", "play_on", "session_no", "L2", "R5"
    pair = f"业务日 {day} 和业务键 {key}"
    metric = title + "计数"

    def build(text, *, current=None):
        columns = {day: "DATE", key: "TEXT", "other": "TEXT"}
        tables = {name: dict(source_id="local", snapshot_id="fixed", table=table, columns=columns)
                  for name, table in [(a, "events"), (b, "schedule")]}
        fact, roster = f"{a} 是实际明细。", f"{b} 是事前独立应报清单。"
        original = fact + roster + text + metric + "。"
        grain = dict(day=day, keys=[key])
        draft = dict(name=title, unit="", axes={}, fact=dict(table=a, **grain), roster=dict(table=b, **grain),
                     variants=[dict(meaning=metric, quote=metric, left=dict(op="count"))])
        claims = [dict(kind="source", slot=slot, table=tag, quote=quote, start=original.index(quote))
                  for slot, tag, quote in (("fact", a, fact), ("roster", b, roster))]
        if current is None:
            claims.append(requirement(original, text, table=None))
            draft["issues"] = [unresolved(text, "identity")]
        else:
            claims.extend(role(original, slot, field, current, table=tag)
                          for tag in (a, b) for slot, field in (("time", day), ("identity", key)))
        draft["grounding"] = dict(version=1, claims=claims)
        state = dict(materials=original, tables=tables, object="study", zone="UTC")
        state.update(active_learning.candidate(state, draft))
        unsigned(state)
        assert cite(original, [(c["start"], c["quote"]) for c in claims]) == [c["quote"] for c in claims]
        definition = compile_rule(SimpleNamespace(id="local", revision=1, state=state), 0, "synthetic")
        raw = {side: [dict(row={day: "2026-05-17", key: "Z7"}, query_id=side, index=0)]
               for side in ("base", "expected")}
        period = Period(start="2026-05-17", end="2026-05-18")
        result, members = trials._result(definition, raw, period)
        assert result["proof"]["complete"] and result["proof"]["observed"] == result["proof"]["expected"] == 1
        assert result["value"] == "1" and set(members) == {("2026-05-17", "Z7")}
        raw["expected"][0]["row"][key] = "Z8"
        conflict, none = trials._result(definition, raw, period)
        assert none is None and conflict["issue"]["code"] == "population_gap"
        assert conflict["issue"]["examples"]["missing"] == [["2026-05-17", "Z8"]]
        assert conflict["issue"]["examples"]["extra"] == [["2026-05-17", "Z7"]]
        # Equal names and coincident keys never certify which table is the fact.
        for slot, wrong in ((0, b), (1, a)):
            changed = deepcopy(draft)
            changed["grounding"]["claims"][slot]["table"] = wrong
            with pytest.raises(agent.Repair):
                active_learning.candidate(state, changed)
        return state, draft

    return build, pair, day, key


def binding(state, raw, current):
    refs = [c for c in state["grounding"]["claims"] if c["kind"] == "identity"]
    expected = [(link["table"], slot, field) for link in (raw["fact"], raw["roster"])
                for slot, field in (("time", link["day"]), ("identity", link["keys"][0]))]
    assert [(r["table"], r["slot"], r["field"]) for r in refs] == expected
    assert not state["notices"] and all(c["quote"] == current for c in refs)
    assert all(c["start"] == state["materials"].index(current) for c in refs)
    wrong = deepcopy(raw)
    wrong["roster"]["keys"] = ["other"]
    with pytest.raises(agent.Repair):
        active_learning.candidate(state, wrong)
    return refs


@pytest.mark.parametrize("sentence", [
    "双方不采用{pair}。", "两表不按{pair}一一对应。", "两表按{pair}不一一对应。",
    "{day} 不作为业务日。业务键 {key}。", "业务日 {day}。{key} 不是业务键。",
    "双方按{pair}一一对应。两表不得按{pair}一一对应。",
])
def test_denial_never_certifies_equal_columns(case, sentence):
    build, pair, day, key = case
    text = sentence.format(pair=pair, day=day, key=key)
    state, raw = build(text)
    pending(state, text)
    refs = state["grounding"]["claims"]
    assert [r["kind"] for r in refs] == ["source", "source", "requirement"]
    assert refs[-1]["quote"] == text and state["notices"][0]["slot"] == "identity"
    assert not any(r["kind"] == "identity" for r in refs)
    # Removing the issue alone cannot supply any positive identity reference.
    omitted = dict(raw, issues=[])
    changed = {**state, **active_learning.candidate(state, omitted)}
    distinguish(state, changed, path="notices")
    unsigned(changed)


@pytest.mark.parametrize("sentence", [
    Example("双方采用{pair}。", "双方采用{pair}。"),
    Example("两表按{pair}一一对应。", "两表按{pair}一一对应。"),
    Example("旧版两表不按{pair}一一对应。当前双方按{pair}一一对应。", "当前双方按{pair}一一对应。"),
    Example("不采用 other 作为业务键。双方按{pair}一一对应。", "双方按{pair}一一对应。"),
    Example("双方按{pair}一一对应。分子不计 other 等于“撤回”。", "双方按{pair}一一对应。"),
    Example("双方按{pair}一一对应。没有撤回此前的决定。", "双方按{pair}一一对应。"),
])
def test_positive_and_unrelated_negations(case, sentence):
    build, pair, _, _ = case
    current = sentence.expression.format(pair=pair)
    state, raw = build(sentence.format(pair=pair), current=current)
    refs = binding(state, raw, current)
    assert len(refs) == 4 and all("不" not in r["quote"] for r in refs)


def test_recovered_assertion_does_not_reactivate_the_denial(case):
    build, pair, _, _ = case
    old = f"双方不按{pair}一一对应。"
    current = f"重新确认双方按{pair}一一对应。"
    state, raw = build(old + current, current=current)
    refs = binding(state, raw, current)
    offset = state["materials"].index(old)
    assert len(refs) == 4 and all(r["start"] == offset + len(old) for r in refs)
    # Reusing the earlier coordinate for the current assertion is a literal mismatch.
    stale = deepcopy(raw)
    for ref in stale["grounding"]["claims"][2:]:
        ref["start"] = offset
    with pytest.raises(agent.Repair):
        active_learning.candidate(state, stale)
