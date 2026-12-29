"""Applicability is local to the assertion, including its subject and governing clause."""
from types import SimpleNamespace

import pytest

from app.tally.host import agent, learn_reextract, learning_checks
from app.tally.tsm import predicates
from tests.tally_logic_samples import Example, atom, claim, differences, occurrences, plan
from tests.tally_scope_samples import requirement
from tests.tally_source_controls import audit, role_check, span


def document(text, *references, left=None, right=None, pop=None):
    columns = {k: "TEXT" for k in ("bin_id", "grade", "shelf", "ward", "serial", "stamp")}
    case = SimpleNamespace(tables={"facts": dict(table="arrivals", columns=columns, snapshot_id=None)})
    state = plan(text, left, right=right, pop=pop, case=case, claims=list(references))
    for ref in state["grounding"]["claims"]:
        phrase = ref["quote"]
        start = ref["start"] if ref.get("start") is not None else text.index(phrase)
        assert text[start:start+len(phrase)] == phrase
    return state


def observed(name, values):
    return learning_checks._profile([dict(row={name: v}) for v in values],
                                    {name: predicates.domain("TEXT")})[name]


@pytest.mark.parametrize("body,tail,live", [
    ("分母只计 shelf=B", "该规定已经废止", Example("现行分母只计 shelf=C", ("right", "shelf", "C"))),
    ("分子要求 grade=A", "上述限制已被撤销", Example("现行分子只计 grade=F", ("left", "grade", "F"))),
    ("总体仅纳入 ward=F", "这一条现已失效", Example("现行总体仅纳入 ward=Z", ("population", "ward", "Z"))),
])
@pytest.mark.parametrize("boundary", ["，", "。", "；"])
def test_immediate_retirement_qualifies_only_the_antecedent(body, tail, live, boundary):
    text = f"{body}{boundary}{tail}，{live}。"
    entries = [("old", "rule", False, body), ("new", "rule", True, str(live))]
    first = role_check(text, entries, [span(text, body)])
    assert first["citations"][0]["inactive"] == ["old"]
    assert role_check(text, entries, [span(text, str(live))])["proofs"][0]["evidence"] == ["new"]
    assert audit(text, (span(text, tail), tail))["partial"]
    role, name, code = live.expression
    term = atom(name, "eq", code)
    slot = "pop" if role == "population" else role
    reference = claim(text, term, str(live), role=role)
    current = document(text, reference, **{slot: term})
    assert [item for _, item in occurrences(current, role)] == [term]
    with pytest.raises(agent.Repair):
        document(text, reference)


@pytest.mark.parametrize("aside", ["该规定没有废止", "撤销的是旧版运输说明", "别的规定已失效", "该规定是否已作废"])
def test_distinct_or_uncertain_retirement_never_waives_the_current_rule(aside):
    text = "分子只计 grade=F，" + aside + "。"
    refs = [("spec", "rule", True, "grade=F"), ("unresolved", "literal", True, aside)]
    result = role_check(text, refs, [span(text, "grade=F"), span(text, aside)])
    assert result["proofs"][0]["evidence"] == ["spec"]
    assert not role_check(text, refs, [span(text, aside)])["proofs"][0]["evidence"]


@pytest.mark.parametrize("name,first,last", [("shelf", "A6", "A9"), ("ward", "W1", "W6")])
@pytest.mark.parametrize("framing", [
    "字典规定 L7 的 {name} 取值仅限 {first}、{last}，且不得为空",
    "字段 {name} 的允许值为 {first} 或 {last}，必须非空",
    "数据质量要求：{name} 必填，合法码为 {first}、{last}",
])
def test_documented_domain_and_presence_are_checkable_but_not_filters(name, first, last, framing):
    premise = framing.format(name=name, first=first, last=last)
    live = f"分子仅纳入 {name}={last}"
    text = premise + "，" + live + "。"
    allowed = requirement(text, premise, table="facts", field=name, op="in", values=[first, last])
    required = requirement(text, premise, table="facts", field=name, op="present", values=[])
    term = atom(name, "eq", last)
    ref = claim(text, term, live)
    proposal = document(text, allowed, required, ref, left=term)
    assert [t for _, t in occurrences(proposal)] == [term]
    reduced = document(text, ref, left=term)
    assert [d["path"] for d in differences(proposal, reduced)] == ["grounding.claims"]
    profile = observed(name, [None, first, last, "unlisted"])
    assert profile["nulls"] == 1 and profile["distinct"] == 4
    assert {v for v, _ in profile["common"] if v} - set(allowed["values"]) == {"unlisted"}


@pytest.mark.parametrize("name", ["bin_id", "grade"])
def test_independent_checks_are_not_promoted_or_erased(name):
    premise, live = f"独立核查 {name} 列必须同时包含 H1 和 H2", f"分母只计 {name} 非空"
    text = f"{premise}。{live}。"
    check = requirement(text, premise, table="facts", field=name, op="contains", values=["H1", "H2"])
    test = atom(name, "present")
    ref = claim(text, test, live, role="right")
    complete = document(text, check, ref, right=test)
    assert not occurrences(complete) and [t for _, t in occurrences(complete, "right")] == [test]
    assert [d["path"] for d in differences(complete, document(text, ref, right=test))] == ["grounding.claims"]
    assert set(check["values"]) - {v for v, _ in observed(name, ["H1", "H3"])["common"]} == {"H2"}


@pytest.mark.parametrize("text", [
    "分母只计 grade 非空。", "分子仅纳入 shelf 取值为 A 的记录。", "旧版字典规定 ward 取值仅限 R、S。",
    "假设 bin_id 必须非空。", "抽样记录中 ward 取值为 Y。", "数据质量要求 grade 必填，该要求已经废止。",
])
def test_only_current_data_premises_flow_to_probes(text):
    state = document(text)
    assert not state.get("probes") and not occurrences(state)
    assert not [c for c in state["grounding"]["claims"] if c.get("field")]
    assert learn_reextract.review(state)["status"] == "not_run"


@pytest.mark.parametrize("field,code", [("shelf", "B2"), ("ward", "F9")])
def test_a_record_retained_for_inspection_is_not_a_filter(field, code):
    live = f"分母只计 {field}={code}"
    for note in [f"{field} 列仅供备查", f"保留 {field} 只用于追溯",
                 f"{field} 仅作备注", f"{field} 只作核对用"]:
        text = f"{note}，{live}。"
        rule = atom(field, "eq", code)
        marked = claim(text, rule, live, role="right")
        ref = requirement(text, note, field=field, table="facts")
        state = document(text, ref, marked, right=rule)
        assert [t for _, t in occurrences(state, "right")] == [rule]
        assert not occurrences(state) and not occurrences(state, "population")
        with pytest.raises(agent.Repair):
            document(text, ref, marked, left=rule)


@pytest.mark.parametrize("name", ["bin_id", "grade"])
def test_unparsed_data_requirement_stays_open_and_does_not_pollute_its_neighbor(name):
    premise, live = f"{name} 的码域须单独核查", f"分子只计 {name}=A"
    text = f"{premise}，{live}。"
    unknown = requirement(text, premise, table="facts", field=name)
    term = atom(name, "eq", "A")
    mark = claim(text, term, live)
    state = document(text, unknown, mark, left=term)
    assert [t for _, t in occurrences(state)] == [term]
    absence, = differences(state, document(text, mark, left=term))
    assert absence["path"] == "grounding.claims" and len(absence["first"]) == 2
    missing, = [c for c in absence["first"] if c["kind"] == "requirement"]
    assert missing["field"] == name and "values" not in missing and "op" not in missing


@pytest.mark.parametrize("name", ["shelf", "ward"])
def test_domain_preserves_literal_punctuation_and_carries_only_local_subjects(name):
    allowed = f"arrivals.{name} 的码域为 [“Q、2”,“P-4”]"
    clause, separate, live = "不允许为空", "grade 必须非空", f"分母只计 {name} 非空"
    text = f"{allowed}，且{clause}。{separate}。{live}。"
    refs = [requirement(text, allowed, table="facts", field=name, op="in", values=["Q、2", "P-4"]),
            requirement(text, clause, table="facts", field=name, op="present", values=[]),
            requirement(text, separate, table=None, field="grade", op="present", values=[])]
    test = atom(name, "present")
    state = document(text, *refs, claim(text, test, live, role="right"), right=test)
    a, b, c, _ = state["grounding"]["claims"]
    assert a["values"] == ["Q、2", "P-4"] and a["table"] == b["table"] == "facts"
    assert c["field"] == "grade" and not c.get("table")
    assert [t for _, t in occurrences(state, "right")] == [test]


@pytest.mark.parametrize("name", ["shelf", "ward"])
def test_purpose_stays_local_to_the_governing_head(name):
    right = f"分母只计 {name}=A，且 grade 必须非空"
    domain, left = f"{name} 的允许值为 A 或 B", f"分子排除 {name} 为空的记录"
    text = f"{right}。{domain}，{left}。"
    one, a, b = atom(name, "present"), atom(name, "eq", "A"), atom("grade", "present")
    premise = requirement(text, domain, table="facts", field=name, op="in", values=["A", "B"])
    refs = [claim(text, one, left), claim(text, a, right, role="right"), claim(text, b, right, role="right")]
    state = document(text, premise, *refs, left=one, right=[[a, b]])
    assert sorted(t["field"] for _, t in occurrences(state, "right")) == sorted([name, "grade"])
    assert [t for _, t in occurrences(state)] == [one]
    with pytest.raises(agent.Repair):
        document(text, premise, *refs, left=one, right=a)


@pytest.mark.parametrize("name", ["shelf", "ward"])
def test_last_assertion_is_the_only_antecedent_and_an_interrogative_is_not_an_act(name):
    text = f"分子只计 {name}=Q，分母只计 grade=F；该条款已作废，分母只计 grade=Y。"
    a, b = atom(name, "eq", "Q"), atom("grade", "eq", "Y")
    refs = [claim(text, a, f"{name}=Q"), claim(text, b, "grade=Y", role="right")]
    current = document(text, *refs, left=a, right=b)
    assert [v for _, v in occurrences(current)] == [a]
    with pytest.raises(agent.Repair):
        document(text, *refs, left=a, right=atom("grade", "eq", "F"))
    question = f"分子只计 {name}=Q。该规定已经废止？"
    unchanged = document(question, claim(question, a, f"{name}=Q"), left=a)
    assert occurrences(unchanged) == occurrences(current)
