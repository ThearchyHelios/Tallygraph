"""Applicability is local to the assertion, including its subject and governing clause."""
import json

import pytest

from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources


def document(text):
    columns = {"bin_id": "TEXT", "shelf": "TEXT", "ward": "TEXT", "grade": "TEXT"}
    return Sources(dict(materials=text, tables={"L7": dict(table="arrivals", columns=columns)}))


@pytest.mark.parametrize("body,tail,live", [
    ("分母只计 shelf=B", "该规定已经废止", "现行分母只计 shelf=C"),
    ("分子要求 grade=A", "上述限制已被撤销", "现行分子只计 grade=F"),
    ("总体仅纳入 ward=F", "这一条现已失效", "现行总体仅纳入 ward=Z"),
])
@pytest.mark.parametrize("boundary", ["，", "。", "；"])
def test_immediate_retirement_qualifies_only_the_antecedent(body, tail, live, boundary):
    book = document(f"{body}{boundary}{tail}，{live}。")
    info = book.authority(*book.cite(body)[:2])
    assert not info["active"] and info["kind"] == "history"
    assert tail in [book.read(r) for r in info["basis"]]
    assert book.authority(*book.cite(live)[:2])["active"]
    assert {n.value for n in anchors(book) if n.kind == "test" and not n.background} == {live[-1]}


@pytest.mark.parametrize("aside", ["该规定没有废止", "撤销的是旧版运输说明", "别的规定已失效", "该规定是否已作废"])
def test_distinct_or_uncertain_retirement_never_waives_the_current_rule(aside):
    book = document("分子只计 grade=F，" + aside + "。")
    assert book.authority(*book.cite("grade=F")[:2])["active"]


@pytest.mark.parametrize("name,first,last", [("shelf", "A6", "A9"), ("ward", "W1", "W6")])
@pytest.mark.parametrize("framing", [
    "字典规定 L7 的 {name} 取值仅限 {first}、{last}，且不得为空",
    "字段 {name} 的允许值为 {first} 或 {last}，必须非空",
    "数据质量要求：{name} 必填，合法码为 {first}、{last}",
])
def test_documented_domain_and_presence_are_checkable_but_not_filters(name, first, last, framing):
    premise = framing.format(name=name, first=first, last=last)
    live = f"分子仅纳入 {name}={last}"
    book = document(premise + "，" + live + "。")
    descriptor = book.authority(*book.cite(premise)[:2])
    assert not descriptor["active"] and descriptor["purpose"] == "domain"
    assert book.authority(*book.cite(live)[:2])["active"]
    assert {n.value for n in anchors(book) if n.kind == "test" and not n.background} == {last}
    checks = json.loads(json.dumps(book.domain_checks()))
    assert {check["kind"]: check["values"] for check in checks} == dict(allowed=[first, last], required=[])
    assert len(checks) == 2
    assert all(c["field"] == name and c["tables"] == (["L7"] if "L7" in premise else []) for c in checks)
    assert all(book.read(c["ref"]) and c["ref"] in c["basis"] for c in checks)


@pytest.mark.parametrize("name", ["bin_id", "grade"])
def test_independent_checks_are_not_promoted_or_erased(name):
    book = document(f"独立核查 {name} 列必须同时包含 H1 和 H2。分母只计 {name} 非空。")
    [check] = book.domain_checks()
    assert (check["kind"], check["field"], check["values"]) == ("contains", name, ["H1", "H2"])
    assert book.authority(*book.cite(f"分母只计 {name} 非空")[:2])["active"]
    assert any(n.kind == "test" and not n.background for n in anchors(book))


@pytest.mark.parametrize("text", [
    "分母只计 grade 非空。", "分子仅纳入 shelf 取值为 A 的记录。", "旧版字典规定 ward 取值仅限 R、S。",
    "假设 bin_id 必须非空。", "抽样记录中 ward 取值为 Y。", "数据质量要求 grade 必填，该要求已经废止。",
])
def test_only_current_data_premises_flow_to_probes(text):
    assert not document(text).domain_checks()


@pytest.mark.parametrize("field,code", [("shelf", "B2"), ("ward", "F9")])
def test_a_record_retained_for_inspection_is_not_a_filter(field, code):
    live = f"分母只计 {field}={code}"
    for note in [f"{field} 列仅供备查", f"保留 {field} 只用于追溯",
                 f"{field} 仅作备注", f"{field} 只作核对用"]:
        book = document(f"{note}，{live}。")
        status = book.authority(*book.cite(note)[:2])
        assert not status["active"] and status["purpose"] == "reference"
        assert not book.domain_checks()
        assert book.authority(*book.cite(live)[:2])["active"]
        assert all(n.background or n.start > len(note) for n in anchors(book))


@pytest.mark.parametrize("name", ["bin_id", "grade"])
def test_unparsed_data_requirement_stays_open_and_does_not_pollute_its_neighbor(name):
    book = document(f"{name} 的码域须单独核查，分子只计 {name}=A。")
    [pending] = book.domain_checks()
    assert (pending["kind"], pending["field"]) == ("unresolved", name)
    assert book.read(pending["ref"]) == name + " 的码域须单独核查"
    assert [n.value for n in anchors(book) if n.kind == "test" and not n.background] == ["A"]


@pytest.mark.parametrize("name", ["shelf", "ward"])
def test_domain_preserves_literal_punctuation_and_carries_only_local_subjects(name):
    book = document(f"arrivals.{name} 的码域为 [“Q、2”,“P-4”]，且不允许为空。"
                    f"grade 必须非空。分母只计 {name} 非空。")
    allowed, required, separate = book.domain_checks()
    assert allowed["kind"] == "allowed" and allowed["values"] == ["Q、2", "P-4"]
    assert required["field"] == allowed["field"] == name
    assert required["tables"] == allowed["tables"] == ["L7"]
    assert allowed["ref"] in required["basis"]
    assert separate["field"] == "grade" and not separate["tables"]


@pytest.mark.parametrize("name", ["shelf", "ward"])
def test_purpose_stays_local_to_the_governing_head(name):
    book = document(f"分母只计 {name}=A，且 grade 必须非空。{name} 的允许值为 A 或 B，"
                    f"分子排除 {name} 为空的记录。")
    assert book.authority(*book.cite("grade 必须非空")[:2])["active"]
    assert book.authority(*book.cite(f"分子排除 {name} 为空的记录")[:2])["active"]
    [allowed] = book.domain_checks()
    assert (allowed["kind"], allowed["field"]) == ("allowed", name)


@pytest.mark.parametrize("name", ["shelf", "ward"])
def test_last_assertion_is_the_only_antecedent_and_an_interrogative_is_not_an_act(name):
    book = document(f"分子只计 {name}=Q，分母只计 grade=F；该条款已作废，分母只计 grade=Y。")
    assert book.authority(*book.cite(f"{name}=Q")[:2])["active"]
    assert not book.authority(*book.cite("grade=F")[:2])["active"]
    assert book.authority(*book.cite("grade=Y")[:2])["active"]
    question = document(f"分子只计 {name}=Q。该规定已经废止？")
    assert question.authority(*question.cite(f"{name}=Q")[:2])["active"]
