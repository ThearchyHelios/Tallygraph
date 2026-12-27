"""Two local studies. Equal data cannot authorize a denied choice of grain."""
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period
from app.tally.host import agent, learn_evidence, learn_obligations, learning, trials
from app.tally.host.learn_knowledge import NONBINDING
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources, prose
from app.tally.tsm.graph import compile_rule


@pytest.fixture(params=["sailings", "rehearsals"])
def case(request):
    if request.param == "sailings":
        title, day, key, a, b = "航班靠泊", "dock_day", "berth_no", "F4", "G7"
    else:
        title, day, key, a, b = "乐团排练", "play_on", "session_no", "L2", "R5"
    pair = f"业务日 {day} 和业务键 {key}"
    metric = title + "计数"

    def build(text):
        columns = {day: "DATE", key: "TEXT", "other": "TEXT"}
        tables = {name: dict(source_id="local", snapshot_id="fixed", table=table, columns=columns)
                  for name, table in [(a, "events"), (b, "schedule")]}
        original = f"{a} 是实际明细。{b} 是事前独立应报清单。" + text + metric + "。"
        grain = dict(day=day, keys=[key])
        draft = dict(name=title, unit="", axes={}, fact=dict(table=a, **grain), roster=dict(table=b, **grain),
                     variants=[dict(meaning=metric, quote=metric, left=dict(op="count"))])
        prop = learning.validate_proposal(draft, tables, original)["proposal"]
        state = dict(materials=original, tables=tables, proposal=prop, object="study")
        definition = compile_rule(SimpleNamespace(id="local", revision=1, state=state), 0, "synthetic")
        raw = {side: [dict(row={day: "2026-05-17", key: "Z7"}, query_id=side, index=0)]
               for side in ("base", "expected")}
        result, _ = trials._result(definition, raw, Period(start="2026-05-17", end="2026-05-18"))
        assert result["proof"]["complete"] and result["proof"]["observed"] == result["proof"]["expected"] == 1
        return Sources(state), prop

    return build, pair, day, key


def bind(book, prop):
    return learn_evidence.source_binding(book, prop, lambda s: not NONBINDING.search(prose(s.body)),
                                         needs=anchors(book))


@pytest.mark.parametrize("sentence", [
    "双方不采用{pair}。", "两表不按{pair}一一对应。", "两表按{pair}不一一对应。",
    "{day} 不作为业务日。业务键 {key}。", "业务日 {day}。{key} 不是业务键。",
    "双方按{pair}一一对应。两表不得按{pair}一一对应。",
])
def test_denial_never_certifies_equal_columns(case, sentence):
    build, pair, day, key = case
    book, prop = build(sentence.format(pair=pair, day=day, key=key))
    gap, proof = bind(book, prop)
    assert gap and not proof
    with pytest.raises(agent.Repair):
        learn_obligations.verify(book, prop, [])


@pytest.mark.parametrize("sentence", [
    "双方采用{pair}。", "两表按{pair}一一对应。",
    "旧版两表不按{pair}一一对应。当前双方按{pair}一一对应。",
    "不采用 other 作为业务键。双方按{pair}一一对应。",
    "双方按{pair}一一对应。分子不计 other 等于“撤回”。",
    "双方按{pair}一一对应。没有撤回此前的决定。",
])
def test_positive_and_unrelated_negations(case, sentence):
    build, pair, _, _ = case
    book, prop = build(sentence.format(pair=pair))
    gap, proof = bind(book, prop)
    assert not gap and not proof["pending"]
    refs = [item["ref"] for item in learn_obligations.verify(book, prop, []) if item["kind"] == "identity"]
    assert refs and all("不" not in book.read(p) for p in refs)


def test_recovered_assertion_does_not_reactivate_the_denial(case):
    build, pair, _, _ = case
    book, prop = build(f"双方不按{pair}一一对应。重新确认双方按{pair}一一对应。")
    gap, proof = bind(book, prop)
    assert not gap and not proof["pending"]
    refs = [item["ref"] for item in learn_obligations.verify(book, prop, []) if item["kind"] == "identity"]
    assert refs and all("重新确认" in book.read(p) and p in proof["references"] for p in refs)
