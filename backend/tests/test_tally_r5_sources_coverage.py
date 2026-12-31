"""Run the real compiler, business-day indexing, qualification and reduction on local rows."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period, digest
from app.tally.host import learn_registration, trials
from app.tally.tsm.knowledge import Proposal
from tests.tally_source_controls import audit, span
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
    return dict(materials="逐日计数。Q 为实际记录。R 为独立应报名册。" + text, proposal=Proposal.model_validate(proposal).wire(),
                tables=tables, object="s12", zone="UTC")


def qualified(state, codes, period=WINDOW):
    d = compile_rule(SimpleNamespace(id="unit", revision=1, state=state), 0, "test")
    rows = [dict(index=i, query_id="projection", row={"dt": period.start.isoformat(),
            **dict(zip(state["proposal"]["fact"]["keys"], code))}) for i, code in enumerate(codes)]
    result, witness = trials._result(d, {"base": rows, "expected": deepcopy(rows)}, period)
    assert result["proof"]["complete"] is True and result["value"] == str(len(codes))
    assert len(witness) == len(codes)
    return result, witness


class Roster(str):
    """Preserve the old case and its pytest identity. Supply structure separately
    from prose. A partial list never becomes an authoritative full roster."""

    def __new__(cls, text, *rows, window=WINDOW, partial=False):
        item = str.__new__(cls, text)
        item.rows, item.window, item.partial = rows, window, partial
        return item

    def keys(self):
        return [(self.window.start.isoformat(), *row) for row in self.rows]


LATER = Period(start=NEXT, end="2038-04-16")
LONG = Period(start=DAY, end="2038-04-16")
PAIR = (("M7", "北"), ("M9", "南"))


def observed_compare(state, expected, result, witness, period=WINDOW):
    # Pure comparison only. The left-hand reference has no registration.
    assert learn_registration.coverage(state) is None
    baseline = dict(id="unsigned-observation", members=digest(sorted(expected)), period=period.wire())
    checked, retained = learn_registration.compare_external(baseline, WINDOW.wire(), result, witness)
    assert retained == witness and checked["value"] == result["value"]
    assert "external" not in result["proof"]
    return checked


def test_two_balanced_inputs_alone_cannot_establish_the_named_set():
    state = data("2038-04-14 应报名单为 P7、P9。")
    a, left = qualified(state, [("P7",), ("P9",)])
    b, right = qualified(state, [("P7",), ("P5",)])
    assert a["value"] == b["value"] and a["proof"]["keys"] != b["proof"]["keys"]
    assert (DAY, "P9") in left and (DAY, "P9") not in right
    assert not observed_compare(state, left, b, right)["proof"]["external"]["complete"]


@pytest.mark.parametrize("notice,codes,valid", [
    (Roster("2038-04-14 应报名单为 P7、P9。", ("P7",), ("P9",)), ["P7", "P9"], True),
    (Roster("2038-04-14 应报名单为 P7、P9。", ("P7",), ("P9",)), ["P9", "P7"], True),
    (Roster("2038-04-14 应报名单为 P7、P9。", ("P7",), ("P9",)), ["P7", "P5"], False),
    (Roster("2038-04-14 应报名单为 P7、P9。", ("P7",), ("P9",)), ["P7"], False),
    (Roster("本批每日应报 2 个成员。"), ["P7"], False),
    (Roster("逐日应报成员为 K4、K6。", ("K4",), ("K6",)), ["K4", "K6"], True),
    (Roster("逐日应报成员为 K4、K6。", ("K4",), ("K6",)), ["K4", "K8"], False),
    (Roster("2038-04-14 应报须包含 G7。", ("G7",), partial=True), ["G7", "G8"], True),
    (Roster("2038-04-14 应报须包含 G7。", ("G7",), partial=True), ["G77", "G8"], False),
    (Roster("2038-04-15 应报须包含 G7。", ("G7",), window=LATER, partial=True), ["G7"], False),
    (Roster("2038-04-14 至 2038-04-14 每日应报成员为 G7、G8。", ("G7",), ("G8",)), ["G7", "G8"], True),
    (Roster("2038-04-14 至 2038-04-15 每日应报成员为 G7、G8。", ("G7",), ("G8",), window=LONG), ["G7", "G8"], False),
])
def test_external_member_evidence_is_checked_before_eligibility(notice, codes, valid):
    state = data(notice)
    result, witness = qualified(state, [(code,) for code in codes])
    if not notice.rows:  # expected count of two; neither a list nor a signed control
        assert len(witness) != 2 and not valid and learn_registration.coverage(state) is None
        return
    checked = observed_compare(state, notice.keys(), result, witness, notice.window)
    if notice.partial:
        assert set(notice.keys()).issubset(witness) is valid
        assert not checked["proof"]["external"]["complete"]
    else:
        assert checked["proof"]["external"]["complete"] is valid


@pytest.mark.parametrize("material", ["", "旧版每日应报 9 个成员。", "当前样本中应报名单为 A1、A2。",
                                      "假设应报成员为 R2、R3。"])
def test_absent_or_out_of_force_obligation_cannot_override_a_trial(material):
    state = data(material)
    result, domain = qualified(state, [("A1",)])
    assert learn_registration.coverage(state) is None
    assert learn_registration.compare_external(None, WINDOW.wire(), result, domain) == (result, domain)
    assert "external" not in result["proof"]


def test_obligation_identity_changes_only_for_relevant_evidence():
    state = data("逐日应报成员为 D1、D3。")
    key = trials._key(state, WINDOW.wire(), "local")
    before, members = qualified(state, [("D1",), ("D3",)])
    state["materials"] += "补充说明，单位为项。"
    assert trials._key(state, WINDOW.wire(), "local") == key
    state["materials"] = state["materials"].replace("D3", "D5")
    # Text edits alone cannot change the rule, nor can they assert a coverage basis.
    assert trials._key(state, WINDOW.wire(), "local") == key
    assert learn_registration.coverage(state) is None
    changed, different = qualified(state, [("D1",), ("D5",)])
    assert before["proof"]["keys"] != changed["proof"]["keys"]
    assert not observed_compare(state, members, changed, different)["proof"]["external"]["complete"]


@pytest.mark.parametrize("text", [
    "实际记录来自 Q，应报清单为 R。", "独立应报名册是 registry。", "应报成员是否为 D1 待核？",
    "应报清单是独立的。", "应报清单包含字段 member 和 dt。",
    "本批样本应报成员为 D1、D2。", "上期签发的应报调整，新增 2038-04-14 D1。",
])
def test_a_source_identifier_or_a_non_current_notice_is_not_a_member(text):
    state = data(text)
    assert learn_registration.coverage(state) is None
    assert audit(state["materials"], (span(state["materials"], text), text))["partial"]
    assert "coverage" not in trials._key(state, WINDOW.wire(), "local")


@pytest.mark.parametrize("statement,valid", [
    (Roster("每日应报成员为 (M7, 北)、(M9, 南)。", *PAIR), True),
    (Roster("每日应报成员为 (M7, 南)、(M9, 北)。", ("M7", "南"), ("M9", "北")), False),
    (Roster("每日应报成员为 M7、M9。", ("M7",), ("M9",)), False),
    (Roster("每日应报成员为 M7 北、M9 南。", *PAIR), True),
    (Roster("每日应报成员为 “M7” 北、'M9' 南。", *PAIR), True),
    (Roster("每日应报成员为 (M7, 北)、(M7, 北)。", PAIR[0], PAIR[0]), False),
    (Roster("清单调整已签发，撤去 2038-04-14 M7 南，补入同日 M7 北。", *PAIR), True),
    (Roster("清单调整已签发，撤去 2038-04-14 M7 北，补入同日 M7 南。", ("M7", "南"), PAIR[1]), False),
    (Roster("已签发清单调整，新增 2038-04-14 M9 北。", *PAIR, ("M9", "北")), False),
    (Roster("本批共观察一天。已签署的清单调整，首日新增 M9 南。", *PAIR), True),
    (Roster("本批共观察两天。已签署的清单调整，首日新增 M9 南。", *PAIR, window=LONG), False),
    (Roster("已签署的清单调整，首日新增 M9 南。", *PAIR, window=None), False),
])
def test_joint_obligations_are_checked_in_order_even_without_a_pending_question(statement, valid):
    state = data(statement, keys=("member", "section"))
    result, domain = qualified(state, PAIR)
    if statement.window is None:
        assert not valid and learn_registration.coverage(state) is None
        assert learn_registration.compare_external(None, None, result, domain) == (result, domain)
        return
    checked = observed_compare(state, statement.keys(), result, domain, statement.window)
    assert checked["proof"]["external"]["complete"] is valid


def test_only_an_intact_pair_witness_can_be_reused_and_upstream_failure_is_preserved():
    state = data("每日应报成员为 M7、M9。")
    result, domain = qualified(state, [("M7",), ("M9",)])
    assert observed_compare(state, domain, result, domain)["proof"]["external"]["complete"]
    original = trials._key(state, WINDOW.wire(), "local")
    state["proposal"]["roster"]["keys"] = ["section"]
    assert trials._key(state, WINDOW.wire(), "local") != original
    assert learn_registration.coverage(state) is None
    previous = dict(issue=dict(code="null_identity"))
    assert learn_registration.compare_external(None, None, previous, None) == (previous, None)
    assert not observed_compare(state, domain, result, domain, LATER)["proof"]["external"]["complete"]
    for damaged in ({(DAY, "M7"): {}}, {member: {} for member in domain}):
        assert not observed_compare(state, domain, result, damaged)["proof"]["external"]["complete"]
