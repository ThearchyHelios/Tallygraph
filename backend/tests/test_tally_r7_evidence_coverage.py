"""Membership, correspondence and window checks on measured synthetic trials."""
from copy import deepcopy

import pytest

from app.tally.contracts import Period, digest
from app.tally.host import active_learning, learn_consequences, learn_eligibility, learning, trials
from app.tally.tsm.graph import compile_rule
from tests.m6_evidence import coordinates, damaged, rejected, run
from tests.m6_interviews import interview, predicate, wire  # noqa: F401
from tests.test_tally_r5_flow import distribution, profile
from tests.test_tally_r7_evidence import DAY, study, uploads


WINDOW = Period(start="2026-02-03", end="2026-02-04")


async def measured(flow, clause, members, *, nursery=False, right=None, spare=None, tools=(), pending=False):
    text, plan = study(nursery=nursery, extra=clause)
    plan["grounding"]["claims"].append(dict(kind="requirement", slot="scope", quote=clause,
                                              start=text.index(clause)))
    if pending:
        plan["issues"] = [dict(kind="material", slot="roster", quote=clause)]
    groups = uploads(plan, members=members, right_members=right, spare=spare)
    saved = await run(flow, text, plan, groups=groups, tools=tools)
    assert saved.state["trial"]["feedback"]["period"] == WINDOW.wire()
    assert saved.state["grounding"]["claims"][-1]["quote"] == clause
    coordinates(saved, clause)
    if right is None:
        result, = saved.results
        assert result["value"] == str(len(members)) and result["proof"]["complete"]
        assert result["proof"]["expected"] == result["proof"]["observed"] == len(members)
        assert result["proof"]["keys"] == digest(sorted((DAY, *m) for m in members))
        assert "external" not in result["proof"]
    return saved


@pytest.mark.parametrize("nursery", [False, True])
async def test_a_retrieval_chunk_cannot_end_the_business_list(interview, nursery):
    members = [(f"B{i:03d}", f"L{i:03d}") if nursery else (f"T{i:03d}",) for i in range(150)]
    values = "、".join("(" + ", ".join(row) + ")" if nursery else row[0] for row in members)
    clause = "每日应报成员为 " + values
    text, plan = study(nursery=nursery, extra=clause + "。")
    # Place a real 1900-character retrieval boundary inside both lists.
    prefix = "背景。" * 525
    for c in plan["grounding"]["claims"]:
        if "start" in c:
            c["start"] += len(prefix)
    plan["grounding"]["claims"].append(dict(kind="requirement", slot="scope", quote=clause))
    saved = await run(interview, prefix + text, plan, groups=uploads(plan, members=members))
    coordinates(saved, clause)
    with active_learning.without_hints():
        book = active_learning.Materials(saved.state)
        first = await book.retrieve()
        end = first["未读起点"]
        second = await book.retrieve(offset=end)
    start = saved.state["materials"].index(clause)
    assert start < end < start + len(clause)
    combined = first["段落"][0][1] + second["段落"][0][1]
    assert combined == saved.state["materials"] and combined[start:start+len(clause)] == clause
    assert saved.results[0]["value"] == "150"
    assert saved.results[0]["proof"]["keys"] == digest([(DAY, *m) for m in members])
    changed = members[:-1] + [tuple("changed" for _ in members[-1])]
    # Equal row counts cannot hide the last missing and substituted identity.
    shifted = await run(interview, prefix + text, plan, groups=uploads(plan, members=changed, right_members=members))
    issue = shifted.results[0]["issue"]
    assert issue["code"] == "population_gap"
    assert issue["examples"]["missing"] == [[DAY, *members[-1]]]
    assert issue["examples"]["extra"] == [[DAY, *changed[-1]]]
    together = await run(interview, prefix + text, plan, groups=uploads(plan, members=changed))
    assert together.results[0]["value"] == "150"
    assert together.results[0]["proof"]["keys"] != saved.results[0]["proof"]["keys"]


@pytest.mark.parametrize("prefix", [
    "每日应报成员为", "每日应报须包含", "应报清单已签发：2026-02-03 新增",
])
async def test_a_broken_continuation_keeps_its_own_location_and_does_not_shrink_the_set(interview, prefix):
    clause = prefix + " (A1, B2)，(C3, )"
    saved = await measured(interview, clause + "。", [("A1", "B2")], nursery=True, pending=True)
    inputs, citation = coordinates(saved, clause)
    assert citation["value"].endswith("(C3, )")
    assert saved.state["notices"][0]["quote"] == clause + "。"
    assert any(g["reason"] == "unverified_notice" for g in saved.state["inquiry"]["gaps"])
    rejected(inputs, citation, "wrong_value", value=prefix + " (A1, B2)")


async def test_a_quantity_does_not_erase_the_member_payload_or_add_an_unrelated_one(interview):
    text = "每日应报 2 个成员 T1、T2。"
    members = [("T1",), ("T2",)]
    initial = await measured(interview, text, members)
    substituted = await measured(interview, text, [("T1",), ("Z9",)], right=members)
    examples = substituted.results[0]["issue"]["examples"]
    assert examples["missing"] == [[DAY, "T2"]] and examples["extra"] == [[DAY, "Z9"]]
    spare = ("other", ["gate_day", "ticket"], [(DAY, "Z9")])
    other = await measured(interview, "每日应报 2 个成员。W7 每日应报成员为 Z9。", [("T1",), ("Z9",)], spare=spare)
    assert other.results[0]["proof"]["keys"] != initial.results[0]["proof"]["keys"]
    assert other.state["tables"]["T3"]["table"] == "other"


async def test_an_unrelated_table_does_not_inherit_a_signed_action(interview):
    notice = "N5 应报清单已签发：2026-02-03 新增 T1，W7 2026-02-03 新增 Z9。"
    spare = ("other", ["gate_day", "ticket"], [(DAY, "Z9")])
    saved = await measured(interview, notice, [("T1",)], spare=spare,
                           tools=[profile("T2", "ticket"), profile("T3", "ticket")])
    roster, unrelated = saved.view["probes"]
    assert roster["summary"]["ticket"]["common"] == [["T1", 1]]
    assert unrelated["summary"]["ticket"]["common"] == [["Z9", 1]]
    assert saved.state["proposal"]["roster"]["table"] == "T2"
    assert saved.results[0]["proof"]["expected"] == 1


async def test_balanced_keys_do_not_authorize_a_different_membership_receipt(interview):
    members = [("T1",), ("T2",)]
    saved = await measured(interview, "每日应报成员为 T1、T2。", members)
    async with interview.sessions() as session:
        row = await learning.study(session, interview.actor, saved.view["id"])
        definition = compile_rule(row, 0, "synthetic")
    raw = {tag: [dict(query_id=tag, index=i, row=dict(gate_day=DAY, ticket=m[0]))
                 for i, m in enumerate(members)] for tag in ("base", "expected")}
    result, witness = trials._result(definition, raw, WINDOW)
    assert result["proof"]["membership"] == saved.results[0]["proof"]["membership"]
    assert learn_consequences.effects([result], [witness], WINDOW)["complete"] == [True]
    altered = deepcopy(witness)
    altered[next(iter(altered))]["scope"] = False
    assert learn_consequences.effects([result], [altered], WINDOW)["complete"] == [False]


async def test_containment_and_signed_exclusion_are_independent_of_exact_cardinality(interview):
    text = "每日应报须包含 T1。每日应报2个成员。应报清单已签发：2026-02-03 撤下 Z9。"
    probe = distribution("T2", ["ticket"], where=predicate("ticket", "eq", "T1"),
                         against=predicate("ticket", "eq", "Z9"))
    for members, expected in (([("T1",), ("T2",)], (1, 2, 0)), ([("T1",)], (1, 1, 0)),
                              ([("T1",), ("Z9",)], (1, 2, 1)), ([("T2",), ("T3",)], (0, 2, 0))):
        saved = await measured(interview, text, members, tools=[probe])
        contrast = saved.view["probes"][0]["summary"]["contrast"]
        assert (contrast["where_only"], saved.results[0]["proof"]["expected"], contrast["against_only"]) == expected
        assert contrast["both"] == contrast["unknown"] == 0


async def test_only_columns_outside_the_pair_create_no_check(interview):
    text = "remote_code 必填。"
    spare = ("spare", ["remote_code"], [(None,)])
    saved = await measured(interview, text, [("T1",), ("T2",)], spare=spare, tools=[profile("T3", "remote_code")])
    assert saved.view["probes"][0]["summary"]["remote_code"]["nulls"] == 1
    receipt, = saved.state["trial"]["receipts"]
    assert {branch for branch, _ in receipt["layout"].values()} == {"base", "expected"}
    assert all("remote_code" not in mapping for _, mapping in receipt["layout"].values())


async def assignment(flow, swap=False):
    text, plan = study(extra="双方按 aux 分组。")
    plan["axes"] = {"aux": "区域"}
    plan["grounding"]["claims"].append(dict(kind="axis", table="T1", slot="axes.aux", field="aux", quote="双方按 aux 分组。"))
    groups = uploads(plan, members=[("T0",), ("T1",)], right_aux=["1", "0"] if swap else ["0", "1"])
    tools = [dict(tool="check_correspondence", args=dict(table="T1", day="gate_day", keys=keys,
                  other_table="T2", other_day="gate_day", other_keys=keys)) for keys in (["ticket"], ["ticket", "aux"])]
    saved = await run(flow, text, plan, groups=groups, tools=tools)
    assert saved.results[0]["proof"]["complete"] and saved.results[0]["value"] == "2"
    assert saved.state["trial"]["feedback"]["period"] == WINDOW.wire()
    keys, axes = [p["summary"] for p in saved.view["probes"]]
    assert keys["matched"] == 2 and keys["one_to_one"] == "no_counterexample"
    return saved, axes


async def test_assignment_is_measured_on_the_corresponding_member(interview):
    _, result = await assignment(interview, swap=True)
    assert result["one_to_one"] == "counterexample" and result["matched"] == 0
    assert result["left_examples"] == [[DAY, "T0", "0"], [DAY, "T1", "1"]]
    assert result["right_examples"] == [[DAY, "T0", "1"], [DAY, "T1", "0"]]


@pytest.mark.parametrize("fault", ["snapshot", "receipt", "membership", "ref"])
async def test_assignment_receipts_are_bound_to_the_specific_read(interview, fault):
    saved, axes = await assignment(interview)
    assert axes["matched"] == 2 and axes["one_to_one"] == "no_counterexample"
    assert learn_eligibility.receipts_match(saved.state["trial"])

    def alter(state):
        if fault == "snapshot":
            state["tables"]["T2"]["snapshot_id"] = "changed"
        elif fault == "receipt":
            state["trial"]["receipts"][0]["content"] = "changed"
        elif fault == "membership":
            state["trial"]["feedback"]["results"][0]["proof"]["membership"] = "changed"
        else:
            state["grounding"]["claims"].pop()

    damaged(saved, alter)
    damaged(saved, lambda state: state["trial"]["feedback"]["period"].update(end="2026-02-05"))
