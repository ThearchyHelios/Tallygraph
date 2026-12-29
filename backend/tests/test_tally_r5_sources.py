"""Pair and identity controls with the exact same physical schemas."""
from copy import deepcopy

import pytest

from app.tally.contracts import digest
from app.tally.host import agent, learn_registration, learning_checks
from app.tally.tsm import predicates
from tests.tally_logic_samples import Example, differences
from tests.tally_source_controls import anchor, audit, coordinates, propose, role_check, span


def asset(name, **columns):
    return dict(table=name, source_id="unit", snapshot_id="freeze", name="同批文件",
                columns=columns or dict(biz="DATE", code="TEXT", serial="TEXT", mass="INTEGER"))


def study(text):
    grain = dict(day="biz", keys=["code", "serial"])
    prop = dict(fact=dict(table="X1", **grain), roster=dict(table="X2", **deepcopy(grain)),
                variants=[dict(meaning="按日计数", quote="逐日计数", population=[],
                               left=dict(op="count", where=[], field=None), right=None)], axes={},
                name="按日计数", unit="个", question="", unresolved=[])
    return dict(materials=text, proposal=prop, tables={"X1": asset("detail"), "X2": asset("scheduled")})


def pair(state, *, fact="X1 是本次实报明细", roster="X2 是独立应报登记表"):
    return [anchor(state["materials"], role, table, clause)
            for role, table, clause in (("fact", "X1", fact), ("roster", "X2", roster)) if clause]


def bind(state, *, pending=(), refs=None, quote=None):
    return propose(state, refs or pair(state), pending=pending, quote=quote or state["materials"])


ACTIVE = "X1 是本次实报明细。X2 是独立应报登记表。"


@pytest.mark.parametrize("other", [
    Example("上批 X3 是独立应报清单。", "history"), Example("当前抽样观察 X3 作为应报清单。", "observation"),
    Example("假设 X3 是独立应报清单。", "hypothesis"), Example("旧版 X3 是独立应报清单。", "history"),
    Example("X3 是另一份独立应报清单。", "assignment"),
])
def test_competing_role_must_have_applicable_authority(other):
    state = study(ACTIVE + other)
    state["tables"]["X3"] = asset("confounder")
    pending = [str(other)] if other.expression == "assignment" else []
    candidate = bind(state, pending=pending)
    assert candidate["proposal"]["unresolved"] == pending
    assert coordinates(candidate)["roster"]["value"]["table"] == "X2"
    assert {ref["table"] for ref in candidate["grounding"]["claims"]} == {"X1", "X2"}
    evidence = role_check(state["materials"], [("spare", other.expression, True, str(other))],
                          [span(state["materials"], str(other))], demanded="assignment")
    assert bool(evidence["proofs"][0]["evidence"]) == bool(pending)
    state["proposal"]["roster"]["table"] = "X3"
    with pytest.raises(agent.Repair, match="来源绑定"):
        bind(state)


@pytest.mark.parametrize("text", [
    Example(ACTIVE, ("X1 是本次实报明细", "X2 是独立应报登记表")),
    Example("X2 为独立应报名册，X1 为实收记录。", ("X1 为实收记录", "X2 为独立应报名册")),
    Example("旧版 X2 仅供参考，现行 X2 是独立应报登记表。X1 是实际记录。", ("X1 是实际记录", "现行 X2 是独立应报登记表")),
])
def test_positive_role_evidence_is_local_and_order_independent(text):
    state = study(str(text))
    fact, roster = text.expression
    refs = pair(state, fact=fact, roster=roster)
    current = bind(state, refs=refs)
    assert [claim["quote"] for claim in current["grounding"]["claims"]] == [fact, roster]
    first = coordinates(current)
    assert [r["table"] for r in first["correspondence"]["value"]] == ["X1", "X2"]
    swapped = bind(state, refs=list(reversed(refs)))
    assert first == coordinates(swapped) and not differences(current, swapped)
    state["proposal"]["fact"], state["proposal"]["roster"] = state["proposal"]["roster"], state["proposal"]["fact"]
    with pytest.raises(agent.Repair, match="来源绑定"):
        bind(state, refs=refs)


@pytest.mark.parametrize("text", [
    "X1 是实报明细。X2 是实报明细的镜像。",
    "X1 记录实际交付。X2 从 X1 复制生成应报清单。",
    "X1 记录实际交付。X2 是实报的汇总清单。",
    "X1 记录实际交付。X2 只用于抽样核对。",
    "X1 为实际记录。X2 的独立性待核。",
    "X1 为实际明细。X2 的应报清单是一项假设。",
    "X1 是实报明细。旧版 X2 是独立应报名册。",
    "X1 是实报明细。X2 是其他指标的应报登记表。",
    "X1 是实报明细。X2 记载管理员。",
    "X1 是实报明细。X2 列数与明细相同。",
    "X1 为实收。X2 为独立应报清单。X2 实际来自 X1 的镜像。",
])
def test_shape_cannot_supply_independence_or_an_unassigned_control(text):
    state = study(text)
    role = text.split("。")[0]
    pending = text[len(role)+1:]
    proposal = bind(state, refs=pair(state, fact=role, roster=None), pending=[pending])
    assert not learn_registration.eligible_offer(proposal, proposal["mandate"])
    assert proposal["proposal"]["unresolved"] == [pending]
    assert {ref["slot"] for ref in proposal["grounding"]["claims"]} == {"fact"}
    assert coordinates(proposal)["roster"]["value"]["table"] == "X2"
    assert not role_check(text, [("shape", "catalog", True, pending)],
                          [span(text, pending)], demanded="independence")["proofs"][0]["evidence"]


@pytest.mark.parametrize("change", ["version", "source", "projection", "copied"])
def test_positive_document_does_not_cancel_projection_or_snapshot_conflicts(change):
    state = study(ACTIVE)
    original = bind(state)
    assert not learn_registration.eligible_offer(original, original["mandate"])
    roster = state["tables"]["X2"]
    if change == "version":
        roster["snapshot_id"] = "other"
    if change == "source":
        roster["source_id"] = "elsewhere"
    if change == "projection":
        state["tables"]["X1"]["columns"].pop("serial")
    if change == "copied":
        state["materials"] += "X2 是由 X1 复制出的派生表。"
    if change == "projection":
        with pytest.raises(agent.Repair, match="映射"):
            bind(state)
        return
    changed = bind(state, pending=["重新核实副本归属"] if change == "copied" else [])
    assert changed["mandate"]["version"] != original["mandate"]["version"]
    assert not learn_registration.eligible_offer(changed, changed["mandate"])
    assert changed["inventory"]["version"] != original["inventory"]["version"]


@pytest.mark.parametrize("relation,expected", [
    ("biz 对应 stamp。code 对应 person。serial 对应 trip。", True),
    ("biz、code、serial 依次对应 stamp、person、trip。", True),
    ("业务日 biz 对应 stamp。业务键 code 对应 person。业务键 serial 对应 trip。", True),
    ("业务日 biz 对应 stamp。业务键 code 对应 trip。业务键 serial 对应 person。", False),
    ("biz 与 stamp 是联合键。code 与 person 是联合键。serial 与 trip 是联合键。", False),
    ("假设 biz 对应 stamp。code 对应 person。serial 对应 trip。", False),
    ("biz 对应 stamp。code 对应 person。serial 对应 trip。code 对应 trip。", False),
])
def test_alias_joins_require_an_ordered_independent_mapping(relation, expected):
    state = study(ACTIVE + relation)
    state["tables"]["X2"]["columns"] = dict(stamp="DATE", person="TEXT", trip="TEXT")
    state["proposal"]["roster"].update(day="stamp", keys=["person", "trip"])
    current = bind(state, pending=[] if expected else [relation])
    items = coordinates(current)
    assert (not current["proposal"]["unresolved"]) is expected
    assert [items[f"roster.keys[{i}]"]["value"] for i in range(2)] == ["person", "trip"]
    assert items["roster.day"]["value"] == "stamp"
    assert audit(state["materials"], (span(state["materials"], relation), relation))["partial"]
    # In both versions data can refute a bad mapping; it cannot establish business authority.
    def index(names, row):
        cols = {name: predicates.domain("TEXT", "identity") for name in names}
        return learning_checks._index([dict(row=row)], names, cols)

    left = index(["code", "serial"], dict(code="A", serial="B"))
    row = dict(person="A", trip="B")
    good = index(["person", "trip"], row)
    wrong = index(["trip", "person"], row)
    assert learning_checks._correspondence(left, good, True)["one_to_one"] == "no_counterexample"
    assert learning_checks._correspondence(left, wrong, True)["one_to_one"] == "counterexample"
    state["proposal"]["roster"]["keys"].reverse()
    switched = bind(state, pending=[] if expected else [relation])
    assert {d["path"] for d in differences(current, switched)} == {"roster"} | (set() if expected else {"unresolved"})
    assert coordinates(switched)["correspondence"] != items["correspondence"]


GRAIN = "业务日 biz。联合身份 code 与 serial。"


@pytest.mark.parametrize("change", ["none", "same_table_name", "unfixed", "wrong_grain", "no_fact", "no_grain"])
def test_independent_uploaded_sources_require_their_own_roles_pins_and_grain(change):
    state = study(ACTIVE + GRAIN)
    x, y = state["tables"].values()
    y.update(source_id="external", snapshot_id="other")
    if change == "same_table_name":
        y["table"] = x["table"]
    elif change == "unfixed":
        y["snapshot_id"] = None
    elif change == "wrong_grain":
        for side in ("fact", "roster"):
            state["proposal"][side]["keys"] = ["code"]
    elif change == "no_fact":
        state["materials"] = "X2 为独立应报清单。" + GRAIN
    elif change == "no_grain":
        state["materials"] = ACTIVE
    refs = pair(state) if change != "no_fact" else pair(state, fact=None, roster="X2 为独立应报清单")
    pending = [change] if change in ("no_fact", "no_grain", "wrong_grain") else []
    draft = bind(state, refs=refs, pending=pending)
    assert learn_registration.eligible_offer(draft, draft["mandate"]) is (change in ("none", "same_table_name"))
    assert coordinates(draft)["fact"]["value"]["keys"] == state["proposal"]["fact"]["keys"]
    assert set(draft["tables"]) == {"X1", "X2"}
    assert not learn_registration.confirmed(draft)


def test_only_an_explicit_pair_entitles_a_formal_claim_after_a_provisional_trial():
    for text, missing in [("X2 为独立应报清单。", True), (ACTIVE, False)]:
        state = study(text + GRAIN)
        refs = pair(state, fact=None, roster="X2 为独立应报清单") if missing else pair(state)
        sample = bind(state, refs=refs, pending=["缺实际来源"] if missing else [])
        assert len(sample["grounding"]["claims"]) == (1 if missing else 2)
        assert not learn_registration.eligible_offer(sample, sample["mandate"])
        split = deepcopy(state)
        split["tables"]["X2"].update(source_id="independent", snapshot_id="separate")
        repinned = bind(split, refs=refs, pending=sample["proposal"]["unresolved"])
        assert learn_registration.eligible_offer(repinned, repinned["mandate"]) is not missing
        assert learn_registration.coverage(repinned) is None


ADD = ("2037-11-18", "add", "W8", "北区")
REMOVE = ("2037-11-18", "remove", "E6", "南区")


@pytest.mark.parametrize("claim,valid", [
    (Example("本批新增 W8 北区，移除 E6 南区，是否反映？", [ADD, REMOVE]), True),
    (Example("本批新增 北区 W8，移除 E6 南区，是否反映？", [(*ADD[:2], "北区", "W8"), REMOVE]), False),
    (Example("上批新增 W8 北区，是否反映？", [("2037-11-17", *ADD[1:])]), False),
    (Example("本批新增 W8 北区，新增 W8 北区，是否反映？", [ADD, ADD]), False),
    (Example("本批 2037-11-18 已新增 W8 北区？", [ADD]), True),
    (Example("本批新增 W8 南区，是否反映？", [(*ADD[:3], "南区")]), False),
])
def test_notice_question_cannot_switch_component_order_operation_or_batch(claim, valid):
    notice = "已签署清单调整，新增 2037-11-18 W8 北区，移除同日 E6 南区。"

    def coordinate(item):
        day, action, code, area = item
        return dict(period=day, purpose=action, atom=digest([code, area]))

    # A question may address a proper subset. It cannot use one operation as two.
    bound = []
    for candidate, expected in zip(claim.expression, [ADD, REMOVE]):
        check = role_check(notice, [("notice", "literal", True, notice)], [span(notice, notice)],
                           demanded="literal", positions=coordinate(expected), candidate=coordinate(candidate))
        bound.append(check["proofs"][0]["state"] == "proven")
    assert all(bound) is valid
    assert audit(str(claim), (span(str(claim), str(claim)), str(claim)))["registry"] is None


@pytest.mark.parametrize("alias", [True, False])
@pytest.mark.parametrize("change", ["none", "other_owner", "unknown_assignment", "other_grain", "no_independence",
                                    "inactive_measure", "derived", "unassigned", "duplicate"])
def test_uploaded_relations_require_joint_proof_of_named_purpose_measure_and_grain(alias, change):
    # Two new domains. Hold schemas fixed except for the physical ambiguity control.
    base = "X1 是灌溉表。" if alias else "X1 为分拣记录。"
    rule = "业务日 biz 和渠号 code 逐日唯一。合计供水量 mass。"
    roster = "X2 为独立调度表，stamp 和 canal 对应业务日和渠号，列明应报对象。"
    if not alias:
        rule = "双方按 biz 日与 code 对应。每日每个 code 应有一条记录。按独立清单核对。对 mass 求和。"
        roster = "X2 为分开编制的应有键清单。"
    if change == "unknown_assignment":
        roster = roster.replace("对应", "记录")
        rule = rule.replace("对应", "记录")
    if change == "no_independence":
        roster, rule = roster.replace("独立", ""), rule.replace("独立", "")
    if change == "inactive_measure":
        rule = rule.replace("合计", "旧版合计").replace("对 mass", "旧版对 mass")
    if change == "derived":
        roster += "X2 由 X1 复制生成。"
    if change == "unassigned":
        base = ""
    state = study(base + roster + rule)
    cols = dict(stamp="DATE", canal="TEXT") if alias else dict(biz="DATE", code="TEXT")
    if change == "duplicate":
        cols.update(mass="INTEGER")
    state["tables"]["X2"].update(columns=cols, source_id="register", snapshot_id="roster-freeze")
    prop = state["proposal"]
    prop["fact"]["keys"] = ["serial" if change == "other_grain" else "code"]
    prop["roster"].update(day="stamp" if alias else "biz", keys=["canal" if alias else "code"])
    prop["variants"][0]["left"].update(op="sum", field="mass")
    if change == "other_owner":
        prop["fact"], prop["roster"] = prop["roster"], prop["fact"]
    refs = pair(state, fact=base or None, roster=roster)
    refs.append(dict(kind="measure", slot="left", field="mass", op="sum", table="X1", quote="mass"))
    if change == "other_owner":
        with pytest.raises(agent.Repair):
            bind(state, refs=refs, quote=rule)
        return
    # A typed grain declaration survives even if both projected key columns have
    # the same physical type. Reject the foreign column on the original side.
    refs.append(dict(kind="identity", slot="identity", field="code", table="X1", quote="code"))
    if change == "other_grain":
        with pytest.raises(agent.Repair, match="身份"):
            bind(state, refs=refs, quote=rule)
        return
    why = {
        "none": [], "unassigned": ["未标明实报角色"], "unknown_assignment": ["键序不明"],
        "inactive_measure": ["度量版本不明"], "derived": ["核实是否由事实生成"],
        "no_independence": ["需核实独立性"], "duplicate": ["同名度量的归属不明"],
    }[change]
    ctx = bind(state, refs=refs, quote=rule, pending=why)
    items = coordinates(ctx)
    assert items["left"]["value"] == {"op": "sum", "field": "mass"}
    assert items["roster.keys[0]"]["value"] == ("canal" if alias else "code")
    assert items["fact.keys[0]"]["value"] == "code"
    assert learn_registration.eligible_offer(ctx, ctx["mandate"]) is (change == "none")
    assert learn_registration.coverage(ctx) is None
    other = deepcopy(state)
    other["proposal"]["variants"][0]["left"].update(op="count", field=None)
    with pytest.raises(agent.Repair, match="分量"):
        bind(other, refs=refs, quote=rule)
