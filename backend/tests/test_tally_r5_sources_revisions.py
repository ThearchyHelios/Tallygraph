"""Synthetic source changes delivered after a correctly grounded proposal."""
from copy import deepcopy
import json

import pytest

from app.tally.host import learn_evidence as proof
from app.tally.host.learn_knowledge import NONBINDING
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources


def study(domain):
    key, metric = ("instrument", "samples") if domain == "lab" else ("van", "parcels")
    grain = dict(day="stamp", keys=[key])
    columns = {"stamp": "DATE", key: "TEXT"}
    sources = {tag: dict(name=tag, table=name, columns=dict(columns), snapshot_id="snapshot", source_id="unit")
               for tag, name in [("P4", "receipts"), ("R8", "panel"), ("W3", "spare")]}
    sources["P4"]["columns"][metric] = "INTEGER"
    rule = f"对 {metric} 求和"
    proposal = dict(name="合计", unit="个", axes={}, fact=dict(table="P4", **grain), roster=dict(table="R8", **grain),
                    variants=[dict(meaning=rule, quote=rule, population=[], right=None,
                                   left=dict(op="sum", field=metric, where=[]))])
    return dict(materials=f"P4 是实际明细。R8 是独立应报清单。业务日 stamp。唯一键 {key}。{rule}。",
                proposal=proposal, tables=sources)


def revise(state, text):
    return {**state, "materials": state["materials"] + "\n业务方补充或纠正（最新）：" + text}


def binding(state):
    book = Sources(state)
    return proof.source_binding(book, state["proposal"],
                                lambda p: not p.background and not p.choice and not NONBINDING.search(p.body),
                                needs=anchors(book))


@pytest.mark.parametrize("domain", ["lab", "freight"])
@pytest.mark.parametrize("message,table,role", [
    ("撤回关于 R8 独立性的确认。", "R8", "roster"),
    ("R8 的独立性声明已撤回。", "R8", "roster"),
    ("更正：panel 并非独立应报清单。", "R8", "roster"),
    ("R8 不再独立。", "R8", "roster"),
    ("撤销此前对清单独立性的认定。", "R8", "roster"),
    ("原来所称 R8 独立的说法作废。", "R8", "roster"),
    ("我撤回“R8 是独立应报清单”的声明。", "R8", "roster"),
    ("我方撤回 P4 为事实来源的说明。", "P4", "fact"),
    ("P4 不再用作实报表。", "P4", "fact"),
])
def test_a_later_change_has_an_object_and_a_verifiable_proof_on_reload(domain, message, table, role):
    state = study(domain)
    assert not binding(state)[0]
    changed = revise(state, message)
    assert changed["tables"] == state["tables"] and changed["proposal"] == state["proposal"]
    gap, relation = binding(changed)
    assert gap and not relation
    [issue] = proof.source_revocations(json.loads(json.dumps(changed)))
    assert issue["table"] == table and issue["role"] == role
    assert issue["ref"][0] >= len(state["materials"]) and Sources(changed).read(issue["ref"])
    assert issue["reason"] in gap


@pytest.mark.parametrize("message", [
    "没有撤回 R8 的独立性声明。", "我否认撤回 R8 独立性的说法。", "有人建议撤回 R8 的独立性。",
    "假如撤回 R8 的独立性认定，后果是什么？", "据说 R8 不再独立。", "是否撤回 R8 独立性的确认？",
    "“撤销 R8 的独立性声明”是讨论主题。", "旧版曾撤回 R8 独立性认定。",
    "撤回 R8 的分类说明。", "撤回 W3 是独立清单的声明。", "R8 不作为事实来源。",
    "撤回 P4 的独立应报说明。", "我撤回此前对运输路线的决定，R8 仍是独立应报清单。",
])
def test_no_authority_transfer_between_actors_roles_and_tables(message):
    state = revise(study("lab"), message)
    gap, relation = binding(state)
    assert not gap and not relation.get("pending")
    assert proof.source_revocations(state) == []


@pytest.mark.parametrize("domain", ["lab", "freight"])
@pytest.mark.parametrize("restore,ok", [
    ("继续使用原提议。", False), ("重新确认 W3 是独立应报名册。", False),
    ("考虑恢复 R8 的独立性。", False), ("确认 R8 和实报条数一样。", False),
    ("经复核，重新确认 R8 为独立应报清单。", True),
    ("核实了登记来源，R8 由独立部门事前登记，作为应报清单。", True),
])
def test_only_new_positive_evidence_for_the_same_subject_can_restore(domain, restore, ok):
    state = revise(study(domain), "我撤回 R8 作为独立清单的确认。")
    before = len(state["materials"])
    after = revise(state, restore)
    gap, relation = binding(after)
    assert bool(gap) != ok
    assert bool(proof.source_revocations(after)) != ok
    if ok:
        assert any(p[0] >= before for p in relation["references"])


@pytest.mark.parametrize("domain", ["lab", "freight"])
def test_replacement_retires_only_the_affected_source_and_preserves_its_counterpart(domain):
    state = revise(study(domain), "撤回 R8 的独立性声明，W3 是另行核实的独立应报名册。")
    state["proposal"] = deepcopy(state["proposal"])
    state["proposal"]["roster"]["table"] = "W3"
    assert not proof.source_revocations(state)
    gap, relation = binding(state)
    assert not gap and relation["pair"]["roster"]["table"] == "W3"
    assert not any("R8" in Sources(state).read(p) for p in relation["references"])
    assert proof.source_roles(Sources(state), lambda part: True)[:2] == ({"P4"}, {"W3"})
