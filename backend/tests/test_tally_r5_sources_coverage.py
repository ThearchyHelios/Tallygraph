"""Run the real compiler, business-day indexing, qualification and reduction on local rows."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period, digest
from app.tally.host import learn_evidence as evidence
from app.tally.host import trials
from app.tally.tsm.graph import compile_rule


DAY = "2038-04-14"
NEXT = "2038-04-15"
WINDOW = Period(start=DAY, end=NEXT)


def data(text, keys=("member",)):
    columns = dict(dt="DATE", member="TEXT", section="TEXT")
    tables = {k: dict(table=t, name=t, source_id="paper", snapshot_id="s1", columns=columns)
              for k, t in [("Q", "return_log"), ("R", "registry")]}
    rel = dict(day="dt", keys=list(keys))
    proposal = dict(name="工作量", unit="项", fact=dict(table="Q", **rel), roster=dict(table="R", **rel),
                    variants=[dict(meaning="核对独立登记", left=dict(op="count"), quote="逐日计数")], axes={})
    return dict(materials="逐日计数。Q 为实际记录。R 为独立应报名册。" + text, proposal=proposal,
                tables=tables, object="s12", zone="UTC")


def qualified(state, codes, period=WINDOW):
    d = compile_rule(SimpleNamespace(id="unit", revision=1, state=state), 0, "test")
    rows = [dict(index=i, query_id="projection", row={"dt": period.start.isoformat(),
            **dict(zip(state["proposal"]["fact"]["keys"], code))}) for i, code in enumerate(codes)]
    result, witness = trials._result(d, {"base": rows, "expected": deepcopy(rows)}, period)
    assert result["proof"]["complete"] is True and result["value"] == str(len(codes))
    assert len(witness) == len(codes)
    return result, witness


def test_two_balanced_inputs_alone_cannot_establish_the_named_set():
    state = data("2038-04-14 应报名单为 P7、P9。")
    a, left = qualified(state, [("P7",), ("P9",)])
    b, right = qualified(state, [("P7",), ("P5",)])
    assert a["value"] == b["value"] and a["proof"]["keys"] != b["proof"]["keys"]
    assert (DAY, "P9") in left and (DAY, "P9") not in right


@pytest.mark.parametrize("notice,codes,valid", [
    ("2038-04-14 应报名单为 P7、P9。", ["P7", "P9"], True),
    ("2038-04-14 应报名单为 P7、P9。", ["P9", "P7"], True),
    ("2038-04-14 应报名单为 P7、P9。", ["P7", "P5"], False),
    ("2038-04-14 应报名单为 P7、P9。", ["P7"], False),
    ("本批每日应报 2 个成员。", ["P7"], False),
    ("逐日应报成员为 K4、K6。", ["K4", "K6"], True),
    ("逐日应报成员为 K4、K6。", ["K4", "K8"], False),
    ("2038-04-14 应报须包含 G7。", ["G7", "G8"], True),
    ("2038-04-14 应报须包含 G7。", ["G77", "G8"], False),
    ("2038-04-15 应报须包含 G7。", ["G7"], False),
    ("2038-04-14 至 2038-04-14 每日应报成员为 G7、G8。", ["G7", "G8"], True),
    ("2038-04-14 至 2038-04-15 每日应报成员为 G7、G8。", ["G7", "G8"], False),
])
def test_external_member_evidence_is_checked_before_eligibility(notice, codes, valid):
    state = data(notice)
    result, witness = qualified(state, [(code,) for code in codes])
    basis = evidence.coverage_basis(state)
    assert basis
    checked, domain = evidence.check_coverage(basis, WINDOW.wire(), result, witness)
    if valid:
        assert checked["value"] == result["value"] and domain == witness
        assert checked["proof"]["external"]["complete"] is True
    else:
        assert domain is None and checked["issue"]["code"] == "population_gap"
        assert checked["issue"]["proof"]["external"]["complete"] is False


@pytest.mark.parametrize("material", ["", "旧版每日应报 9 个成员。", "当前样本中应报名单为 A1、A2。",
                                      "假设应报成员为 R2、R3。"])
def test_absent_or_out_of_force_obligation_cannot_override_a_trial(material):
    state = data(material)
    result, domain = qualified(state, [("A1",)])
    assert not evidence.coverage_basis(state)
    assert evidence.check_coverage([], WINDOW.wire(), result, domain) == (result, domain)


def test_obligation_identity_changes_only_for_relevant_evidence():
    state = data("逐日应报成员为 D1、D3。")
    def signature():
        return digest(evidence.coverage_basis(state))

    basis = signature()
    state["materials"] += "补充说明，单位为项。"
    assert signature() == basis
    state["materials"] = state["materials"].replace("D3", "D5")
    assert signature() != basis


@pytest.mark.parametrize("text", [
    "实际记录来自 Q，应报清单为 R。", "独立应报名册是 registry。", "应报成员是否为 D1 待核？",
    "应报清单是独立的。", "应报清单包含字段 member 和 dt。",
    "本批样本应报成员为 D1、D2。", "上期签发的应报调整，新增 2038-04-14 D1。",
])
def test_a_source_identifier_or_a_non_current_notice_is_not_a_member(text):
    assert not evidence.coverage_basis(data(text))


@pytest.mark.parametrize("statement,valid", [
    ("每日应报成员为 (M7, 北)、(M9, 南)。", True),
    ("每日应报成员为 (M7, 南)、(M9, 北)。", False),
    ("每日应报成员为 M7、M9。", False),
    ("每日应报成员为 M7 北、M9 南。", True),
    ("每日应报成员为 “M7” 北、'M9' 南。", True),
    ("每日应报成员为 (M7, 北)、(M7, 北)。", False),
    ("清单调整已签发，撤去 2038-04-14 M7 南，补入同日 M7 北。", True),
    ("清单调整已签发，撤去 2038-04-14 M7 北，补入同日 M7 南。", False),
    ("已签发清单调整，新增 2038-04-14 M9 北。", False),
    ("本批共观察一天。已签署的清单调整，首日新增 M9 南。", True),
    ("本批共观察两天。已签署的清单调整，首日新增 M9 南。", False),
    ("已签署的清单调整，首日新增 M9 南。", False),
])
def test_joint_obligations_are_checked_in_order_even_without_a_pending_question(statement, valid):
    state = data(statement, keys=("member", "section"))
    result, domain = qualified(state, [("M7", "北"), ("M9", "南")])
    basis = evidence.coverage_basis(state)
    assert basis
    checked, joint = evidence.check_coverage(basis, WINDOW.wire(), result, domain)
    assert bool(joint) == valid, checked
    if not valid:
        assert checked["issue"]["proof"]["external"]["errors"]


def test_only_an_intact_pair_witness_can_be_reused_and_upstream_failure_is_preserved():
    state = data("每日应报成员为 M7、M9。")
    result, domain = qualified(state, [("M7",), ("M9",)])
    basis = evidence.coverage_basis(state)
    checked, joint = evidence.check_coverage(basis, WINDOW.wire(), result, domain)
    assert joint and checked["proof"]["external"]["complete"]
    state["proposal"]["roster"]["keys"] = ["section"]
    other = evidence.coverage_basis(state)
    assert digest(other) != digest(basis)
    previous = dict(issue=dict(code="null_identity"))
    assert evidence.check_coverage(basis, None, previous, None) == (previous, None)
    for obligations, window, members in [
        (basis, dict(start=NEXT, end="2038-04-16"), domain), (other, WINDOW.wire(), domain),
        (basis, WINDOW.wire(), {(DAY, "M7"): {}}),
    ]:
        unproven, missing = evidence.check_coverage(obligations, window, checked, members)
        assert not missing and unproven["issue"]["proof"]["external"]["errors"][0]["reason"] == "witness"
