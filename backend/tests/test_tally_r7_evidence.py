"""Two-sided evidence from pinned synthetic tables and versioned original ranges."""
from copy import deepcopy

import pytest

from app.tally.contracts import digest
from app.tally.host import active_learning
from tests.m6_evidence import coordinates, damaged, endpoints, identity, invalid, rejected, run, source
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.m6_studies import supplement


ROLES = "M3 是实际明细。N5 是独立应报清单。"
DAY = "2026-02-03"


def study(*, nursery=False, roles=ROLES, grain=None, extra="", alias=False, separate=False, one_side=False):
    title, day, keys = (("苗圃盘点", "check_day", ["bed", "lot"]) if nursery
                        else ("场馆验票", "gate_day", ["ticket"]))
    right = ["bed", "batch"] if alias else keys
    if grain is None:
        grain = f"双方采用业务日 {day} 和业务键 {'、'.join(keys)}。"
    text = roles + grain + extra + title + "计数。"
    if alias:
        text += "N5 batch 对应 M3 lot。"
    claims = []
    if roles:
        claims.append(source("fact", "T1", "M3 是实际明细"))
        role = next(s for s in ("N5 是独立应报清单", "N5 是应报清单", "N5 是应报名册") if s in roles)
        claims.append(source("roster", "T2", role))
    for table, alias_name, names in (("T1", "M3", keys), ("T2", "N5", right)):
        if one_side and table == "T2":
            continue
        date_text = f"{alias_name} 业务日 {day}" if separate else day
        claims.append(identity(table, day, date_text, day=True, start=text.index(date_text)))
        for name in names:
            anchor = f"{alias_name} 联合身份 bed、lot" if separate else name
            claims.append(identity(table, name, anchor, start=text.index(anchor)))
    return text, endpoints(title, day, keys, right=right, claims=claims)


def uploads(plan, *, members=None, right_members=None, left_aux=None, right_aux=None, split=None, spare=None):
    a, b = plan["fact"], plan["roster"]
    nursery = len(a["keys"]) == 2
    if members is None:
        members = [("A1", "B2"), ("A2", "B2")] if nursery else [("T1",), ("T2",)]
    if right_members is None:
        right_members = members

    def table(name, link, ids, aux):
        values = aux if aux is not None else [str(i) for i in range(len(ids))]
        rows = [(DAY, *m, v) for m, v in zip(ids, values, strict=True)]
        return name, [link["day"], *link["keys"], "aux"], rows

    first = table("events", a, members, left_aux)
    right = table("register", b, right_members, right_aux)
    second = (*right[:2], right[2][::-1])
    if spare:
        return [[first, second, spare]]
    return [[first], [second]] if (nursery if split is None else split) else [[first, second]]


def without_roster(plan):
    changed = deepcopy(plan)
    changed["roster"] = None
    claims = changed["grounding"]["claims"]
    changed["grounding"]["claims"] = [c for c in claims if c.get("table") != "T2"]
    return changed


def counted(rev, value="2"):
    result, = rev.results
    assert result["proof"]["complete"] and result["value"] == value
    assert result["proof"]["observed"] == result["proof"]["expected"] == 2
    assert "external" not in result["proof"]
    return result["proof"]


@pytest.mark.parametrize("nursery", [False, True])
async def test_joint_grain_covers_two_endpoints_with_one_original(interview, nursery):
    text, plan = study(nursery=nursery)
    saved = await run(interview, text, plan, groups=uploads(plan))
    counted(saved)
    key = plan["fact"]["keys"][-1]
    entries = [c for c in saved.state["grounding"]["claims"] if c.get("field") == key]
    assert {c["table"] for c in entries} == {"T1", "T2"}
    assert len({(c["start"], c["quote"]) for c in entries}) == 1
    coordinates(saved, key, entries[0]["start"])
    assert len(saved.state["trial"]["vector"]) == 1 + nursery
    bad = identity("T2", key, key, day=True)
    invalid(saved, dict(plan, grounding=dict(version=1, claims=[bad])), message="身份及日期")


async def test_one_bad_endpoint_does_not_erase_the_other_premises(interview):
    text, plan = study(nursery=True, grain="M3 业务日 check_day。M3 联合身份 bed、lot。",
                       extra="每日应报成员为 (A1, B2)。", one_side=True)
    plan["grounding"]["claims"].append(dict(kind="requirement", slot="scope", quote="每日应报成员为 (A1, B2)"))
    plan["issues"] = [dict(kind="material", slot="identity", quote="N5 是独立应报清单", question="N5 日期和身份未核对")]
    saved = await run(interview, text, plan, groups=uploads(plan))
    claims = saved.state["grounding"]["claims"]
    assert {c["kind"] for c in claims} == {"source", "identity", "requirement"}
    assert {c["table"] for c in claims if c["kind"] == "identity"} == {"T1"}
    assert any(g["reason"] == "unverified_notice" for g in saved.state["inquiry"]["gaps"])
    for c in claims:
        coordinates(saved, c["quote"], c.get("start"))
    missing = identity("T2", "bed", "N5 联合身份 bed、lot")
    invalid(saved, dict(plan, grounding=dict(version=1, claims=[missing])), message="原文")
    counted(saved)


async def test_current_occurrences_supplied_by_host_are_not_replaced_by_a_second_parse(interview):
    text, plan = study(extra="业务键 aux。")
    plan["issues"] = [dict(kind="material", slot="identity", quote="业务键 aux。")]
    saved = await run(interview, text, plan, groups=uploads(plan))
    counted(saved)
    assert saved.state["notices"][0]["quote"] == "业务键 aux。"
    assert all("aux" not in saved.state["proposal"][side]["keys"] for side in ("fact", "roster"))
    for missing in (identity("T1", "aux", "aux"), identity("T1", "ticket", "ticket", start=text.index("aux"))):
        invalid(saved, dict(plan, grounding=dict(version=1, claims=[missing])))
    assert active_learning.candidate(saved.state, plan)["grounding"] == saved.state["grounding"]


async def test_separate_declarations_can_account_for_identical_cross_upload_roles(interview):
    grain = "M3 业务日 check_day。N5 业务日 check_day。M3 联合身份 bed、lot。N5 联合身份 bed、lot。"
    text, plan = study(nursery=True, grain=grain, separate=True)
    saved = await run(interview, text, plan, groups=uploads(plan))
    counted(saved)
    a, b = [c for c in saved.state["grounding"]["claims"] if c.get("field") == "lot"]
    assert a["table"] == "T1" and b["table"] == "T2" and a["start"] != b["start"]
    inputs, ref = coordinates(saved, b["quote"], b["start"])
    rejected(inputs, ref, "wrong_value", value=a["quote"])
    invalid(saved, dict(plan, grounding=dict(version=1, claims=[dict(b, start=a["start"])])))
    for extra in ("N5 lot 不对应 M3 lot。", "旧版 N5 lot 不对应 M3 lot。"):
        more = dict(aside=[dict(quote=extra, reason="历史说明")]) if extra.startswith("旧版") else dict(
            issues=[dict(kind="material", slot="identity", quote=extra)])
        changed = await run(interview, text + extra, dict(plan, **more))
        assert bool(changed.state["notices"]) == ("issues" in more)
        assert changed.results == saved.results


async def test_joint_references_do_not_prove_independent_generation(interview):
    for roles, extra in (("M3 是实际明细。N5 是应报清单。", ""), (ROLES, "N5 是 M3 的副本。"),
                         (ROLES, "旧版 N5 是 M3 的副本。")):
        text, plan = study(roles=roles, extra=extra)
        if extra.startswith("旧版"):
            plan["aside"] = [dict(quote=extra, reason="旧版资料")]
        else:
            plan["issues"] = [dict(kind="material", slot="roster", quote=extra or "N5 是应报清单")]
        saved = await run(interview, text, plan, groups=uploads(plan))
        counted(saved)
        assert bool(saved.state["notices"]) == ("issues" in plan)
        assert bool(saved.state["suggestions"]["aside"]) == ("aside" in plan)


async def test_relation_output_uses_the_same_filtered_source_and_only_commits_on_success(interview):
    text, plan = study(nursery=True)
    saved = await run(interview, text, plan, groups=uploads(plan))
    counted(saved)
    before = deepcopy(saved.state)
    for bad in (source("roster", "T2", "N5 已确认身份"), identity("T1", "lot", "bed", start=text.index("lot"))):
        invalid(saved, dict(plan, grounding=dict(version=1, claims=[bad])), message="原文")
        assert saved.state == before
    controls = without_roster(plan)
    invalid(saved, dict(plan, roster=None), message="来源绑定")
    limited = text.replace("N5 是独立应报清单。", "")
    for claim in controls["grounding"]["claims"]:
        if "start" in claim:
            claim["start"] = limited.index(claim["quote"])
    one_sided = await run(interview, limited, controls)
    assert not one_sided.state["proposal"]["roster"] and not one_sided.state.get("trial")
    assert not one_sided.view["progress"]["verification"]["trial_basis"]


async def test_only_a_current_counterexample_can_authorize_an_optional_key_for_both_paths(interview):
    text, plan = study(extra="可考虑 aux 共同标识。")
    groups = uploads(plan, members=[("T1",), ("T1",)])
    tools = [dict(tool="check_identity", args=dict(table=tag, keys=["ticket"], day="gate_day"))
             for tag in ("T1", "T2")]
    before = await run(interview, text, plan, groups=groups, tools=tools)
    assert before.results[0]["issue"]["code"] == "population_gap"
    for probe in before.view["probes"]:
        assert probe["summary"]["uniqueness"] == "counterexample"
        assert probe["summary"]["duplicate_examples"] == [[DAY, "T1"]]
    amended = deepcopy(plan)
    for side in ("fact", "roster"):
        amended[side]["keys"].append("aux")
        amended["grounding"]["claims"].append(identity(amended[side]["table"], "aux", "aux"))
    current = await supplement(interview, before, "核对重复键的两个分项。", plan=amended, kind="fact")
    assert counted(current)["keys"] == digest([(DAY, "T1", "0"), (DAY, "T1", "1")])
    assert current.state["trial"]["receipts"] != before.state["trial"]["receipts"]
    assert current.state["trial"]["rule"] != before.state["trial"]["rule"]
    damaged(current, lambda state: state.update(trial=before.state["trial"]))


@pytest.mark.parametrize("edge, child, side", [
    ("M3 是 N5 的副本。", "M3", "fact"),
    ("N5 的镜像是 M3。", "M3", "fact"),
    ("N5 是 M3 的副本。", "N5", "roster"),
])
async def test_identify_the_dependent_endpoint_before_or_after_its_designation(interview, edge, child, side):
    for roles in (ROLES + edge, edge + ROLES):
        text, plan = study(roles=roles)
        plan["issues"] = [dict(kind="material", slot=side, quote=edge[:-1])]
        saved = await run(interview, text, plan, groups=uploads(plan))
        counted(saved)
        notice, = saved.state["notices"]
        assert notice["slot"] == side and notice["quote"] == edge[:-1]
        coordinates(saved, edge[:-1], text.index(edge))
        tag = {"M3": "T1", "N5": "T2"}[child]
        assert saved.state["proposal"][side]["table"] == tag
        wrong = source("roster" if side == "fact" else "fact", tag, edge[:-1])
        invalid(saved, dict(plan, grounding=dict(version=1, claims=[wrong])), message="来源绑定")


async def test_a_declared_key_order_cannot_be_rewritten_on_both_sides(interview):
    text, plan = study(nursery=True)
    saved = await run(interview, text, plan, groups=uploads(plan))
    reverse = deepcopy(plan)
    for role in ("fact", "roster"):
        reverse[role]["keys"].reverse()
    changed = await run(interview, text, reverse)
    assert counted(saved)["keys"] == digest([(DAY, "A1", "B2"), (DAY, "A2", "B2")])
    assert counted(changed)["keys"] == digest([(DAY, "B2", "A1"), (DAY, "B2", "A2")])
    assert changed.state["trial"]["rule"] != saved.state["trial"]["rule"]
    damaged(saved, lambda state: state.update(proposal=changed.state["proposal"]))


async def test_an_extra_link_does_not_extend_a_declared_identity(interview):
    text, plan = study(extra="M3 aux 对应 N5 aux。")
    saved = await run(interview, text, plan, groups=uploads(plan, right_aux=["0", "X"]))
    counted(saved)
    extended = deepcopy(plan)
    for role in ("fact", "roster"):
        extended[role]["keys"].append("aux")
    changed = await run(interview, text, extended)
    issue = changed.results[0]["issue"]
    assert issue["code"] == "population_gap"
    assert issue["examples"]["missing"] == [[DAY, "T2", "X"]]
    assert issue["examples"]["extra"] == [[DAY, "T2", "1"]]


@pytest.mark.parametrize("alias", [False, True])
async def test_cross_upload_recovery_with_separate_day_and_identity_proofs(interview, alias):
    text, plan = study(nursery=True, alias=alias)
    groups = uploads(plan)
    partial, limited = study(nursery=True, grain="M3 业务日 check_day。M3 联合身份 bed、lot。", one_side=True)
    omitted = await run(interview, partial, without_roster(limited), groups=groups)
    assert not omitted.state.get("trial")
    full = await run(interview, text, plan)
    counted(full)
    assert len(full.state["trial"]["vector"]) == 2
    ids = [c for c in full.state["grounding"]["claims"] if c["kind"] == "identity" and c["table"] == "T2"]
    assert [c["field"] for c in ids] == ["check_day", "bed", "batch" if alias else "lot"]
    for c in ids:
        coordinates(full, c["quote"], c["start"])
    if alias:
        wrong = identity("T2", "lot", "lot")
        invalid(full, dict(plan, grounding=dict(version=1, claims=[wrong])), message="身份及日期")


async def test_no_independent_control_by_coincidental_catalog_labels(interview):
    for split in (True, False):
        text, plan = study(roles="", extra="第一项合计 amount。")
        plan["types"] = {"amount": "number"}
        plan["variants"][0]["left"] = dict(op="sum", field="amount")
        actual = ("actual", ["gate_day", "ticket", "amount"], [(DAY, "T1", "3"), (DAY, "T2", "5")])
        expected = ("expected", ["gate_day", "ticket"], [(DAY, "T2"), (DAY, "T1")])
        groups = [[actual], [expected]] if split else [[actual, expected]]
        prior = await run(interview, text, plan, groups=groups)
        counted(prior, "8")
        assert not any(c["kind"] == "source" for c in prior.state["grounding"]["claims"])
        documented = deepcopy(plan)
        for c in documented["grounding"]["claims"]:
            c["start"] += len(ROLES)
        documented["grounding"]["claims"] += [source("fact", "T1", "M3 是实际明细"),
                                               source("roster", "T2", "N5 是独立应报清单")]
        after = await run(interview, ROLES + text, documented)
        assert after.results == prior.results
        coordinates(after, "N5 是独立应报清单")
        assert after.state["inventory"]["version"] != prior.state["inventory"]["version"]


async def test_an_independent_origin_can_support_a_separately_named_register(interview):
    text, plan = study(roles="M3 是实际明细。N5 是应报名册。按独立清单核对。")
    anchor = "按独立清单核对"
    plan["grounding"]["claims"].append(source("roster", "T2", anchor))
    saved = await run(interview, text, plan, groups=uploads(plan))
    counted(saved)
    assert [c["quote"] for c in saved.state["grounding"]["claims"] if c["slot"] == "roster"] == [
        "N5 是应报名册", anchor]
    inputs, ref = coordinates(saved, anchor)
    rejected(inputs, ref, "wrong_value", value="核对")


async def test_independence_is_recomputable_without_occurrences_or_an_old_relation(interview):
    text, plan = study(nursery=True)
    initial = await run(interview, text, plan, groups=uploads(plan))
    counted(initial)
    anchor = "N5 是独立应报清单"
    previous = coordinates(initial, anchor)[1]
    for change in ("N5 是 M3 的副本。", "撤回 N5 的独立性声明。", "M3 是 N5 的副本。"):
        amended = dict(plan, issues=[dict(kind="material", slot="roster", quote=change)])
        changed = await run(interview, text + change, amended)
        assert changed.state["notices"][0]["quote"] == change
        inputs, current = coordinates(changed, anchor)
        rejected(inputs, current, "source_changed", version=previous["version"])
    plain = await run(interview, text, without_roster(plan))
    assert not plain.state.get("trial")
    fresh = "重新确认 N5 是独立应报清单"
    future = text + "N5 不是独立应报清单。" + fresh + "。"
    candidate = deepcopy(plan)
    candidate["grounding"]["claims"][1] = source("roster", "T2", fresh, start=future.index(fresh))
    later = await run(interview, future, candidate)
    assert later.results == initial.results and later.view["progress"]["effort"]["restored"] == 0
    wrong = deepcopy(candidate)
    wrong["grounding"]["claims"][1]["start"] = text.index(anchor)
    invalid(later, wrong, message="原文")
