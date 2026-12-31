"""Explicit source roles, ordered identities and physical coordinates."""
from copy import deepcopy

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, learn_inventory
from tests.m6_evidence import coordinates, damaged, endpoints, identity, invalid, rejected, run, source
from tests.m6_interviews import interview, wire  # noqa: F401


FACT = "D4 是实际明细"
CONTROL = "H9 是独立应报清单"
DAY = "2036-01-10"
ROWS = [(DAY, "A", "1"), (DAY, "A", "2"), (DAY, "B", "1")]


async def scenario(flow, mode="split", *, version=1, joint=False, extra="", broad=False, competing=False):
    if mode == "joined":
        title, day, keys = "冷链交接", "handover", ["case_no", "leg"]
        line = f"{FACT}且{CONTROL}且双方采用业务日 {day} 和业务键 {keys[0]}、{keys[1]}。"
    else:
        title, day, keys = "排练场次", "show_day", ["stage_no", "session_no"]
        line = f"{FACT}。{CONTROL}。双方采用业务日 {day}。两表采用联合身份 {keys[0]}、{keys[1]}。"
    text = "旧版资料仅供参考。" + line + extra + title + "计数。"
    columns = [day, *keys]
    first = ("lines", columns, ROWS)
    second = ("plan" if mode == "joined" else "lines", columns, ROWS[::-1])
    if mode == "joined":
        groups, labels = [[first, second]], ()
    else:
        groups = [[first], [second], [("lines", columns, ROWS[:2])]]
        labels = ("实际端", "H9", "D4" if competing else "明细" if mode == "shadow" else "旁册")
    claims = [source("fact", "T1", ("旧版资料仅供参考。" if broad else "") + FACT),
              source("roster", "T2", CONTROL)]
    for table in ("T1", "T2"):
        claims.extend(identity(table, name, name, day=name == day, start=text.index(name)) for name in columns)
    if joint:
        start = text.index(FACT)
        end = text.index(keys[-1]) + len(keys[-1])
        claims = [dict(c, quote=text[start:end], start=start) for c in claims]
    plan = endpoints(title, day, keys, claims=claims if version else ())
    if extra:
        plan["issues"] = [dict(kind="material", slot="roster", quote=extra)]
    saved = await run(flow, text, plan, groups=groups, labels=labels)
    proof = saved.results[0]["proof"]
    assert proof["complete"] and saved.results[0]["value"] == "3"
    assert proof["expected"] == proof["observed"] == 3 and proof["keys"] == digest(sorted(ROWS))
    assert len(saved.state["trial"]["receipts"]) == (1 if mode == "joined" else 2)
    assert saved.options[0]["execution"]["fact"] == dict(table="T1", day=day, keys=keys)
    assert saved.options[0]["execution"]["roster"] == dict(table="T2", day=day, keys=keys)
    if mode != "joined":
        assert saved.state["tables"]["T3"]["source_id"] not in saved.state["trial"]["vector"]
    return saved


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
@pytest.mark.parametrize("version", [0, 1])
async def test_explicit_role_heads_and_shared_grain(interview, mode, version):
    saved = await scenario(interview, mode, version=version)
    plain = {k: v for k, v in interview.plan.items() if k != "grounding"}
    with active_learning.without_hints():
        assert active_learning.candidate(saved.state, plain)["proposal"] == saved.state["proposal"]
    if version:
        claims = saved.state["grounding"]["claims"]
        assert [(c["slot"], c["table"]) for c in claims[:2]] == [("fact", "T1"), ("roster", "T2")]
        assert [(c["field"], c["start"]) for c in claims[2:5]] == [
            (c["field"], c["start"]) for c in claims[5:]]
        for c in claims:
            coordinates(saved, c["quote"], c.get("start"))
    else:
        assert not saved.state.get("grounding")


async def test_broad_quote_tests_only_the_identified_active_endpoint(interview):
    saved = await scenario(interview, broad=True)
    quote = saved.state["grounding"]["claims"][0]["quote"]
    assert quote == "旧版资料仅供参考。" + FACT
    inputs, ref = coordinates(saved, quote)
    for bad in ("旧版资料仅供参考", "D4", CONTROL):
        rejected(inputs, ref, "wrong_value", value=bad)
        damaged(saved, lambda state: state["grounding"]["claims"][0].update(quote=bad))


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
async def test_anchored_endpoint_never_supplies_a_missing_or_opposed_role(interview, mode):
    saved = await scenario(interview, mode)
    text, original = saved.state["materials"], interview.plan
    for extra in ("H9 是 D4 的副本。", "H9 不是独立应报清单。", "D4 是独立应报清单。"):
        changed = text.replace(original["name"]+"计数。", extra + original["name"]+"计数。")
        plan = dict(original, issues=[dict(kind="material", slot="roster", quote=extra)])
        disputed = await run(interview, changed, plan)
        assert disputed.state["notices"][0]["quote"] == extra
        assert any(g["reason"] == "unverified_notice" for g in disputed.state["inquiry"]["gaps"])
        assert disputed.results == saved.results
    reverse = deepcopy(original)
    for side in ("fact", "roster"):
        reverse[side]["keys"].reverse()
    ordered = await run(interview, text, reverse)
    assert ordered.results[0]["proof"]["keys"] != saved.results[0]["proof"]["keys"]
    assert ordered.results[0]["proof"]["keys"] == digest(sorted((d, b, a) for d, a, b in ROWS))
    invalid(saved, dict(original, fact=original["roster"], roster=original["fact"]), message="来源绑定")
    mismatch = deepcopy(original)
    mismatch["grounding"]["claims"][0]["table"] = "T2"
    invalid(saved, mismatch, message="来源绑定")
    unpinned = deepcopy(saved.state)
    unpinned["tables"]["T2"]["snapshot_id"] = None
    with pytest.raises(Refusal) as changed:
        learn_inventory.audit(saved.view["id"], unpinned)
    assert changed.value.code == "coverage_drift"


async def test_competing_explicit_registries_remain_ambiguous(interview):
    saved = await scenario(interview, competing=True, extra="X6 是独立应报清单。")
    assert saved.state["tables"]["T3"]["name"] == "D4"
    assert saved.state["notices"][0]["quote"] == "X6 是独立应报清单。"
    assert any(g["reason"] == "unverified_notice" for g in saved.state["inquiry"]["gaps"])
    wrong = deepcopy(interview.plan)
    wrong["roster"]["table"] = "T3"
    invalid(saved, wrong, message="来源绑定")
    for claim in wrong["grounding"]["claims"]:
        if claim["table"] == "T2":
            claim["table"] = "T3"
            if claim["kind"] == "source":
                claim["quote"] = "X6 是独立应报清单。"
    replacement = await run(interview, saved.state["materials"], wrong)
    assert replacement.results[0]["issue"]["code"] == "population_gap"
    assert replacement.results[0]["issue"]["examples"]["extra"] == [[DAY, "B", "1"]]


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
async def test_a_single_range_covers_distinct_subjects_without_granting_another_role(interview, mode):
    saved = await scenario(interview, mode, joint=True)
    claims = interview.plan["grounding"]["claims"]
    assert len({(c["start"], c["quote"]) for c in claims}) == 1
    assert {c["table"] for c in claims} == {"T1", "T2"}
    coordinates(saved, claims[0]["quote"], claims[0]["start"])
    positions = [coordinates(saved, quote)[1]["position"] for quote in (FACT, CONTROL)]
    assert positions[0]["end"] < positions[1]["start"]
    for wrong in (dict(claims[0], table="T2"), dict(claims[1], table="T1"), dict(claims[2], slot="identity")):
        invalid(saved, dict(interview.plan, grounding=dict(version=1, claims=[wrong])))


@pytest.mark.parametrize("mode", ["split", "joined", "shadow"])
async def test_shared_range_cannot_invent_independence_or_override_a_denial(interview, mode):
    saved = await scenario(interview, mode, joint=True)
    text, plan = saved.state["materials"], deepcopy(interview.plan)
    for changed in (text.replace("独立", ""), text + "D4 不是实际明细。"):
        joint = [dict(c, quote=changed, start=0) for c in plan["grounding"]["claims"]]
        disputed = await run(interview, changed, dict(plan, grounding=dict(version=1, claims=joint),
                                                    unresolved=["来源独立性与角色待核"]))
        assert disputed.results == saved.results
        assert any(g["reason"] == "unverified_issue" for g in disputed.state["inquiry"]["gaps"])
        inputs, reference = coordinates(disputed, changed)
        assert reference["version"] != digest(text)
        rejected(inputs, reference, "source_changed", version=digest(text))
