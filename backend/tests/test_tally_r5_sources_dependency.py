"""Distinguish a new source premise from an unsigned note about another role."""
from copy import deepcopy

import pytest

from app.tally.host import learn_registration
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.tally_source_changes import open_pair, supplement
from tests.tally_source_controls import role_check, span


@pytest.fixture(params=["orchard", "stage"])
async def study(request, interview):
    key = "plot" if request.param == "orchard" else "performer"
    text = f"A5 为实报明细。C2 为独立应报名册。业务日 stamp。唯一键 {key}。按日计数。"
    before = await open_pair(interview, text, ("amethyst", "citrine", "topaz"),
                             day="stamp", key=key, quote="按日计数")
    return interview, before


def control(rev):
    option, = rev.options
    columns = {item["label"]: item for item in option["items"]}
    assert columns["correspondence"]["value"] == [option["execution"][k] for k in ("fact", "roster")]
    assert not rev.view["progress"]["can_submit"]
    assert learn_registration.confirmed(rev.state) is None
    return columns


@pytest.mark.parametrize("cause", [
    "C2 是 A5 的副本", "citrine 由 amethyst 复制生成", "C2 从 A5 导出", "A5 的镜像是 C2",
    "清单 C2 实际来自明细 A5 的拷贝",
])
@pytest.mark.parametrize("consequence", [
    "，不具备独立性，撤回上述依据。", "，其来源并不独立，撤回其原有的登记依据。", "。",
])
async def test_dependency_of_the_selected_roster_changes_the_recheck(study, cause, consequence):
    flow, before = study
    alert = cause + consequence
    # A typed open issue is supplied by a model fixture, not deduced by the host from a phrase.
    changed, check = await supplement(flow, before, alert, proposal=dict(flow.plan, unresolved=[alert]))
    assert changed.state["tables"] == before.state["tables"]
    assert changed.state["proposal"]["roster"] == before.state["proposal"]["roster"]
    assert control(changed) == control(before)
    assert not learn_registration.eligible_offer(changed.state, changed.state["mandate"])
    assert learn_registration.eligible_offer(before.state, before.state["mandate"])
    assert any(d["path"] == "unresolved" and d["first"] == [alert] for d in check["differences"])
    assert any(g["reason"] == "unverified_issue" for g in changed.state["inquiry"]["gaps"])
    await flow.stale(changed, before, text=alert)


@pytest.mark.parametrize("note", [
    "D9 由 A5 复制生成，不再独立，撤回原独立性说明。",
    "D9 是 C2 的副本，不具备独立性，撤回其依据。", "C2 的镜像是 D9。",
    "C2 并非由 A5 复制。", "C2 没有从 A5 复制。", "C2 未复制 A5。",
    "C2 和 A5 的字段说明复制到附件。", "C2 与 A5 仅用于核对副本。",
    "我撤回关于 C2 是 A5 的副本的说法。", "有人建议从 A5 复制出 C2。",
    "“C2 是 A5 的副本”是旧版注释。", "C2 是 A5 的镜像？",
    "假设 C2 是 A5 的副本，是否独立？", "上期 C2 是 A5 的镜像。",
])
async def test_no_transfer_from_another_subject_or_a_nonassertion(study, note):
    flow, before = study
    revised, check = await supplement(flow, before, note)
    assert control(revised) == control(before)
    assert revised.state["proposal"] == before.state["proposal"]
    assert check["paragraphs"][-1]["text"] == note
    assert learn_registration.eligible_offer(revised.state, revised.state["mandate"])
    assert not any(row["path"] in {"fact", "roster"} for row in check["differences"])
    assert revised.offer["issue_id"] != before.offer["issue_id"]


async def test_replacement_and_reestablishment_need_their_own_evidence(study):
    flow, before = study
    dependency = "C2 由 A5 复制，因而不是独立来源，撤回原说明。"
    unresolved = dict(flow.plan, unresolved=[dependency])
    first, _ = await supplement(flow, before, dependency, proposal=unresolved)
    held, _ = await supplement(flow, first, "仍按上次提议统计。", proposal=unresolved)
    assert not learn_registration.eligible_offer(held.state, held.state["mandate"])
    changed = deepcopy(flow.plan)
    changed["roster"]["table"] = "T3"
    alternate, check = await supplement(flow, held, "D9 是独立应报名册。", proposal=changed)
    assert any(item["path"] == "roster" for item in check["differences"])
    old, new = control(held), control(alternate)
    assert old["fact"] == new["fact"]
    assert old["roster"] != new["roster"] and old["correspondence"] != new["correspondence"]
    note = "C2 由独立部门事前登记，作为应报名册。"
    revised, review = await supplement(flow, alternate, note)
    assert control(revised) == control(before)
    assert revised.options[0]["id"] != before.options[0]["id"]
    assert len({s["id"] for s in review["paragraphs"]}) == 5
    assert review["paragraphs"][-1]["text"] == note
    records = [("new", "literal", True, note)]
    pair = {"atom": old["correspondence"]["id"]}
    assert role_check(note, records, [span(note, note)], demanded="literal",
                      positions=pair)["proofs"][0]["evidence"] == ["new"]
    substituted = {"atom": new["correspondence"]["id"]}
    mismatch = role_check(note, records, [span(note, note)], demanded="literal",
                          positions=pair, candidate=substituted)
    assert mismatch["plan"]["unbound"] == ["control"] and mismatch["plan"]["extra"] == ["use"]
    await flow.stale(revised, held, text=dependency)
