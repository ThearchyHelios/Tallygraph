"""Synthetic source changes delivered after a correctly grounded proposal."""
from copy import deepcopy

import pytest

from app.tally.host import agent, learn_registration
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.tally_source_changes import open_pair, supplement
from tests.tally_source_controls import anchor, coordinates, propose, role_check, span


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


async def measured(flow, domain):
    state = study(domain)
    prop = state["proposal"]
    term = prop["variants"][0]
    return await open_pair(flow, state["materials"], ("receipts", "panel", "spare"),
                           day="stamp", key=prop["fact"]["keys"][0], quote=term["quote"],
                           metric=term["left"]["field"])


def claims(state):
    text = state["materials"]
    return [anchor(text, "fact", "P4", text.split("。")[0]),
            anchor(text, "roster", "R8", "R8 是独立应报清单")]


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
async def test_a_later_change_has_an_object_and_a_verifiable_proof_on_reload(domain, message, table, role, interview):
    before = await measured(interview, domain)
    plan = dict(interview.plan, unresolved=[message])
    changed, check = await supplement(interview, before, message, proposal=plan, scope=role)
    assert changed.state["tables"] == before.state["tables"]
    assert changed.state["proposal"][role] == before.state["proposal"][role]
    assert changed.state["proposal"][role]["table"] == {"P4": "T1", "R8": "T2"}[table]
    assert coordinates(before.state) == coordinates(changed.state)
    assert not learn_registration.eligible_offer(changed.state, changed.state["mandate"])
    assert any(d["path"] == "unresolved" and d["first"] == [message] for d in check["differences"])
    copy = await interview.reload(changed.view)
    assert copy.events == changed.events and copy.state["answers"][-1]["scope"] == role
    assert copy.state["materials"] == before.state["materials"]
    assert copy.state["answers"][-1]["prior_head"] == before.event["head"]


@pytest.mark.parametrize("message", [
    "没有撤回 R8 的独立性声明。", "我否认撤回 R8 独立性的说法。", "有人建议撤回 R8 的独立性。",
    "假如撤回 R8 的独立性认定，后果是什么？", "据说 R8 不再独立。", "是否撤回 R8 独立性的确认？",
    "“撤销 R8 的独立性声明”是讨论主题。", "旧版曾撤回 R8 独立性认定。",
    "撤回 R8 的分类说明。", "撤回 W3 是独立清单的声明。", "R8 不作为事实来源。",
    "撤回 P4 的独立应报说明。", "我撤回此前对运输路线的决定，R8 仍是独立应报清单。",
])
async def test_no_authority_transfer_between_actors_roles_and_tables(message, interview):
    original = await measured(interview, "lab")
    update, _ = await supplement(interview, original, message)
    assert coordinates(original.state) == coordinates(update.state)
    assert update.state["proposal"]["unresolved"] == []
    assert learn_registration.eligible_offer(update.state, update.state["mandate"])
    assert update.offer["issue_id"] != original.offer["issue_id"]
    await interview.stale(update, original, text=message)


@pytest.mark.parametrize("domain", ["lab", "freight"])
@pytest.mark.parametrize("restore,ok", [
    ("继续使用原提议。", False), ("重新确认 W3 是独立应报名册。", False),
    ("考虑恢复 R8 的独立性。", False), ("确认 R8 和实报条数一样。", False),
    ("经复核，重新确认 R8 为独立应报清单。", True),
    ("核实了登记来源，R8 由独立部门事前登记，作为应报清单。", True),
])
async def test_only_new_positive_evidence_for_the_same_subject_can_restore(domain, restore, ok, interview):
    before = await measured(interview, domain)
    old = "我撤回 R8 作为独立清单的确认。"
    pending = dict(interview.plan, unresolved=[old])
    held, _ = await supplement(interview, before, old, proposal=pending)
    after, checks = await supplement(interview, held, restore, proposal=interview.plan if ok else pending)
    assert learn_registration.eligible_offer(after.state, after.state["mandate"]) is ok
    assert [p["text"] for p in checks["paragraphs"][-2:]] == [old, restore]
    assert len({p.offer["issue_id"] for p in (before, held, after)}) == 3
    assert before.options[0]["execution"] == after.options[0]["execution"]
    assert not learn_registration.confirmed(after.state)
    assert after.view["progress"]["effort"]["restored"] == 0
    await interview.stale(after, held, text=restore)


@pytest.mark.parametrize("domain", ["lab", "freight"])
async def test_replacement_retires_only_the_affected_source_and_preserves_its_counterpart(domain, interview):
    before = await measured(interview, domain)
    plan = deepcopy(interview.plan)
    plan["roster"]["table"] = "T3"
    note = "撤回 R8 的独立性声明，W3 是另行核实的独立应报名册。"
    later, check = await supplement(interview, before, note, proposal=plan)
    a, b = coordinates(before.state), coordinates(later.state)
    assert {key for key in a if a[key] != b[key]} == {"roster", "correspondence"}
    assert b["roster"]["value"]["table"] == "T3"
    assert {d["path"] for d in check["differences"]} == {"grounding.claims", "answers[0]", "roster"}
    assert later.results[0]["value"] == before.results[0]["value"] == "8"


def counted(domain, description):
    # Identical projections eliminate any measurement/column shortcut.
    state = study(domain)
    state["tables"]["P4"]["columns"] = dict(state["tables"]["R8"]["columns"])
    state["tables"]["R8"].update(source_id="external", snapshot_id="separate")
    state["proposal"]["variants"][0].update(left=dict(op="count", where=[], field=None),
                                            meaning="逐日计数", quote="逐日计数")
    key, = state["proposal"]["fact"]["keys"]
    subject = "仪器逐批采集" if domain == "lab" else "各站早班装车"
    state["materials"] = (description.format(subject=subject) + "。R8 是独立应报清单。"
                          f"业务日 stamp。唯一键 {key}。逐日计数。")
    return state


@pytest.mark.parametrize("domain", ["lab", "freight"])
@pytest.mark.parametrize("description", [
    "P4 是{subject}的明细", "P4 提供{subject}实报记录", "receipts 为{subject}明细表",
    "P4 是{subject}的实际明细来源", "P4：{subject}明细", "{subject}实收明细取自 P4",
])
def test_a_qualified_role_belongs_to_the_named_relation_not_to_the_shape(domain, description):
    state = counted(domain, description)
    refs = claims(state)
    current = propose(state, refs)
    assert learn_registration.eligible_offer(current, current["mandate"])
    assert coordinates(current)["fact"]["value"]["table"] == "P4"
    assert current["grounding"]["claims"][0]["start"] == 0
    prop = state["proposal"]
    prop["fact"], prop["roster"] = prop["roster"], prop["fact"]
    with pytest.raises(agent.Repair, match="来源绑定"):
        propose(state, refs)


@pytest.mark.parametrize("domain", ["lab", "freight"])
@pytest.mark.parametrize("description", [
    "P40 是{subject}的明细", "P4 保存关于{subject}明细的标签", "P4 用于核对{subject}明细",
    "P4 并非{subject}明细", "有人建议 P4 作为{subject}明细", "P4 可能是{subject}明细",
    "P4 是{subject}明细的副本", "P4 记录的字段名为“{subject}明细”",
    "P4 是{subject}明细的说明表", "P4 是与{subject}明细相同的表",
    "P4 是{subject}明细。W3 是{subject}明细",
])
def test_modifiers_cannot_launder_a_reference_or_an_ambiguous_assignment(domain, description):
    state = counted(domain, description)
    fact, roster = claims(state)
    partial = propose(state, [roster], pending=[fact["quote"]])
    assert not learn_registration.eligible_offer(partial, partial["mandate"])
    assert coordinates(partial)["fact"]["value"]["table"] == "P4"
    assert all(ref["slot"] != "fact" for ref in partial["grounding"]["claims"])


@pytest.mark.parametrize("domain", ["lab", "freight"])
def test_a_descriptive_fact_still_requires_independence(domain):
    state = counted(domain, "P4 是{subject}的明细表")
    refs = claims(state)
    assert len(propose(state, refs)["grounding"]["claims"]) == 2
    state["materials"] = state["materials"].replace("独立应报", "应报")
    with pytest.raises(agent.Repair, match="原文"):
        propose(state, refs)
    text = state["materials"]
    clause = "R8 是应报清单"
    result = role_check(text, [("roster", "designation", True, clause)],
                        [span(text, clause)], demanded="independence")
    assert result["proofs"][0]["state"] == "unknown"
