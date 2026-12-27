"""Run two-sided reductions before applying the external set and assignment checks."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.tally.contracts import Period
from app.tally.host import learn_evidence as evidence, learn_obligations, learn_verification as checks, trials
from app.tally.host.learn_sources import Sources
from app.tally.tsm.graph import compile_rule
from tests.test_tally_r7_evidence import study


WINDOW = Period(start="2026-02-03", end="2026-02-04")


def scenario(text, *, nursery=False):
    book, prop = study(nursery=nursery, extra=text)
    return dict(materials=book.text, tables=book.tables, proposal=prop, object="synthetic", zone="UTC")


def counted(state, members):
    task = SimpleNamespace(id="local", revision=1, state=state)
    definition = compile_rule(task, 0, "synthetic")
    raw = {}
    for side, role in (("base", "fact"), ("expected", "roster")):
        link = state["proposal"][role]
        raw[side] = [dict(query_id=side, index=i, row={link["day"]: WINDOW.start.isoformat(),
                     **dict(zip(link["keys"], row, strict=True))}) for i, row in enumerate(members)]
    result, witness = trials._result(definition, raw, WINDOW)
    assert result["value"] == str(len(members)) and result["proof"]["complete"]
    assert result["proof"]["expected"] == result["proof"]["observed"] == len(witness)
    return result, witness


def compare(state, members):
    return evidence.check_coverage(evidence.coverage_basis(state), WINDOW.wire(), *counted(state, members))


@pytest.mark.parametrize("nursery", [False, True])
def test_a_retrieval_chunk_cannot_end_the_business_list(nursery):
    members = [(f"B{i:03d}", f"L{i:03d}") if nursery else (f"T{i:03d}",) for i in range(150)]
    values = "、".join("(" + ", ".join(row) + ")" if nursery else row[0] for row in members)
    clause = "每日应报成员为 " + values
    state = scenario(clause + "。", nursery=nursery)
    book = Sources(state)
    [basis] = evidence.coverage_basis(state)
    assert book.read(basis["ref"]) == clause
    assert [tuple(m) for m in basis["members"]] == members
    assert compare(state, members)[0]["proof"]["external"]["complete"]
    changed = members[:-1] + [tuple("changed" for _ in members[-1])]
    assert compare(state, changed)[1] is None


@pytest.mark.parametrize("prefix", [
    "每日应报成员为", "每日应报须包含", "应报清单已签发：2026-02-03 新增",
])
def test_a_broken_continuation_keeps_its_own_location_and_does_not_shrink_the_set(prefix):
    clause = prefix + " (A1, B2)，(C3, )"
    state = scenario(clause + "。", nursery=True)
    [basis] = evidence.coverage_basis(state)
    assert basis["kind"] == "unresolved"
    assert Sources(state).read(basis["ref"]).endswith("(C3, )")
    result, witness = compare(state, [("A1", "B2")])
    assert witness is None and result["issue"]["proof"]["external"]["errors"][0]["reason"] == "unresolved"


def test_a_quantity_does_not_erase_the_member_payload_or_add_an_unrelated_one():
    state = scenario("每日应报 2 个成员 T1、T2。")
    assert compare(state, [("T1",), ("T2",)])[1]
    assert compare(state, [("T1",), ("Z9",)])[1] is None
    state = scenario("每日应报 2 个成员。W7 每日应报成员为 Z9。")
    state["tables"]["W7"] = dict(state["tables"]["M3"], table="other")
    assert compare(state, [("T1",), ("Z9",)])[1]


def test_an_unrelated_table_does_not_inherit_a_signed_action():
    state = scenario("N5 应报清单已签发：2026-02-03 新增 T1，W7 2026-02-03 新增 Z9。")
    state["tables"]["W7"] = dict(state["tables"]["M3"], table="other")
    [basis] = evidence.coverage_basis(state)
    assert basis["members"] == [["T1"]]
    assert compare(state, [("T1",)])[1]


def test_balanced_keys_do_not_authorize_a_different_membership_receipt():
    state = scenario("每日应报成员为 T1、T2。")
    result, witness = counted(state, [("T1",), ("T2",)])
    basis = evidence.coverage_basis(state)
    verified, _ = evidence.check_coverage(basis, WINDOW.wire(), result, witness)
    altered = deepcopy(witness)
    altered[next(iter(altered))]["scope"] = False
    failed, members = evidence.check_coverage(basis, WINDOW.wire(), verified, altered)
    assert members is None and failed["issue"]["proof"]["external"]["errors"] == [{"reason": "witness"}]


def test_containment_and_signed_exclusion_are_independent_of_exact_cardinality():
    state = scenario("每日应报须包含 T1。每日应报2个成员。应报清单已签发：2026-02-03 撤下 Z9。")
    items = learn_obligations.verify(Sources(state), state["proposal"], [])
    assert [i["check"] for i in items if "check" in i] == ["contains", "count", "excludes"]
    assert compare(state, [("T1",), ("T2",)])[1]
    for bad in ([("T1",)], [("T1",), ("Z9",)], [("T2",), ("T3",)]):
        assert compare(state, bad)[1] is None


def test_only_columns_outside_the_pair_create_no_check():
    state = scenario("remote_code 必填。")
    state["tables"]["W7"] = dict(table="spare", columns={"remote_code": "TEXT"})
    assert not checks.obligations(state)


def assignment(swap=False):
    state = scenario("双方按 aux 分组。")
    state["proposal"]["axes"] = {"aux": "区域"}
    rules = checks.obligations(state)
    assert [r["kind"] for r in rules] == ["same"]
    definition = compile_rule(SimpleNamespace(id="local", revision=1, state=state), 0, "synthetic")
    raw = {}
    for side in ("base", "expected"):
        raw[side] = [dict(query_id=side, index=i, row=dict(gate_day=WINDOW.start.isoformat(),
                     ticket=f"T{i}", aux=str(1-i if swap and side == "expected" else i))) for i in range(2)]
    raw["expected"].reverse()
    result, members = trials._result(definition, raw, WINDOW)
    assert result["proof"]["complete"]
    verified, _ = checks.verify(state, rules, definition, raw, WINDOW, result, members)
    return state, verified


def test_assignment_is_measured_on_the_corresponding_member():
    _, result = assignment(swap=True)
    assert result["issue"]["proof"]["checks"]["errors"][0]["reason"] == "assignment"


@pytest.mark.parametrize("fault", ["snapshot", "receipt", "membership", "ref"])
def test_assignment_receipts_are_bound_to_the_specific_read(fault):
    state, result = assignment()
    proof = result["proof"]
    assert checks.supports(state, proof, WINDOW.wire())
    if fault == "snapshot":
        state["tables"]["N5"]["snapshot_id"] = "changed"
    elif fault == "receipt":
        proof["checks"]["checked"][0] = "changed"
    elif fault == "membership":
        proof["membership"] = "changed"
    else:
        proof["checks"]["refs"] = []
    assert not checks.supports(state, proof, WINDOW.wire())
