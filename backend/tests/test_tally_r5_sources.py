"""Pair and identity controls with the exact same physical schemas."""
from copy import deepcopy

import pytest

from app.tally.host import learn_evidence as evidence
from app.tally.host.learn_review import anchors
from app.tally.host.learn_sources import Sources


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


def bind(state):
    book = Sources(state)
    return evidence.source_binding(book, state["proposal"], lambda p: not p.background and not p.choice,
                                   needs=anchors(book))


ACTIVE = "X1 是本次实报明细。X2 是独立应报登记表。"


@pytest.mark.parametrize("other", [
    "上批 X3 是独立应报清单。", "当前抽样观察 X3 作为应报清单。",
    "假设 X3 是独立应报清单。", "旧版 X3 是独立应报清单。", "X3 是另一份独立应报清单。",
])
def test_competing_role_must_have_applicable_authority(other):
    state = study(ACTIVE + other)
    state["tables"]["X3"] = asset("confounder")
    error, proof = bind(state)
    if other.startswith("X3"):
        assert error and not proof
    else:
        assert not error
        assert all("X3" not in Sources(state).read(p) for p in proof["references"])
    state["proposal"]["roster"]["table"] = "X3"
    assert bind(state)[0]


@pytest.mark.parametrize("text", [
    ACTIVE, "X2 为独立应报名册，X1 为实收记录。", "旧版 X2 仅供参考，现行 X2 是独立应报登记表。X1 是实际记录。",
])
def test_positive_role_evidence_is_local_and_order_independent(text):
    state = study(text)
    error, proof = bind(state)
    assert not error and proof["pair"] == evidence.identity(state["proposal"])
    refs = [Sources(state).read(p) for p in proof["references"]]
    assert any("X1" in s for s in refs) and any("X2" in s and "旧版" not in s for s in refs)
    state["proposal"]["fact"], state["proposal"]["roster"] = state["proposal"]["roster"], state["proposal"]["fact"]
    assert bind(state)[0]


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
    error, detail = bind(state)
    assert error and not detail


@pytest.mark.parametrize("change", ["version", "source", "projection", "copied"])
def test_positive_document_does_not_cancel_projection_or_snapshot_conflicts(change):
    state = study(ACTIVE)
    assert not bind(state)[0]
    roster = state["tables"]["X2"]
    if change == "version":
        roster["snapshot_id"] = "other"
    if change == "source":
        roster["source_id"] = "elsewhere"
    if change == "projection":
        state["tables"]["X1"]["columns"].pop("serial")
    if change == "copied":
        state["materials"] += "X2 是由 X1 复制出的派生表。"
    assert bind(state)[0]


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
    error, proof = bind(state)
    assert (not error) is expected, error
    if expected:
        assert any("对应" in Sources(state).read(p) for p in proof["references"])
        state["proposal"]["roster"]["keys"].reverse()
        assert bind(state)[0]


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
    book = Sources(state)
    assert not list(evidence.control_hypotheses(book, state["proposal"]["fact"], lambda part: True))
    error, proof = bind(state)
    if change in ("none", "same_table_name"):
        assert not error and not proof["pending"]
        assert set(proof["sources"]) == {"X1", "X2"}
        assert {item["role"] for item in proof["roles"]} == {"fact", "roster"}
        assert proof["control_projection"] == ["biz", "code", "serial"]
    else:
        assert error and not proof


def test_only_an_explicit_pair_entitles_a_formal_claim_after_a_provisional_trial():
    from types import SimpleNamespace

    from app.tally.host.learn_claim_evidence import project_evidence
    from app.tally.host.learn_knowledge import Knowledge
    from app.tally.host.learn_review import Review

    for text, missing in [("X2 为独立应报清单。", True), (ACTIVE, False)]:
        state = dict(study(text + GRAIN), object="supply")
        book = Sources(state)
        memory = Knowledge(state, SimpleNamespace(uid="local", actor="user", revision=1, incoming={}), book)
        review = Review(book, memory)
        gap, relation = bind(state)
        assert not gap and bool(relation["pending"]) == missing
        memory.ledger["relation"] = relation
        project_evidence(memory, state, review)
        assert any(g["kind"] == "relation" for g in review.gaps) == missing


@pytest.mark.parametrize("claim,valid", [
    ("本批新增 W8 北区，移除 E6 南区，是否反映？", True),
    ("本批新增 北区 W8，移除 E6 南区，是否反映？", False),
    ("上批新增 W8 北区，是否反映？", False),
    ("本批新增 W8 北区，新增 W8 北区，是否反映？", False),
    ("本批 2037-11-18 已新增 W8 北区？", True),
    ("本批新增 W8 南区，是否反映？", False),
])
def test_notice_question_cannot_switch_component_order_operation_or_batch(claim, valid):
    from app.tally.host import active_learning as host

    notice = "已签署清单调整，新增 2037-11-18 W8 北区，移除同日 E6 南区。"
    observations = [dict(key=["2037-11-18", "W8", "北区"], present=True),
                    dict(key=["2037-11-18", "E6", "南区"], present=False)]
    assert evidence.matches_notice(claim, notice, observations, host._MOVES, host._DAY_INDEX,
                                   host._NEGATED_ACTION) is valid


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
    book = Sources(state)
    error, proof = bind(state)
    if change == "none":
        assert not error and not proof["pending"], (error, proof)
        assert evidence.source_roles(book, lambda p: True)[:2] == ({"X1"}, {"X2"})
        assert not evidence.coverage_basis(state)
        assert any("对应" in book.read(p) for p in proof["references"])
    else:
        assert error and not proof
