"""Metered diagnostics on synthetic data. Evidence and business authorization are separate."""
from copy import deepcopy
import json

import httpx2
import pytest

from app.db.base import new_id
from app.tally.contracts import Refusal
from app.tally.host import active_learning, agent, learn_eligibility, learning, learning_events, learning_turn, trials
from app.tally.tse import reader
from tests.m6_interviews import interview, predicate, reply, wire  # noqa: F401
from tests.m6_studies import DAY, PERIOD, example, field_case, manual, supplement  # noqa: F401


def profile(table, *columns):
    return dict(tool="profile", args=dict(table=table, columns=list(columns)))


def distribution(table, columns, **conditions):
    return dict(tool="check_distribution", args=dict(table=table, columns=columns, **conditions))


def observed(rev):
    assert rev.view["resources"]["used"]["interviews"] == 0
    assert all(p["status"] == "observed" for p in rev.view["probes"])
    return [p["summary"] for p in rev.view["probes"]]


def measured(rev, *, rows=2):
    result, = rev.results
    assert result["proof"]["complete"] and result["value"] == "1"
    assert result["proof"]["observed"] == result["proof"]["expected"] == rows
    assert result["inputs"]["left"]["support"] == 1
    assert rev.view["progress"]["verification"]["trial_basis"]
    return result


async def repeated(flow, first):
    # The initial manual proof must have its own receipt. A second manual
    # request may reuse that proof, never the proposal's diagnostic receipt.
    current = await manual(flow, first, period=PERIOD)
    again = await manual(flow, current, period=PERIOD)
    assert again.results == current.results == first.results
    assert first.state["trial"]["receipts"] != current.state["trial"]["receipts"]
    assert current.state["trial"]["receipts"] == again.state["trial"]["receipts"]
    assert {r["execution_id"] for r in again.state["trial"]["receipts"]} == {current.event["action_id"]}
    assert current.view["resources"]["used"]["trials"] == again.view["resources"]["used"]["trials"] == 2
    assert again.view["resources"]["used"]["cache_hits"] == current.view["resources"]["used"]["cache_hits"] + 1
    return again


@pytest.mark.parametrize("mode", ["support", "substitute", "missing", "other_day", "background"])
async def test_external_evidence_limits_manual_and_automatic_trials(example, interview, mode, monkeypatch, request):
    from tests.m6_metering import compare_rosters, manual_pair, ready, reopen, watch

    physical = watch(monkeypatch)
    notice = {"support": f"{DAY} 应报名单为 K0、K1。", "substitute": f"{DAY} 应报名单为 K0、K2。",
              "missing": "本批每日应报 3 个成员。", "other_day": "2037-03-12 应报名单为 K0、K1。",
              "background": f"历史版本：{DAY} 应报名单为 K0、K2。"}[mode]
    terms = [predicate("stamp", "eq", "2037-03-12" if mode == "other_day" else DAY)]
    if mode != "missing":
        terms.append(dict(field="serial", op="in", values=["K0", "K2" if mode in ("substitute", "background") else "K1"]))
    scan = distribution("T2", ["stamp", "serial"], where={"all": terms})
    first = await example([("AA", "XT"), ("BB", "YT")], notice=notice, tools=[scan], background=mode == "background")
    evidence, = observed(first)
    count = {"support": 2, "substitute": 1, "missing": 2, "other_day": 0, "background": 1}[mode]
    assert evidence["matched"] == count and evidence["excluded"] == 2 - count
    assert {tuple(row) for row, n in evidence["common"] if n == 1} == {(DAY, f"K{i}") for i in range(count)}
    if mode == "missing":
        assert evidence["distinct"] == 2 < 3
    if mode == "background":
        assert first.state["suggestions"]["aside"][0]["quote"] == notice
        assert all(c["quote"] != notice for c in first.state["grounding"]["claims"])
    else:
        assert first.state["grounding"]["claims"][-1]["quote"] == notice
    result = measured(first)
    assert "external" not in result["proof"]
    await reopen(interview, first.view, physical, reads=2, hits=0, queries=2, rows=6, probes=1)
    ready(first, False)
    _, saved, again = await manual_pair(interview, first, physical, period=PERIOD, reads=3, hits=0,
                                        queries=3, rows=10, probes=1)
    assert again.view["resources"]["used"]["trials"] == saved.view["resources"]["used"]["trials"] == 2
    assert again.state["grounding"] == first.state["grounding"]
    if mode == "support":
        altered = deepcopy(first.events)
        altered[0]["payload"]["materials"] = first.state["materials"].replace("K1", "K2")
        with pytest.raises(ValueError, match="event"):
            learning_events.project(altered)
    await compare_rosters(interview, physical, request.node.callspec.params["example"], mode)


@pytest.mark.parametrize("mode", ["support", "opposite", "conflict", "missing", "partial", "unrelated", "denied"])
async def test_same_request_different_evidence_drives_next_step(example, request, mode):
    _, x, y = request.node.callspec.params["example"]
    pairs = [("AA", "AA"), ("BB", "XX")]
    if mode == "opposite":
        pairs = [("AA", "AA"), ("XX", "BB")]
    elif mode == "conflict":
        pairs = [("AA", "AA"), ("BB", "BB")]
    elif mode == "missing":
        pairs = [("AA", "AA"), ("XX", "XX")]
    elif mode == "partial":
        pairs = [("AA", "AA")] + [(f"V{i}", "XX") for i in range(10)] + [("BB", "XX")]
    elif mode == "unrelated":
        pairs[1] = ("BB", "different")
    tools = [profile("T1", x, y)]
    if mode == "partial":
        tools.append(distribution("T1", [x], where=dict(field=x, op="in", values=["AA", "BB"])))
    first = await example(pairs, mapping=True, values=mode != "denied", tools=tools)
    used = first.view["resources"]["used"]
    if mode == "denied":
        attempt, = first.view["probes"]
        assert attempt["status"] == "permission" and "summary" not in attempt and "receipts" not in attempt
        assert used["denied"] == 1 and used["probes"] == 0
        assert used["read_dispatches"] == used["trials"] == 1
        assert not first.view["progress"]["verification"]["probe_basis"]
        return
    findings, *extra = observed(first)
    assert used["probes"] == 1 + (mode == "partial")
    pairs_seen = {col: {v for v, n in findings[col]["common"] if n > 0} for col in (x, y)}
    if mode == "partial":
        assert findings[x]["distinct"] == 12 and "BB" not in pairs_seen[x]
        summary, = extra
        assert (summary["matched"], summary["excluded"], summary["unknown"]) == (2, 10, 0)
        assert summary["distinct"] == 2 and summary["common"] == [[["AA"], 1], [["BB"], 1]]
        pairs_seen[x].update(k[0] for k, n in summary["common"])
    supports = {col for col in (x, y) if {"AA", "BB"} <= pairs_seen[col]}
    assert supports == {"opposite": {y}, "conflict": {x, y}, "missing": set()}.get(mode, {x})
    assert first.state["grounding"]["claims"][-1]["kind"] == "requirement"
    assert first.state["proposal"]["variants"][0]["left"]["where"] == [[predicate(x, "eq", "AA")]]
    measured(first, rows=len(pairs))


@pytest.mark.parametrize("defect", ["hidden", "unknown", "other", "miscount", "duplicated", "unsupported"])
async def test_no_negative_from_partial_or_unrelated_distribution(interview, defect):
    # The visible three rows are low. Four high rows are excluded by the
    # original probe. A later complete read must still find all four.
    limited = distribution("T1", ["backing"], where=predicate("backing", "eq", "low"))
    all_rows = distribution("T1", ["backing"])
    first = await field_case(interview, ("滤片", "shade", "backing"),
                             [("AA", "low")] + [("BB", "low")]*2 + [("BB", "high")]*4, tools=[limited])
    summary, = observed(first)
    assert summary == dict(common=[[["low"], 3]], matched=3, excluded=4, unknown=0, distinct=1)
    original = deepcopy(summary)
    if defect == "hidden":
        summary["distinct"] = 2
    elif defect == "unknown":
        summary["unknown"] = 1
    elif defect == "other":
        summary["common"][0][0] = ["unrelated"]
    elif defect == "miscount":
        summary["matched"] += 1
    elif defect == "duplicated":
        summary.update(common=[[["low"], 1], [["low"], 2]], distinct=2)
    else:
        summary["common"][0][1] = -1
    assert summary != original
    again = await supplement(interview, first, "核对完整分布中是否另有 high。", kind="fact", tools=[limited, all_rows])
    restored, complete = observed(again)
    assert restored == original and complete["matched"] == 7 and complete["excluded"] == 0
    assert complete["common"] == [[["high"], 4], [["low"], 3]]
    assert again.view["resources"]["used"]["probes"] == 2
    assert again.view["probes"][0]["receipts"] == first.view["probes"][0]["receipts"]
    assert again.view["probes"][1]["receipts"] != first.view["probes"][0]["receipts"]


async def test_wrong_mapping_needs_specific_feedback_and_is_reverified(example, request, interview):
    _, x, y = request.node.callspec.params["example"]
    first = await example([("AA", "XX"), ("BB", "AA")], mapping=True, wrong=True, tools=[profile("T1", x, y)])
    findings, = observed(first)
    assert findings[x]["common"] == [["AA", 1], ["BB", 1]]
    assert findings[y]["common"] == [["XX", 1], ["AA", 1]]
    attempts = first.view["audit"]["steps"]
    assert [step["action"] for step in attempts].count("repair") == 2
    for issued in interview.transport.requests[2:4]:
        messages = json.loads(issued.content)["messages"]
        assert "引文声明与执行条件或分支不符" in str(messages[-1])
    assert first.view["resources"]["used"]["reads"] == 2
    assert first.state["grounding"]["claims"][4]["slot"] == f"left.{x}"
    assert first.state["proposal"]["variants"][0]["left"]["where"] == [[predicate(x, "eq", "AA")]]
    measured(first)


async def test_an_unrelated_model_profile_does_not_waive_the_host_check(example, request):
    _, x, y = request.node.callspec.params["example"]

    async def choose(request):
        incoming = json.loads(request.content)["messages"]
        menu = json.loads(incoming[-1]["content"])["menu"]
        scan, = [a for a in menu["actions"] if a["purpose"] == "observed_columns" and a["kind"] == "profile"]
        choice = dict(action_id=scan["action_id"], fingerprint=menu["fingerprint"])
        return httpx2.Response(200, json=reply(json.dumps(choice)), request=request)

    first = await example([("AA", "XX"), ("BB", "AA")], mapping=True,
                          tools=[profile("T2", "serial")], inquiry=choose)
    action, = first.state["investigations"]
    assert action["purpose"] == "observed_columns" and action["before"] != action["after"]
    assert len(first.options) == 1 and first.options[0]["execution"]["left"]["where"] == [[predicate(x, "eq", "AA")]]
    unrelated, target = observed(first)
    assert [p["table"] for p in first.view["probes"]] == ["T2", "T1"]
    assert set(unrelated) == {"serial"} and set(target) == {x, y}
    assert target[x]["common"] == [["AA", 1], ["BB", 1]]
    assert target[y]["common"] == [["XX", 1], ["AA", 1]]
    assert first.view["resources"]["used"]["probes"] == 2
    measured(first)


async def test_reused_observation_is_limited_to_the_declared_obligation(example, interview):
    first = await example([("AA", "XX"), ("BB", "AA")], notice=f"{DAY} 应报名单为 K0、K1。")
    measured(first)
    again = await repeated(interview, first)
    extended = await manual(interview, again, period={**PERIOD, "end": "2037-03-15"})
    assert extended.view["resources"]["used"]["trials"] == 3
    assert extended.results[0]["issue"]["code"] == "population_gap"
    assert extended.state["trial"]["receipts"] != again.state["trial"]["receipts"]
    prior = deepcopy(first.view)
    prior["resources"]["method"] = "old"
    assert learning_turn.prior_method(prior)
    for bad in ("source", "period", "requirement", "receipt"):
        changed = deepcopy(first.events)
        state = changed[0]["payload"]
        if bad == "source":
            state["tables"]["T1"]["source_id"] = "wrong"
        elif bad == "period":
            state["trial"]["feedback"]["period"]["end"] = "2037-03-15"
        elif bad == "requirement":
            state["grounding"]["claims"][-1]["quote"] = "different"
        else:
            state["trial"]["receipts"][0]["truncated"] = True
            assert not learn_eligibility.receipts_match(state["trial"])
        with pytest.raises(ValueError, match="event"):
            learning_events.project(changed)


@pytest.mark.parametrize("kind", ["left_first", "right_first", "incomplete", "unrelated"])
async def test_separate_authorized_profiles_cover_the_same_pinned_columns(example, interview, request, kind):
    _, x, y = request.node.callspec.params["example"]
    order = [y, x] if kind == "right_first" else [x, y]
    tools = [profile("T1", name) for name in order]
    if kind == "unrelated":
        tools.insert(0, profile("T2", "serial"))
    pairs = [("AA", "AA"), ("BB", "XX")]
    if kind == "incomplete":
        pairs = [("AA", "AA")] + [(f"V{i}", "XX") for i in range(10)] + [("BB", "XX")]
        tools.append(distribution("T1", [x], where=dict(field=x, op="in", values=["AA", "BB"])))
    first = await example(pairs, mapping=True, tools=tools)
    observed(first)
    assert first.view["resources"]["used"]["probes"] == len(tools)
    scans = [p for p in first.view["probes"] if p["table"] == "T1" and p["tool"] == "profile"]
    assert [p["args"]["columns"][0] for p in scans] == order
    table = first.state["tables"]["T1"]
    sid = table["source_id"]
    # Column projections have distinct schema hashes within the same snapshot.
    async with interview.sessions() as session:
        for name, scan in zip(order, scans, strict=True):
            link = learning.projection(table, [name])
            expected = await reader.describe_sources(session, {"T1": link}, interview.actor)
            assert scan["vector"] == expected["vector"]
    assert scans[0]["vector"][sid]["schemas"] != scans[1]["vector"][sid]["schemas"]
    assert scans[0]["vector"][sid]["snapshot"] == table["snapshot_id"]
    assert scans[0]["vector"][sid]["domain"] == table["domain"]
    summaries = {name: scan["summary"][name] for name, scan in zip(order, scans, strict=True)}
    assert "BB" not in dict(summaries[y]["common"])
    if kind == "incomplete":
        assert "BB" not in dict(summaries[x]["common"]) and summaries[x]["distinct"] == 12
        assert first.view["probes"][-1]["summary"]["common"] == [[["AA"], 1], [["BB"], 1]]
    else:
        assert dict(summaries[x]["common"]) == {"AA": 1, "BB": 1}
    measured(first, rows=len(pairs))
    # A changed return value is neither a replacement for the granted read
    # nor an input to the next scan. Replay must consult metered receipts.
    originals = deepcopy(scans)
    for key in ("snapshot", "domain"):
        damaged = deepcopy(scans[1])
        damaged["vector"][sid][key] = "other"
        assert not learn_eligibility.receipts_match(damaged)
    for key, value in (("truncated", True), ("content", "")):
        damaged = deepcopy(scans[1])
        damaged["receipts"][0][key] = value
        assert not learn_eligibility.receipts_match(damaged)
    scans[1]["vector"][sid].update(sha="other", source="other", schemas={"T2": "other"})
    scans[1]["receipts"][0]["row_count"] = 0
    scans[1]["args"]["where"] = {}
    second = await supplement(interview, first, "按原批次复核两列。", kind="fact",
                              tools=[profile("T1", field) for field in reversed(order)])
    assert second.view["probes"] == originals[::-1]
    assert second.view["resources"]["used"]["probes"] == len(tools)
    assert second.view["resources"]["used"]["cache_hits"] >= 2
    assert second.results == first.results


async def assignments(example, y, notice, assignment, *, joint, spare=False):
    # Compare full day/key pairs first. The second check includes the axis in
    # the correspondence probe only, leaving the calculation key untouched.
    pair = dict(day="stamp", other_day="stamp", table="T1", other_table="T2")
    ids = dict(tool="check_correspondence", args=dict(**pair, keys=["serial"], other_keys=["serial"]))
    if joint:
        axis = dict(tool="check_correspondence", args=dict(**pair, keys=["serial", y], other_keys=["serial", y]))
    else:
        axis = dict(tool="check_identity", args=dict(table="T1", day="stamp", keys=["serial"], dependent=y))
    first = await example([("AA", "a"), ("CC", "b")], notice=notice, assignment=assignment,
                          tools=[ids, axis], spare=spare)
    keys, group = observed(first)
    assert keys["one_to_one"] == "no_counterexample" and keys["matched"] == 2
    assert keys["left_only"] == keys["right_only"] == 0
    prop = first.state["proposal"]
    assert prop["fact"]["keys"] == prop["roster"]["keys"] == ["serial"]
    assert prop["fact"]["table"] == "T1" and prop["roster"]["table"] == "T2"
    assert prop["axes"] == {y: "组别"}
    assert len(first.state["tables"]) == 2 + spare
    claim, = [c for c in first.state["grounding"]["claims"] if c["kind"] == "axis"]
    assert (claim["field"], claim["table"], claim["quote"]) == (y, "T1", notice)
    if spare:
        assert first.state["tables"]["T3"]["table"] == "extras"
        assert all(probe["table"] == "T1" and probe["args"].get("other_table", "T2") == "T2"
                   for probe in first.view["probes"])
    if not joint:
        assert group["dependency"] == "no_counterexample" and group["distinct"] == 2 and not group["unknown"]
    else:
        wrong = [(i, a, b) for i, (a, b) in enumerate(zip(["a", "b"], assignment, strict=True)) if a != b]
        assert group["matched"] == 2 - len(wrong)
        assert group["left_only"] == len(wrong)
        assert group["left_examples"] == [[DAY, f"K{i}", a] for i, a, b in wrong]
        assert group["right_examples"] == [[DAY, f"K{i}", b] for i, a, b in wrong if b is not None]
        if None in assignment:
            assert group["one_to_one"] == "insufficient" and group["right"]["incomplete"] == 1
        else:
            assert group["one_to_one"] == ("counterexample" if wrong else "no_counterexample")
            assert group["right_only"] == len(wrong)
    measured(first)
    return first


@pytest.mark.parametrize("kind", ["same", "swapped", "outside", "empty", "unrelated"])
async def test_group_obligations_are_checked_for_each_key_before_filters(example, interview, request, kind):
    _, _, y = request.node.callspec.params["example"]
    notice = f"两表按 {y} 分组，编码含义相同。" if kind != "unrelated" else f"仅 T1 按 {y} 分组。"
    assignment = {"same": ["a", "b"], "outside": ["a", "c"], "empty": ["a", None]}.get(kind, ["b", "a"])
    first = await assignments(example, y, notice, assignment, joint=kind != "unrelated")
    await repeated(interview, first)


@pytest.mark.parametrize("mode", ["good", "outside", "empty", "permitted_empty", "past", "above"])
async def test_domain_is_data_evidence_not_row_qualification(example, request, mode):
    _, x, y = request.node.callspec.params["example"]
    notice = f"T1 的 {y} 字典允许值为 A 和 B。"
    if mode == "past":
        notice = "历史说明：" + notice
    if mode in {"empty", "good", "outside"}:
        notice += f"T1 的 {y} 不得为空。"
    if mode == "above":
        notice = f"T1 的 {y} 必须非空。"
    value = {"good": "B", "outside": "C", "past": "C"}.get(mode)
    choices = dict(field=y, op="in", values=["A", "B"])
    scan = distribution("T1", [y], where=choices, against=dict(field=y, op="present", values=[]))
    first = await example([("AA", "A"), ("CC", value)], notice=notice, tools=[scan], background=mode == "past")
    found, = observed(first)
    assert found["matched"] == 1 + (mode == "good")
    assert found["excluded"] == (value == "C")
    assert found["unknown"] == (value is None)
    assert found["contrast"]["against_only"] == (value == "C")
    assert found["contrast"]["unknown"] == (value is None)
    if mode == "past":
        assert first.state["suggestions"]["aside"][0]["quote"] == notice
    else:
        assert first.state["grounding"]["claims"][-1]["quote"] == notice
    # The off-domain or missing field belongs to K1, outside the AA filter.
    # It is visible to the full-column read and cannot become another filter.
    rule, = first.state["proposal"]["variants"]
    assert rule["left"]["where"] == [[predicate(x, "eq", "AA")]] and not rule["population"]
    measured(first)


async def source_change(flow, first, text, *, drop):
    plan = deepcopy(flow.plan)
    if drop:
        plan["roster"] = None
        with pytest.raises(agent.Repair, match="来源绑定"):
            active_learning.candidate(first.state, plan)
        plan["grounding"]["claims"] = [c for c in plan["grounding"]["claims"] if c["slot"] != "roster"]
    second = await supplement(flow, first, text, plan=plan)
    assert second.state["proposal"]["fact"] == first.state["proposal"]["fact"]
    assert second.state["proposal"]["variants"] == first.state["proposal"]["variants"]
    assert second.state["grounding"]["claims"][0] == first.state["grounding"]["claims"][0]
    if drop:
        assert not second.state["proposal"]["roster"] and not second.state.get("trial")
        assert any(g["reason"] == "missing_roster" for g in second.state["inquiry"]["gaps"])
        assert not second.view["progress"]["verification"]["trial_basis"]
        assert second.view["resources"]["used"]["cache_hits"] == 0
        async with flow.sessions() as session:
            with pytest.raises(Refusal) as exc:
                await trials.trial(session, flow.actor, second.view["id"],
                                   trials.Trial(revision=second.view["revision"], period=PERIOD, request_id=new_id()))
            assert exc.value.code == "no_proposal"
    else:
        assert second.state["proposal"]["roster"] == first.state["proposal"]["roster"]
        assert second.state["trial"]["receipts"] == first.state["trial"]["receipts"]
        assert second.state["trial"]["binding"] != first.state["trial"]["binding"]
        assert second.view["resources"]["used"]["cache_hits"] == 1
        measured(second, rows=1)
    return second


async def test_revocation_does_not_reuse_a_successful_trial(example, interview):
    first = await example([("AA", "a")], values=False)
    measured(first, rows=1)
    await source_change(interview, first, "撤回 T2 是独立应报清单的说明。T2 不再独立。", drop=True)


@pytest.mark.parametrize("mode", ["present", "missing", "unresolved", "multiple", "named", "other"])
async def test_column_is_checked_on_the_required_side(example, request, mode):
    _, _, y = request.node.callspec.params["example"]
    notice = {
        "present": f"独立核查 T2 的 {y} 列必须同时包含 R1 和 R2。",
        "missing": f"独立核查 T1 的 {y} 列必须同时包含 R1 和 R2。",
        "unresolved": f"T1 的 {y} 的码域须单独核查。",
        "multiple": f"{y} 的字典允许值为 R1 和 R2。",
        "named": f"T2 的 {y} 的字典允许值为 R1 和 R2。",
        "other": f"T1 的 {y} 的字典允许值为 R1 和 R2。",
    }[mode]
    tables = {"present": ["T2"], "named": ["T2"], "multiple": ["T1", "T2"]}.get(mode, ["T1"])
    terms = dict(field=y, op="in", values=["R1", "R2"])
    tools = [distribution(t, [y], where=terms) if mode != "unresolved" else profile(t, y) for t in tables]
    first = await example([("AA", "R1"), ("CC", "R3")], notice=f"仅 T1 按 {y} 分组。" + notice,
                          assignment=["R1", "R2"], tools=tools)
    scans = observed(first)
    assert [p["table"] for p in first.view["probes"]] == tables
    for table, result in zip(tables, scans, strict=True):
        if mode == "unresolved":
            assert dict(result[y]["common"]) == {"R1": 1, "R3": 1}
        elif table == "T1":
            assert result["matched"] == result["excluded"] == 1
            assert result["common"] == [[["R1"], 1]]
        else:
            assert result["matched"] == 2 and result["excluded"] == 0
            assert result["common"] == [[["R1"], 1], [["R2"], 1]]
    assert first.state["grounding"]["claims"][-1]["quote"].endswith(notice)
    measured(first)


@pytest.mark.parametrize("context", ["prior_subject", "subject_switch", "separate", "same", "rebound"])
async def test_joint_axis_follows_subject_within_one_statement(example, request, context):
    _, _, y = request.node.callspec.params["example"]
    intro = "两表采用业务日 stamp 和标识 serial，"
    words = {"prior_subject": f"按 {y} 分组，编码共用。",
             "subject_switch": f"T1 按 {y} 分组。",
             "same": f"按 {y} 分组。",
             "rebound": f"分别存储，T1 保存 {y}，按 {y} 分组。",
             "separate": f"分别存储。T1 按 {y} 分组。"}
    await assignments(example, y, intro + words[context], ["a", "b"] if context == "same" else ["b", "a"],
                      joint=context in {"prior_subject", "same"})


@pytest.mark.parametrize("role", ["both", "policy", "attribute", "opposite"])
async def test_only_affected_dependencies_expire_on_a_multi_source_event(example, interview, request, role):
    _, _, y = request.node.callspec.params["example"]
    merges = {
        "both": "T2 为 T1 的副本，T2 不具备独立性。此前的独立性声明作废。",
        "policy": "T2 从 T1 复制，不再是独立清单。",
        "attribute": f"撤销关于 T2 的 {y} 列的说明。",
        "opposite": "T2 没有复制 T1，T2 仍为独立应报清单。",
    }
    first = await example([("AA", "a")], values=False)
    measured(first, rows=1)
    await source_change(interview, first, merges[role], drop=role in {"both", "policy"})


@pytest.mark.parametrize("relation", ["explicit", "other", "pair", "separate", "verified"])
async def test_widening_catalog_does_not_release_proven_participant_pair(example, request, relation):
    """Catalog may contain an unrelated third dataset of exactly the same shape."""
    _, _, axis = request.node.callspec.params["example"]
    subject = {"explicit": "T1 和 T2", "other": "T1", "separate": "T1"}.get(relation, "两表")
    notice = f"{subject}按 {axis} 分组。"
    if relation != "other":
        notice = "两表依据业务日 stamp 及标识 serial 对应，" + notice
    matched = relation == "verified"
    await assignments(example, axis, notice, ["a", "b"] if matched else ["b", "a"],
                      joint=relation not in {"other", "separate"}, spare=True)


@pytest.mark.parametrize("kind", ["inline", "bound", "conform", "separate", "inactive", "one", "quoted", "extra"])
async def test_axis_role_uses_the_bound_column_and_joint_subject(example, interview, request, kind):
    _, _, axis = request.node.callspec.params["example"]
    common = f"该对象的归属由 {axis} 表示。"
    notice = {
        "inline": f"T1 和 T2 中每个对象都须落在相同的 {axis} 下。",
        "separate": f"两表依据业务日和标识对应。T1 每个对象归入 {axis}。",
        "inactive": f"旧规则中两表按 {axis} 归集。仅 T1 按 {axis} 分组。",
        "one": f"两表依日及标识对应，仅 T1 采用 {axis}。",
        "quoted": f"两表标识中不能出现“{axis}”。仅 T1 采用 {axis}。",
    }.get(kind, "两表按同日同一标识对应，" + common)
    matched = kind == "conform"
    check = kind in {"inline", "bound", "conform", "extra"}
    first = await assignments(example, axis, notice, ["a", "b"] if matched else ["a", "c"],
                              joint=check, spare=kind == "extra")
    await repeated(interview, first)
