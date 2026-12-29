"""Reopen a real, unsigned study. No evidence, signatures or grants are synthesized."""
from copy import deepcopy
import json

import pytest

from app.tally.contracts import Refusal, digest
from app.tally.host import learn_dispositions, learn_eligibility as gate
from app.tally.host import learn_registration as registry, learn_signing, learning, trials
from app.tally.host.active_learning import without_hints
from tests.m6_evidence import damaged, endpoints, invalid, run, source
from tests.m6_interviews import interview, wire  # noqa: F401
from tests.m6_studies import conflict, manual, reload_study, start
from tests.tally_logic_samples import Example
from tests.tally_source_controls import role_check, span


DAY = "2032-03-02"
KEYS = ["rack", "entry"]
FIELDS = ["stamp", *KEYS]
MEMBERS = [(DAY, "A", "x"), (DAY, "A", "y")]
TEXT = "按每个成员日计数。T1 是实收记录。T2 是独立应报清单。业务日 stamp。联合身份 rack 和 entry。"


def program():
    return endpoints("样本", "stamp", KEYS, quote="按每个成员日计数", claims=[
        source("fact", "T1", "T1 是实收记录"), source("roster", "T2", "T2 是独立应报清单")])


def pair():
    return [("actuals", FIELDS, MEMBERS), ("expected", FIELDS, MEMBERS[::-1])]


async def opened(flow):
    first = await run(flow, TEXT, program(), groups=[[table] for table in pair()])
    assert (await reload_study(flow, first.view)).events == first.events
    # Exercise the offer gate with both sides actually addressable, before tampering.
    # No authority is fabricated. An offer is not registration or submission eligibility.
    assert registry.eligible_offer(first.state, first.state["mandate"])
    assert not first.offer["actions"]
    sides = list(first.state["tables"].values())
    receipts = first.state["trial"]["receipts"]
    assert len(receipts) == len(sides) == 2
    assert len({r["source_id"] for r in receipts}) == len({r["snapshot"] for r in receipts}) == 2
    assert {(r["source_id"], r["snapshot"], r["domain"]) for r in receipts} == {
        (t["source_id"], t["snapshot_id"], t["domain"]) for t in sides}
    for key in ("source_id", "snapshot_id"):
        mirror = deepcopy(first.state)
        mirror["tables"]["T2"][key] = mirror["tables"]["T1"][key]
        assert not registry.eligible_offer(mirror, mirror["mandate"])
    value, = first.results
    assert value["proof"]["complete"] and value["value"] == "2"
    assert first.view["progress"]["verification"]["trial_basis"]
    return first


async def readonly(flow, before, edit, *, read_code="invalid_history"):
    """Change a detached copy, then ask the real event and receipt checker what remains usable."""
    async with flow.sessions() as s:
        row = await learning.study(s, flow.actor, before.view["id"], before.view["revision"])
        assert row.learning_head == before.event["head"] and row.live_signature is None
        assert learn_signing.projection(row) == dict(
            **{k: before.event[k] for k in ("task_id", "actor_id", "action_id", "revision", "head", "kind")},
            current=before.state)
        assert gate.receipts_match(row.state["trial"])
        assert trials._binding(row, row.state["trial"]) == row.state["trial"]["binding"]
        learning._require_current(row)
        s.expunge(row)
        row.state = deepcopy(row.state)
        edit(row)
        row.state["progress"] = dict(can_submit=True, status="review")
        await learn_signing.authenticate(s, row, flow.actor)
        assert row.learning_head is row.live_signature is None and row.learning_gap == "invalid_history"
        with pytest.raises(Refusal) as failure:
            learning._require_current(row)
        assert failure.value.code == read_code
        view = learning.view(row)
        assert not gate.current(row) and not view["progress"]["can_submit"]
        assert not view["progress"]["verification"]["trial_basis"]
        assert view["progress"]["trial_readonly"] and row.state["progress"]["can_submit"]
        assert view["trial"] == row.state["trial"]
        original = await learning.study(s, flow.actor, before.view["id"], before.view["revision"])
        assert learning.view(original) == before.view and original.learning_head == before.event["head"]


@pytest.mark.parametrize("change", [
    "issue", "gap", "question", "quote", "trial", "receipt", "source", "decision", "version",
    "actor", "scope", "method", "action", "incomplete", "truncated", "unknown", "window", "pending",
])
async def test_same_gate_after_reload_and_before_manual_recovery(interview, change):
    first = await opened(interview)
    after = await manual(interview, first)
    assert after.results == first.results

    def alter(row):
        state = row.state
        trial = state["trial"]
        result = trial["feedback"]["results"][0]
        if change == "issue":
            state["notices"] = [dict(kind="decision", slot="membership", question="谁计入？")]
        elif change == "gap":
            state["inquiry"]["gaps"].append(dict(reason="missing"))
        elif change == "question":
            state["question"] = "哪项规定有效？"
        elif change == "quote":
            state["locations"][0][0] += 1
        elif change == "trial":
            result["value"] = "5"
        elif change == "receipt":
            trial["receipts"][0]["domain"] = "other"
        elif change == "source":
            state["tables"]["T1"]["snapshot_id"] = "changed"
        elif change == "decision":
            state["answers"] = [dict(kind="supplement", response="撤回", issue_id=first.offer["issue_id"])]
        elif change == "version":
            row.revision += 1
        elif change == "actor":
            row.actor_id = "other"
        elif change in ("scope", "method", "action"):
            state["resources"][change] = "other"
        elif change == "incomplete":
            result["proof"]["complete"] = False
        elif change == "truncated":
            trial["receipts"][0]["truncated"] = True
        elif change == "unknown":
            result["value"] = None
        elif change == "window":
            trial["feedback"]["period"] = {}
        else:
            state["proposal"]["unresolved"].append("仍待确认")

    # A method mismatch has its own read-only display; the event still fails authentication.
    await readonly(interview, after, alter, read_code="prior_method" if change == "method" else "invalid_history")


async def test_uncertified_history_is_readable_and_cannot_be_promoted_by_retrial(interview):
    await readonly(interview, await opened(interview), lambda row: row.state.pop("review_basis"))


@pytest.mark.parametrize("wrong", ["truncated", "domain", "source_id", "snapshot", "row_count", "content"])
async def test_incomplete_receipt_cannot_be_certified_even_with_valid_form(interview, wrong):
    def corrupt(row):
        trial = row.state["trial"]
        trial["receipts"][0][wrong] = dict(truncated=True, content="", row_count=None).get(wrong, "other")
        trial["binding"] = trials._binding(row, trial)
        assert not gate.receipts_match(trial)

    await readonly(interview, await opened(interview), corrupt)


def matches(text, clause, required, actual, *, active=True, role="literal"):
    finding = role_check(text, [("entry", role, active, clause)], [span(text, clause)], demanded="literal",
                         positions=required, candidate=actual)
    return finding["proofs"][0]["state"] == "proven"


def position(role, link, table):
    return dict(target=table, purpose=role, grain=digest([link["day"], *link["keys"]]))


@pytest.mark.parametrize("mistake", ["reverse", "role", "ambiguous", "duplicate", "control", "key_order"])
async def test_swapped_sources_wrong_key_order_and_indistinguishable_mirrors(interview, mistake):
    # Identical members and names do not establish independent roles.
    before = await opened(interview)
    if mistake == "duplicate":
        common = await start(interview, TEXT, program(), pair())
        assert common.results[0]["value"] == before.results[0]["value"]
        assert len(common.state["trial"]["receipts"]) == 1
        assert not registry.eligible_offer(common.state, common.state["mandate"])
    typed = {a["label"]: a for a in before.options[0]["items"]}
    fact, roster = typed["correspondence"]["value"]
    assert [fact, roster] == [typed[x]["value"] for x in ("fact", "roster")]
    clause = "T2 是独立应报清单"
    original = position("roster", roster, "expected")
    assert matches(TEXT, clause, original, original)
    if mistake == "reverse":
        swapped = program()
        swapped["fact"], swapped["roster"] = swapped["roster"], swapped["fact"]
        invalid(before, swapped, message="来源绑定")
    elif mistake == "role":
        assert not matches(TEXT, clause, original, position("fact", roster, "expected"))
    elif mistake == "ambiguous":
        assert not matches(TEXT, clause, original, original, role="observation")
    elif mistake == "key_order":
        assert not matches(TEXT, clause, original, position("roster", dict(roster, keys=KEYS[::-1]), "expected"))
    else:
        table = "actuals" if mistake == "duplicate" else "third"
        assert not matches(TEXT, clause, original, position("roster", roster, table))
        damaged(before, lambda state: state["tables"]["T2"].update(table=table))


A = ("2030-04-01", "remove", "EQ1")
B = ("2030-04-01", "add", "EQ2")


def check_changes(notice, supplied, originals):
    def address(item):
        period, action, member = item
        return dict(period=period, purpose=action, atom=member)

    return all(any(matches(notice, clause, address(expected), address(candidate))
                   for expected, clause in originals) for candidate in supplied)


@pytest.mark.parametrize("claim,ok", [
    (Example("本批删除 EQ1、新增 EQ2 是否已反映到记录？", [A, B]), True),
    (Example("本批删除 EQ2、新增 EQ1 是否已反映到记录？", [(*A[:2], B[-1]), (*B[:2], A[-1])]), False),
    (Example("本批未删除 EQ1，是否已反映？", [(A[0], "keep", "EQ1")]), False),
    (Example("本批新增 EQ3 的记录是否已反映？", [(*B[:2], "EQ3")]), False),
    (Example("本批删除 EQ12 的记录是否已反映？", [(*A[:2], "EQ12")]), False),
    (Example("本批删除 2030-04-02 EQ1 是否已反映？", [("2030-04-02", *A[1:])]), False),
    (Example("本批新增 2030-04-01 EQ2 是否已反映？", [B]), True),
    (Example("第三天新增 EQ2 是否已反映？", [("2030-04-03", *B[1:])]), False),
])
def test_claim_join_is_keyed_and_directional(claim, ok):
    notice = "签发：删除 2030-04-01 EQ1，新增 EQ2。"
    assert check_changes(notice, claim.expression, [(A, "删除 2030-04-01 EQ1"), (B, "新增 EQ2")]) is ok


async def test_member_delta_feedback_needs_two_grants_and_the_same_subject(interview):
    from app.auth import current_mode
    from app.auth.sessions import principal_of
    from app.db.models import User

    # Actual SDK request bodies in a disposable synthetic fixture. No remote call.
    first = await conflict(interview, "stage", "slot", "A", "B", share_trial=True)
    prior = first.state["trial"]
    summary = trials.model_feedback(prior, share=True)
    assert summary == {
        "comparisons": [[0, 1, "different", "same"]], "logic": "unknown",
        "counts": [dict(different=4, added=2, removed=2, population_changed=4,
                        eligibility_changed=4, values_changed=0)],
        "results": [{"status": "computed"}, {"status": "computed"}],
    }
    delta, = summary["counts"]
    assert (delta["added"], delta["removed"], delta["population_changed"]) == (2, 2, 4)
    assert trials.model_feedback(prior, share=False) == {"status": "local_only"}
    assert not any(key in str(summary) for key in ("source_id", "snapshot", "membership"))
    # An existing task under another builder cannot leak even a count or a prompt.
    calls = len(interview.transport.requests)
    async with interview.sessions() as s:
        other = User(username="another-editor", role="builder", kind="person")
        s.add(other)
        await s.commit()
        actor = await principal_of(s, other, current_mode())
        assert actor.user_id != interview.actor.user_id
        request = interview.request(first, "另一人查证").model_copy(update=dict(share_values=True, share_trial=True))
        with pytest.raises(Refusal) as denied:
            await learning.respond(s, actor, first.view["id"], request)
        assert denied.value.code == "study_missing" and len(interview.transport.requests) == calls
    # The last answer can authorize this turn but cannot reauthorize the preceding refusal.
    for values, trial, visible in ((True, True, True), (False, True, False), (True, False, False),
                                   (True, True, False)):
        request = interview.request(first, "按以上两种解释对照").model_copy(
            update=dict(share_values=values, share_trial=trial))
        size = len(interview.transport.requests)
        async with interview.sessions() as s:
            with pytest.raises(Refusal) as missing:
                await learning.respond(s, interview.actor, "other-study", request)
            assert missing.value.code == "study_missing" and len(interview.transport.requests) == size
            interview.script(interview.plan)
            with without_hints():
                view = await learning.respond(s, interview.actor, first.view["id"], request)
        calls = interview.transport.requests[size:]
        incoming = [json.loads(q.content)["messages"] for q in calls]
        assert len(incoming) == 2
        context = json.loads(incoming[0][-1]["content"])
        assert ("原候选试算差异" in context) is visible
        if visible:
            assert context.pop("原候选试算差异") == summary
        second = json.loads(incoming[-1][-1]["content"])
        assert set(second) == {"materials", "catalog", "answers"}
        for key in ("原候选试算差异", "population_changed", "eligibility_changed", "values_changed"):
            assert key not in str(context) and key not in str(incoming[-1])
        for receipt in prior["receipts"]:
            for key in ("source_id", "snapshot", "content"):
                assert str(receipt[key]) not in str(incoming)
        assert view["resources"]["share_trial"] is trial and view["resources"]["share_values"] is values
        first = await reload_study(interview, view)
        assert len(first.state["trial"]["receipts"]) == 1  # Both tables in a single upload.

    only = await start(interview, TEXT, program(), pair(), values=True, share_trial=True)
    assert only.state["trial"]["feedback"]["comparisons"] == []
    assert only.results[0]["value"] == "2" and only.results[0]["proof"]["complete"]
    assert only.state["resources"]["share_trial"] and only.state["resources"]["share_values"]
    request = interview.request(only, "补充核对", kind="fact").model_copy(update=dict(
        share_trial=True, share_values=True))
    size = len(interview.transport.requests)
    interview.script(interview.plan)
    async with interview.sessions() as s:
        with without_hints():
            view = await learning.respond(s, interview.actor, only.view["id"], request)
    await reload_study(interview, view)
    calls = interview.transport.requests[size:]
    assert len(calls) == 2
    for call in calls:
        assert "原候选试算差异" not in str(json.loads(call.content)["messages"])


@pytest.mark.asyncio
async def test_inflight_and_unknown_are_distinct_from_a_finished_or_unrelated_action(interview):
    from app.db.models_tally import TallyLearningAction as Action
    from app.db.base import utcnow
    from app.tally.host.learning_turn import revision_slot

    saved = await opened(interview)
    async with interview.sessions() as s:
        row = await learning.study(s, interview.actor, saved.view["id"])
        op = Action(id="event", request_key="first", status="active", actor_id=row.actor_id,
                    revision=row.revision + 1, slot=revision_slot(row.actor_id, row.id, row.revision + 1),
                    study_id=row.id, intent="different", kind="answer", usage={}, expires_at=utcnow())
        s.add(op)
        for stage in ("active", "unknown", "abandoned", "failed", "saved"):
            op.status = stage
            await s.flush()
            await gate.load_activity(s, row)
            waiting = stage in {"active", "unknown"}
            assert await gate.in_flight(s, row.id) is waiting
            assert row.waiting_for == (op.id if waiting else None)
            assert not await gate.in_flight(s, "independent")
            check = learning.view(row)["progress"]["verification"]
            assert check["trial_basis"] is (not waiting)
            assert (check["gaps"][0]["reason"] == "busy_study") is waiting
            assert not check["submit"]


async def test_old_observations_do_not_validate_a_changed_pair(interview):
    before = await opened(interview)
    reverse = program()
    for role in ("fact", "roster"):
        reverse[role]["keys"].reverse()
    changed = await run(interview, TEXT, reverse)
    assert changed.results[0]["proof"]["keys"] != before.results[0]["proof"]["keys"]
    assert changed.state["trial"]["rule"] != before.state["trial"]["rule"]
    await readonly(interview, before, lambda row: row.state.update(proposal=changed.state["proposal"]))


async def test_no_skipped_review_for_a_new_independent_obligation(interview):
    before = await opened(interview)
    original = learn_dispositions.checklist(before.state, before.options[0])
    assert not original["missing"] and not original["differences"]
    initial, = original["paragraphs"]
    assert initial["source"] == "original" and initial["text"] == TEXT
    request = interview.request(before, "另有一个尚待核实的应报范围", kind="need_evidence", scope="roster")
    interview.script(interview.plan)
    async with interview.sessions() as s:
        with without_hints():
            view = await learning.respond(s, interview.actor, before.view["id"], request)
    after = await reload_study(interview, view)
    assert before.offer["issue_id"] != after.offer["issue_id"]
    assert after.state["inventory"]["version"] != before.state["inventory"]["version"]
    current = learn_dispositions.checklist(after.state, after.options[0])
    assert current["version"] != original["version"] and not current["missing"]
    same, extra = current["paragraphs"]
    assert same["text"] == TEXT and same["source"] == initial["source"]
    answer, = after.state["answers"]
    assert answer["issue_id"] == before.offer["issue_id"] and answer["prior_head"] == before.event["head"]
    assert answer["answer_kind"] == "need_evidence" and answer["scope"] == "roster"
    assert extra["source"] == "answer-" + answer["action"] and answer["action"] == after.event["action_id"]
    assert extra["position"] == {"start": 0, "end": len(request.response)} and extra["text"] == request.response
    pending, = current["differences"]
    assert (pending["path"], pending["kind"]) == ("answers[0]", "unavailable")
    assert pending["first"] is None and pending["second"] is None
    assert any(g["reason"] == "current_independent_basis_required" for g in after.state["inquiry"]["gaps"])
    assert registry.coverage(after.state) is None and not after.view["progress"]["can_submit"]


@pytest.mark.parametrize("claim,expected", [
    (Example("本批 N8 已移除？", ["remove", "N8"]), True),
    (Example("本批 N8 已新增？", ["add", "N8"]), False),
    (Example("本批 N9 已移除？", ["remove", "N9"]), False),
    (Example("本批 N9 已新增？", ["add", "N9"]), True),
])
def test_identity_before_action_is_not_discarded(claim, expected):
    notice = "已签署：移除 2033-06-17 N8，新增 N9。"
    day = "2033-06-17"
    changes = [((day, "remove", "N8"), "移除 2033-06-17 N8"), ((day, "add", "N9"), "新增 N9")]
    assert check_changes(notice, [(day, *claim.expression)], changes) is expected


async def test_control_mirror_cannot_change_the_declared_grain(interview):
    tables = [(name, [*fields, "secondary"], [(*r, "fixed") for r in rows]) for name, fields, rows in pair()]
    before = await run(interview, TEXT, program(), groups=[tables])
    clause = "联合身份 rack 和 entry"
    for keys in (["rack", "secondary"], ["rack", "entry", "secondary"]):
        for role in ("fact", "roster"):
            altered = program()
            altered[role]["keys"] = keys
            expected = position(role, before.state["proposal"][role], before.state["proposal"][role]["table"])
            # Even a successful recalculation with an extra unique column would not attest to this grain.
            actual = position(role, altered[role], altered[role]["table"])
            assert matches(TEXT, clause, expected, expected) and not matches(TEXT, clause, expected, actual)
            damaged(before, lambda state: state["proposal"].update({role: altered[role]}))


@pytest.mark.parametrize("fault", ["absent", "other", "stale", "different_day", "different_key", "none"])
async def test_a_repair_requires_the_actual_refuted_prefix_and_authorized_extension(interview, fault):
    text = "按每个成员日计数。T1 是实收记录。T2 是独立应报清单。业务日 stamp。唯一身份 rack。"
    supplement = "可考虑 entry 共同标识"
    if fault != "absent":
        text += supplement + "。"
    plan = program()
    for side in ("fact", "roster"):
        plan[side]["keys"] = ["rack"]
    probes = [dict(tool="check_identity", args=dict(table=t, keys=["rack"], day="stamp")) for t in ("T1", "T2")]
    prior = await run(interview, text, plan, groups=[[table] for table in pair()], tools=probes)
    assert registry.eligible_offer(prior.state, prior.state["mandate"])
    assert len(prior.state["trial"]["receipts"]) == 2
    assert prior.results[0]["issue"]["code"] == "population_gap"
    assert len(prior.view["probes"]) == 2
    for probe in prior.view["probes"]:
        assert probe["summary"]["uniqueness"] == "counterexample"
        assert probe["summary"]["duplicate_examples"] == [[DAY, "A"]]
    current = await run(interview, text, program())
    assert registry.eligible_offer(current.state, current.state["mandate"])
    assert current.state["tables"] == prior.state["tables"]
    assert len(current.state["trial"]["receipts"]) == 2
    assert current.results[0]["value"] == "2" and current.results[0]["proof"]["complete"]
    assert prior.state["trial"]["rule"] != current.state["trial"]["rule"]
    # Check all prior coordinates, even when both new endpoints return the same members.
    old = deepcopy(plan["fact"])
    if fault == "other":
        old["table"] = "T3"
    elif fault == "different_day":
        old["day"] = "old"
    elif fault == "different_key":
        old["keys"] = ["entry"]
    basis = position("fact", plan["fact"], "T1")
    correct = matches(text, "唯一身份 rack", basis, position("fact", old, old["table"]), active=fault != "stale")
    assert correct is (fault in ("absent", "none"))
    position2 = position("fact", program()["fact"], "T1")
    available = matches(text, supplement if fault != "absent" else "唯一身份 rack", position2,
                        position2 if fault != "absent" else basis)
    assert (correct and available) is (fault == "none")
    assert not current.view["progress"]["can_submit"]


@pytest.mark.parametrize("problem", ["order", "label", "missing", "extra", "none"])
async def test_independent_columns_must_match_declared_business_roles(interview, problem):
    roles = ("服务日", "参与者", "组别")
    fields = ("period", "person", "stream")
    shown = fields if problem != "order" else ("period", "stream", "person")
    labels = {"label": ("服务日", "档案", "组别"), "missing": (), "extra": (*roles, "科类")}.get(problem, roles)
    declaration = "、".join(shown) + (" 对应" + "、".join(labels) if labels else "")
    text = TEXT + "独立清单中，" + declaration + "。"
    plan = program()
    plan["roster"] = dict(table="T2", day="period", keys=["person", "stream"])
    groups = [[pair()[0]], [("expected", list(fields), MEMBERS[::-1])]]
    current = await run(interview, text, plan, groups=groups)
    assert current.results[0]["value"] == "2" and current.results[0]["proof"]["complete"]
    atom, = [i for i in current.options[0]["items"] if i["label"] == "roster"]
    link = atom["value"]
    assert link == plan["roster"]
    ordered = [link["day"], *link["keys"]]
    expected = dict(target="T2", purpose="roster", atom=digest([ordered, roles]))
    offered = dict(expected, atom=digest([shown, labels]))
    # Literal citations cannot fix an inconsistent or incomplete correspondence.
    assert matches(text, declaration, expected, offered) is (problem == "none")
    assert not current.view["progress"]["can_submit"]


@pytest.mark.parametrize("case", ["active", "unlisted", "retired", "no_direction", "conflicting", "reversed"])
async def test_independent_source_spans_and_direction_must_agree(interview, case):
    fact, roster, alternative = "T1 记录回收批次", "T2 提供日程", "T3 也记录回收批次"
    text = f"按每个成员日计数。{fact}。{roster}。"
    plan = program()
    plan["grounding"]["claims"] = [source("fact", "T1", fact), source("roster", "T2", roster)]
    if case != "no_direction":
        text += "第一输入对 qty 求和。"
        plan["types"] = {"qty": "number"}
        plan["variants"][0]["left"] = dict(op="sum", field="qty")
        plan["variants"][0]["quote"] = "第一输入对 qty 求和"
    if case == "retired":
        text += "旧版 T3 记录回收批次。"
        plan["aside"] = [dict(quote="旧版 T3 记录回收批次", reason="历史版本")]
    elif case == "conflicting":
        text += alternative + "。"
        plan["issues"] = [dict(kind="material", quote=alternative, slot="fact")]
    columns = [*FIELDS, "qty"]
    rows = [(*m, qty) for m, qty in zip(MEMBERS, ("3", "5"), strict=True)]
    # Both sides have qty, so a reversal must fail on the declared role, not column availability.
    current = await run(interview, text, plan, groups=[[("ledger", columns, rows), ("schedule", columns, rows[::-1]),
                                                        ("ledger_copy", columns, rows)]])
    for claim, slot, clause in zip(current.state["grounding"]["claims"], ("fact", "roster"), (fact, roster),
                                    strict=True):
        assert claim["slot"] == slot and claim["quote"] == clause
        assert claim["table"] == current.state["proposal"][slot]["table"]
    assert current.results[0]["value"] == ("2" if case == "no_direction" else "8")
    if case in ("reversed", "unlisted"):
        altered = deepcopy(plan)
        if case == "reversed":
            altered["fact"], altered["roster"] = altered["roster"], altered["fact"]
        else:
            altered["fact"]["table"] = "T3"
        invalid(current, altered, message="来源绑定")
    else:
        assert bool(current.state["notices"]) is (case == "conflicting")
        assert bool(current.state["suggestions"]["aside"]) is (case == "retired")
        rule = current.options[0]["execution"]["left"]
        assert (rule["field"] == "qty" and rule["op"] == "sum") is (case != "no_direction")
    assert not current.view["progress"]["can_submit"]
