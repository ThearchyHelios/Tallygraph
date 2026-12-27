"""A new documentary dependency can contradict an old positive source role."""
import json

import pytest

from app.tally.host import learn_eligibility as gate
from app.tally.host import learn_evidence as proof
from app.tally.host import learning_turn
from app.tally.host.learn_knowledge import NONBINDING
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources


@pytest.fixture(params=["orchard", "stage"])
def study(request):
    key = "plot" if request.param == "orchard" else "performer"
    catalog = {tag: dict(table=alias, source_id="batch", snapshot_id="fixed",
                         columns={"stamp": "DATE", key: "TEXT"})
               for tag, alias in (("A5", "amethyst"), ("C2", "citrine"), ("D9", "topaz"))}
    text = f"A5 为实报明细。C2 为独立应报名册。业务日 stamp。唯一键 {key}。按日计数。"
    prop = dict(name="记录数", unit="份", axes={}, fact=dict(table="A5", day="stamp", keys=[key]),
                roster=dict(table="C2", day="stamp", keys=[key]),
                variants=[dict(meaning="按日计数", quote="按日计数", population=[], right=None,
                               left=dict(op="count", where=[], field=None))])
    state = dict(materials=text, proposal=prop, tables=catalog, progress={"status": "review"},
                 resources={"method": learning_turn.implementation()}, source_log=[{"actor": "owner"}])
    gap, relation = bind(state)
    assert not gap and not relation["pending"]
    state["knowledge"] = {"relation": relation}
    return state


def bind(state):
    book = Sources(state)
    return proof.source_binding(book, state["proposal"], lambda p: not NONBINDING.search(p.body),
                                needs=anchors(book))


def correction(state, note):
    return {**state, "materials": state["materials"] + "\n业务方补充或纠正（最新）：" + note}


def eligible(state):
    # Reseal the current text. The source premise, not the old text digest,
    # must stop both use of the stored result and a manual new window.
    restored = json.loads(json.dumps(state))
    restored["review_basis"] = gate.material_basis(restored)
    return (gate.consistent(restored, {"proof": {"complete": True}}, {}),
            gate.trial_permission(restored))


@pytest.mark.parametrize("cause", [
    "C2 是 A5 的副本", "citrine 由 amethyst 复制生成", "C2 从 A5 导出", "A5 的镜像是 C2",
    "清单 C2 实际来自明细 A5 的拷贝",
])
@pytest.mark.parametrize("consequence", [
    "，不具备独立性，撤回上述依据。", "，其来源并不独立，撤回其原有的登记依据。", "。",
])
def test_dependency_of_the_selected_roster_changes_the_recheck(study, cause, consequence):
    assert eligible(study) == (True, True)
    changed = correction(study, cause + consequence)
    assert changed["tables"] == study["tables"] and changed["proposal"] == study["proposal"]
    assert eligible(changed) == (False, False)
    [issue] = proof.source_revocations(changed)
    assert (issue["table"], issue["role"]) == ("C2", "roster")
    assert cause in Sources(changed).read(issue["ref"])
    gap, relation = bind(changed)
    assert not relation and issue["reason"] in gap
    assert proof.source_roles(Sources(changed), lambda p: True)[:2] == ({"A5"}, set())
    assert "C2" not in {t for t, _ in proof.control_hypotheses(
        Sources(changed), changed["proposal"]["fact"], lambda p: True)}


@pytest.mark.parametrize("note", [
    "D9 由 A5 复制生成，不再独立，撤回原独立性说明。",
    "D9 是 C2 的副本，不具备独立性，撤回其依据。", "C2 的镜像是 D9。",
    "C2 并非由 A5 复制。", "C2 没有从 A5 复制。", "C2 未复制 A5。",
    "C2 和 A5 的字段说明复制到附件。", "C2 与 A5 仅用于核对副本。",
    "我撤回关于 C2 是 A5 的副本的说法。", "有人建议从 A5 复制出 C2。",
    "“C2 是 A5 的副本”是旧版注释。", "C2 是 A5 的镜像？",
    "假设 C2 是 A5 的副本，是否独立？", "上期 C2 是 A5 的镜像。",
])
def test_no_transfer_from_another_subject_or_a_nonassertion(study, note):
    revised = correction(study, note)
    assert proof.source_revocations(revised) == []
    assert eligible(revised) == (True, True)
    gap, relation = bind(revised)
    assert not gap and not relation["pending"]
    assert all(ptr[1] <= len(study["materials"]) for ptr in relation["references"])


def test_replacement_and_reestablishment_need_their_own_evidence(study):
    first = correction(study, "C2 由 A5 复制，因而不是独立来源，撤回原说明。")
    assert eligible(first) == (False, False)
    assert eligible(correction(first, "仍按上次提议统计。")) == (False, False)
    alternate = correction(first, "D9 是独立应报名册。")
    alternate["proposal"] = {**study["proposal"], "roster": {**study["proposal"]["roster"], "table": "D9"}}
    assert proof.source_revocations(alternate) == []
    gap, proof2 = bind(alternate)
    assert not gap and proof2["pair"]["roster"]["table"] == "D9"
    restored = correction(first, "C2 由独立部门事前登记，作为应报名册。")
    gap, proof3 = bind(restored)
    assert not gap and eligible(restored) == (True, True)
    assert any(r[0] >= len(first["materials"]) for r in proof3["references"])
