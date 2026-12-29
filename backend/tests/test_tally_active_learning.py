"""Public synthetic mechanism studies over the metered harness and physical reader."""
from copy import deepcopy
import json

import pytest
from pydantic import ValidationError

from app.db.base import new_id
from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning as active, learn_signing, learning, learning_turn, trials
from tests.m6_active import (
    ALL, BASE, DAY, EITHER, IDS, KEYS, QUESTION, RULE, alternatives, app, atom, basic, bound,
    claim, correspondence, group, menu, option, plan, profile, retrieve, rows,
)
from tests.m6_evidence import coordinates, damaged, identity, invalid, rejected, source as source_claim
from tests.m6_interviews import interview, single, wire  # noqa: F401
from tests.m6_studies import manual
from tests.test_tally_r5_flow import distribution


RIGHT = "right.any[0].all[0]"
LEFT = "left.any[0].all[0]"


def results(saved, *, left, right):
    assert [r["inputs"]["left"]["value"] for r in saved.results] == [str(x) for x in left]
    assert [r["inputs"]["right"]["value"] for r in saved.results] == [str(x) for x in right]
    assert all(r["proof"]["complete"] for r in saved.results)


async def boundary(app, proposal=None, **kwargs):
    first = await app.start(proposal or alternatives(), text=BASE + EITHER, **kwargs)
    first.charge(1)
    first.contrast(RIGHT)
    results(first, left=[3, 3], right=[3, 2])
    assert first.view["question"] and first.view["progress"]["status"] == "interview"
    return first


def same_question(first, current):
    current.charge(1)
    assert not current.view["question"] and current.state["inquiry"]["stop"] == "already_asked"
    assert current.contrast(RIGHT)["question_id"] == first.contrast(RIGHT)["question_id"]
    assert current.results == first.results


def pending(item):
    assert not item.view["question"]
    assert any(g["reason"] in {"unverified_issue", "unverified_notice"} for g in item.state["inquiry"]["gaps"])


def steps(item):
    return [step["action"] for step in item.view["audit"]["steps"] if step["action"] != "independent"]


def probe(item):
    answer, = item.view["probes"]
    assert answer["status"] == "observed" and answer["receipts"]
    return answer["summary"]


def gap(item, reason):
    return [g["position"] for g in item.state["inquiry"]["gaps"] if g["reason"] == reason]


def conditions(path, atoms):
    return [claim(path, test, quote, branch=branch)
            for branch, values in enumerate(atoms, 1) for test, quote in values]


async def timeout(request):
    raise TimeoutError("local-error")


def failed(current):
    assert current.view["progress"]["status"] == "error" and current.state["proposal_failed"]
    assert "trial" not in current.state and "proposal" not in current.state
    assert not current.view["question"] and "local-error" not in str(current.view)


def excluded(initial):
    return initial.state["proposal"]["variants"][0]["left"]["where"]


def blocked_tool():
    return {"tool": "unavailable", "args": {}}


async def interrupted(app, first, answer, kind):
    sent = len(app.flow.transport.requests)
    with pytest.raises(Refusal) as error:
        await app.answer(first, answer, kind=kind, actions=[timeout])
    assert error.value.code == "outcome_unknown" and len(app.flow.transport.requests) == sent+1
    async with app.flow.sessions() as session:
        history = await learning_turn.actions(session, app.flow.actor)
        record, = [x for x in history if x["study"] == first.view["id"] and x["status"] == "unknown"]
        assert record["counts"]["model_dispatches"] == 1 and record["usage"]["attempt"] == 1
        assert not record["usage"]["reads"] and "local-error" not in str(record)
        current = await learning.study(session, app.flow.actor, first.view["id"])
        assert current.state["learning_events"] == first.events
        progress = learning.view(current)["progress"]
        assert not progress["can_submit"] and progress["issue_id"] == first.view["progress"]["issue_id"]
        assert {"reason": "busy_study"} in progress["verification"]["gaps"]


def check_keys(**more):
    return {"tool": "check_identity", "args": dict(table="T1", day="work_day", keys=KEYS, **more)}


async def observe(app, *tools, text, question="如何取得当前规则的证据？", **kwargs):
    # Exercise the final question-only protocol with no candidate. A model
    # can ask the same question at each step without creating a contrast.
    actions = [*tools, *[{"question": question}]*(5-len(tools))]
    current = await app.start(text=text, actions=actions, **kwargs)
    assert not current.view["question"] and gap(current, "missing_proposal")
    assert "trial" not in current.state and not current.decisions
    assert len(app.trace) == 5 and all(r["kind"] == "probe" for r in app.reads)
    current.charge(0)
    return current


def distinct(summary, column):
    part = summary[column]
    visible = {key for key, count in part["common"] if count > 0}
    return visible if len(visible) == part["distinct"] and not part["nulls"] else None


async def mapping(app, text, one, two, extra):
    # The hidden physical value is omitted by the reader's 90-character cap.
    second = [*two, *(["z"*91]*int(extra))]
    data = rows(4, flag=one+[one[0]]*(4-len(one)), memo=second+[second[0]]*(4-len(second)))
    first = await observe(app, profile("flag", "memo"), text=text, share=True, data=data)
    summary = probe(first)
    assert set(summary) == {"flag", "memo"} and len(app.reads) == 1
    assert "z"*91 not in str(app.requests)
    assert distinct(summary, "flag") == set(one)
    assert distinct(summary, "memo") == (None if extra else set(two))
    return first, summary


async def attributed(app, a, b):
    common = "总体限定 pool=R。分子计数，排除 flag=X。分母计数。"
    text = BASE + common + a + "；" + b + "。二者择一，不得混合。"
    first, second = option(quote=a), option(quote=b)
    second["right"]["where"]["field"] = "amount"
    second["meaning"] = "改按数量"
    choice = plan(variants=[first, second], question="分母应按 score 还是 amount 限定？")
    result = await app.start(choice, text=text)
    results(result, left=[3, 3], right=[3, 2])
    assert RIGHT in result.view["question"] and len(result.decisions) == 1
    assert len(result.contrast(RIGHT)["comparisons"]) == 1
    assert [text[i:j] for i, j in result.state["locations"]] == [a, b]
    return result, choice


async def entrance(app):
    doc = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入入围的对象。"
           "由规则组裁定入围标准，尚未制定正式定义。有人建议 score 至少五。")
    one = option(quote="分母只纳入入围的对象")
    two = option("gt", quote=one["quote"])
    variants = plan(variants=[one, two], question="请问入围采用哪种标准？")
    first = await app.start(variants, text=doc)
    first.charge(1)
    assert RIGHT in first.view["question"]
    results(first, left=[3, 3], right=[3, 2])
    return first, variants


def ledger_data(region, sequences, **fields):
    size = len(sequences)
    return rows(size, node_id=[region]*size, seq=sequences, flag=["A"]*size, score=[8]*size,
                pool=["R"]*size, **fields)


def joined(saved):
    first = saved.view["probes"][0]
    assert first["tool"] == "check_correspondence" and first["status"] == "observed"
    assert first["receipts"] and first["args"] == correspondence()["args"]
    return first["summary"]


def domain(saved, *, where=None):
    second = saved.view["probes"][1]
    assert second["tool"] == "check_distribution" and second["status"] == "observed"
    assert second["receipts"] and second["args"] == dict(group(where=where)["args"], against=None)
    return second["summary"]


async def check_moves(app, error, notice, claim=None):
    doc = ALL + notice
    removed = ["2032-01-09", "东区", "B2"]
    added = ["2032-01-09", "东区", "B4"]
    q = claim or "本批数据是否已体现清单调整？"
    draft = plan(unresolved=[q]+(["是否应更改原口径？"] if error=="extra_claim" else []))
    delta = [dict(key=removed, present=False), dict(key=added, present=True)]
    if error == "wrong_day":
        removed[0] = "2032-01-02"
    if error == "wrong_side":
        delta[0]["present"] = True
    if error == "unknown_code":
        removed[2] = "B8"
    if error == "unsourced":
        doc = doc.replace("东区 B2", "另一名额")
    if error == "duplicate":
        delta[0] = delta[1]
    if error == "partial_list":
        delta = delta[1:]
    if error == "wrong_order":
        removed[1:] = ["B2", "东区"]
    check = {"membership": delta}
    original = await app.start(plan(), data=ledger_data("东区", ["B2"]), share=True, actions=[group()])
    assert probe(original)["common"] == [[[DAY, "东区", "B2"], 1]]
    assert probe(original)["matched"] == probe(original)["distinct"] == 1
    codes = ["B4"] + (["B"+"n"*90] if error == "not_complete" else [])
    # Model-supplied membership is never a reader receipt. Record the
    # rejected message separately from the physical joint-domain probes.
    result = await app.start(draft, text=doc, data=ledger_data("东区", codes), share=True,
                             actions=[check, correspondence(), group()])
    assert steps(result) == ["repair", "check_correspondence", "check_distribution", "submit"]
    assert [r["kind"] for r in app.reads] == ["probe", "probe", "trial"]
    assert joined(result)["one_to_one"] == "no_counterexample" and joined(result)["matched"] == len(codes)
    current = domain(result)
    assert current["distinct"] == current["matched"] == len(codes)
    assert current["unknown"] == current["excluded"] == 0
    assert current["common"] == [[[DAY, "东区", "B4"], 1]]
    assert original.state["trial"]["receipts"] != result.state["trial"]["receipts"]
    assert original.results[0]["proof"]["keys"] != result.results[0]["proof"]["keys"]
    results(result, left=[len(codes)], right=[len(codes)])
    observed = [dict(key=key, present=present) for snapshot, present in
                ((probe(original), False), (current, True)) for key, count in snapshot["common"] if count]
    if error in {"wrong_day", "wrong_side", "unknown_code", "partial_list", "duplicate", "wrong_order"}:
        assert delta != observed
    elif error == "not_complete":
        assert len(current["common"]) < current["distinct"] and "n"*90 not in str(app.requests)
    else:
        assert delta == observed
        if error == "unsourced":
            assert "东区 B2" not in doc
            invalid(result, plan(issues=[dict(slot="roster", quote="东区 B2")]))
        else:
            coordinates(result, notice)
    pending(result)
    assert not result.state.get("answers") and result.state["proposal"]["unresolved"] == draft["unresolved"]
    assert len(gap(result, "unverified_issue")) == (2 if error == "extra_claim" else 1)
    if not error:
        assert q == draft["unresolved"][0]
        assert result.state["inquiry"]["checks"][0]["complete"]
        assert original.results[0]["value"] == result.results[0]["value"]
    elif error in ("scope", "unasserted"):
        assert result.state["materials"] == ALL+notice and not result.offer["actions"]


@pytest.mark.asyncio
async def test_one_harness_call_and_trial_without_extra_metadata(app):
    first = await app.start(plan())
    assert app.context["步数上限"] == 5
    assert steps(first) == ["submit"] and len(app.reads) == 1
    assert app.reads[0]["kind"] == "trial" and app.reads[0]["origin"] == "automatic"
    assert app.reads[0]["status"] == "received"
    assert not first.view["question"] and first.results[0]["value"] == "1"
    assert first.options[0]["execution"]["left"]["where"] == [[atom("flag", "ne", "X")]]
    with pytest.raises(ValidationError):
        active.candidate(first.state, dict(plan(), approved=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["drop", "reverse", "identity", "date", "unit", "swap", "invent", "threshold"])
async def test_bidirectional_review_rejects_incorrect_shared_conditions(app, mutation):
    bad = alternatives()
    for v in bad["variants"]:
        if mutation == "drop":
            v["left"]["where"] = None
        if mutation == "reverse":
            v["left"]["where"]["op"] = "eq"
        if mutation == "swap":
            v["population"], v["left"]["where"] = v["left"]["where"], v["population"]
        if mutation == "invent":
            v["left"]["where"]["values"] = ["NO_SUCH_CODE"]
        if mutation == "threshold":
            v["right"]["where"]["values"] = [55]
    if mutation == "identity":
        for link in (bad["fact"], bad["roster"]):
            link["keys"] = ["node_id"]
    if mutation == "date":
        bad["fact"]["day"] = "other_day"
    if mutation == "unit":
        bad["unit"] = "q"
    original = alternatives()
    controls = [
        claim("population", atom("pool", "eq", "R"), "pool=R"),
        claim("left", atom("flag", "ne", "X"), "排除 flag=X"),
        identity("T1", "seq", "seq"), identity("T1", "work_day", "work_day", day=True),
        claim("right", atom("score", "ge", 5), "score>=5", variant=1),
        claim("right", atom("score", "gt", 5), "score>5", variant=2)]
    first = await boundary(app, bound(original, *controls))
    if mutation == "unit":
        assert first.options[0]["execution"]["unit"] == "%"
        damaged(first, lambda state: state["proposal"].update(unit=bad["unit"]))
        assert active.candidate(first.state, bad)["proposal"]["unit"] != "%"
    else:
        invalid(first, bound(bad, *controls))
    assert first.state["trial"]["rule"] == digest(first.state["proposal"])
    if mutation != "unit":
        rejected_turn = await app.start(text=BASE+EITHER, actions=[bound(bad, *controls)]*5)
        failed(rejected_turn)
        assert not app.reads and steps(rejected_turn) == ["repair"]*5


@pytest.mark.asyncio
async def test_even_equal_trial_values_require_a_real_decision(app):
    normal = rows(score=[6, 8, 4, 6, 6, 4])
    first = await app.start(alternatives(), text=BASE+EITHER, data=normal)
    results(first, left=[3, 3], right=[3, 3])
    assert first.state["trial"]["feedback"]["different"] == 0
    assert first.decisions[0]["comparisons"][0]["status"] == "same_observed"
    assert not first.view["question"] and first.offer["confirmed_option"] is None
    later = await app.answer(first, "选择第二个", single(alternatives(), 1), scope="本任务")
    later.offered_only(first, 1)
    assert later.state["answers"][0]["issue_id"] == first.offer["issue_id"]
    assert "secret-code" not in str(app.requests)
    assert len(app.actions) == 2


@pytest.mark.asyncio
async def test_unearned_interview_is_repaired_without_pending_ghosts(app):
    fake = {"question": "分子是否需要排除 flag=X？"}
    done = await app.start(plan(), actions=[fake])
    assert steps(done) == ["repair", "submit"] and not done.view["question"]
    assert not done.decisions and not done.state["notices"]
    done.charge(0)
    results(done, left=[3], right=[3])


@pytest.mark.asyncio
async def test_rewording_fact_and_evidence_request_cannot_decide_policy(app):
    first = current = await boundary(app)
    changed = dict(alternatives(), question="边界分数的记录在分母里要算吗？")
    for kind, text in (("fact", "实测有两条这样的记录"), ("unspecified", "还没有想好"),
                       ("need_evidence", "请先核对记录")):
        current = await app.answer(current, text, changed, kind=kind)
        same_question(first, current)
        assert app.reads[0]["status"] == "reused" and not app.reads[0]["dispatched"]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"issue_id": "stale"}, {"scope": "left"}, {"response": "暂不决定"}, {"answer_kind": "unspecified"},
    {"response": "我也不知道"}, {"response": "仅本期选择第二个", "scope": "仅本期"},
])
async def test_scope_partial_and_unbound_answer_do_not_decide(app, options):
    first = await boundary(app)
    if "issue_id" in options:
        request = app.flow.request(first, "选第二个", issue_id=options["issue_id"])
        calls = len(app.flow.transport.requests)
        async with app.flow.sessions() as session:
            with pytest.raises(Refusal) as error:
                await learning.respond(session, app.flow.actor, first.view["id"], request)
            assert error.value.code == "stale_issue" and len(app.flow.transport.requests) == calls
            assert learning.view(await learning.study(session, app.flow.actor, first.view["id"])) == first.view
        return
    later = await app.answer(first, options.get("response", "选第二个"), alternatives(),
                             kind=options.get("answer_kind", "decision"), scope=options.get("scope", ""))
    same_question(first, later)


@pytest.mark.asyncio
async def test_rejected_alternative_cannot_replace_choice_or_be_resent_for_review(app):
    first = await boundary(app)
    incorrect = single(alternatives(), 1)
    expected = claim("right", atom("score", "ge", 5), "score>=5")
    invalid(first, bound(incorrect, expected))
    held = await app.answer(first, "选第一项", alternatives(), actions=[bound(incorrect, expected)] * 2)
    assert steps(held) == ["repair", "repair", "submit"]
    same_question(first, held)
    assert held.view["resources"]["used"]["trials"] == 1
    failed_choice = await app.answer(held, "仍选第一项", actions=[bound(incorrect, expected)]*5)
    failed(failed_choice)
    assert not app.reads and failed_choice.view["resources"]["used"]["trials"] == 1


@pytest.mark.asyncio
async def test_zero_interview_and_zero_step_limits(app, monkeypatch):
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_INTERVIEWS", "0")
    first = await app.start(alternatives(), text=BASE+EITHER)
    assert first.state["inquiry"]["stop"] == "interview_limit"
    first.charge(0)
    results(first, left=[3, 3], right=[3, 2])
    calls = len(app.flow.transport.requests)
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_TURNS", "0")
    assert learning_turn.limits()["steps"] == 0
    async with app.flow.sessions() as session:
        request = app.flow.request(first, "继续", kind="fact")
        with pytest.raises(Refusal) as exc:
            await learning.respond(session, app.flow.actor, first.view["id"], request)
        assert exc.value.code == "turn_budget"
    assert len(app.flow.transport.requests) == calls and not first.view["question"]
    # The turn ceiling is an earlier gate. Exhaust just the current step after
    # a successful reservation and require the real dispatch guard to fire.
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_TURNS", "8")
    original = learning_turn.Turn.invoke
    attempts = []

    async def exhausted(turn, model, messages):
        assert turn.record and turn.resources["remaining"]["steps"] > 0
        assert turn.steps_left > 0 and not turn.usage["models"]
        attempts.append(turn.action_id)
        turn.steps_left = 0
        return await original(turn, model, messages)

    monkeypatch.setattr(learning_turn.Turn, "invoke", exhausted)
    async with app.flow.sessions() as session:
        body = request.model_copy(update=dict(request_id=new_id()))
        with pytest.raises(Refusal) as exhausted_step:
            await learning.respond(session, app.flow.actor, first.view["id"], body)
        refusal = exhausted_step.value
        assert refusal.code == "step_budget" and attempts == [refusal.details["action"]]
        assert refusal.details["outcome"] == "failed" and len(app.flow.transport.requests) == calls
        action = await session.get(learning_turn.Action, attempts[0], populate_existing=True)
        assert action.status == "failed" and action.slot is None
        assert not action.usage["models"] and not action.usage["reads"]
        unchanged = await learning.study(session, app.flow.actor, first.view["id"], first.view["revision"])
        assert unchanged.learning_head == first.event["head"] and not learning.view(unchanged)["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_probe_before_question_and_no_unauthorized_feedback(app):
    direct = {"question": "flag 实际有哪些编码取值？"}
    data = rows(flag=["X", "A", "B", "secret-code", "B", "A"])
    for grant in (False, True):
        item = await app.start(plan(), actions=[direct, profile("flag")], data=data, share=grant)
        attempt, = item.view["probes"]
        assert attempt["args"] == dict(table="T1", columns=["flag"])
        assert not item.view["question"] and item.view["resources"]["used"]["probes"] == int(grant)
        assert attempt["status"] == ("observed" if grant else "permission")
        assert ("secret-code" in str(app.requests[-1])) == grant
        assert ("receipts" in attempt) == grant
        assert all("secret-code" not in str(messages) for messages, turn in zip(app.requests[-1], app.trace)
                   if turn.get("stage") == "independent")


@pytest.mark.asyncio
async def test_real_harness_menu_includes_bounded_retrieval_and_check_tools(app):
    result = await app.start(plan(), actions=[retrieve(query="分母"), profile("score")], share=True)
    assert steps(result) == ["retrieve", "profile", "submit"]
    assert app.context["步数上限"] == 5 and result.view["resources"]["used"]["retrievals"] == 1
    assert probe(result)["score"]["distinct"] == 4
    assert [r["kind"] for r in app.reads] == ["probe", "trial"]


@pytest.mark.asyncio
async def test_automatic_trial_refusal_and_no_stale_trial(app, monkeypatch):
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_READS", "1")
    first = await app.start(plan())
    assert first.view["resources"]["remaining"]["reads"] == 0
    current = await app.answer(first, "补充原文说明", plan(), kind="fact")
    assert not current.view.get("trial") and not app.reads
    assert any(g["reason"] == "trial_missing" for g in current.state["inquiry"]["gaps"])
    assert "private-error" not in str(app.requests)
    async with app.flow.sessions() as session:
        with pytest.raises(Refusal) as exhausted:
            await trials.trial(session, app.flow.actor, current.view["id"], trials.Trial(revision=2, request_id=new_id()))
        assert exhausted.value.code == "read_budget"
        attempt, = [a for a in await learning_turn.actions(session, app.flow.actor)
                    if a["action"] == exhausted.value.details["action"]]
        assert attempt["status"] == "failed" and attempt["usage"]["failure"] == "read_budget"
        assert not attempt["usage"]["reads"] and not attempt["usage"]["models"]
        assert attempt["counts"]["read_dispatches"] == attempt["counts"]["queries"] == 0

    # The first physical query returns. Fail at the boundary of the second
    # source while its automatic trial still has a read allowance.
    flow = app.flow
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_READS", "2")
    baseline = await app.start(plan(), separate=True)
    assert baseline.view["resources"]["remaining"]["reads"] == 1
    assert len(baseline.state["trial"]["receipts"]) == 2
    updated = plan()
    updated["variants"][0]["right"]["where"]["values"] = [7]
    original = learning.TrialMeter.begin
    failures = []

    async def fail_second(meter, coordinate, **kwargs):
        if meter.receipts:
            returned, = meter.receipts
            assert returned["rows"] == 6 and returned["query_id"] != coordinate
            failures.append(OSError("private-error"))
            raise failures[-1]
        return await original(meter, coordinate, **kwargs)

    before = len(flow.transport.requests)
    with monkeypatch.context() as scoped:
        scoped.setattr(learning.TrialMeter, "begin", fail_second)
        with pytest.raises(Refusal) as refusal:
            await app.answer(baseline, "分母改为 score>=7", kind="correction", actions=[updated])
    assert len(failures) == 1 and refusal.value.__context__ is failures[0]
    assert str(failures[0]) == "private-error" and refusal.value.code == "trial_read_failed"
    assert "private-error" not in str(refusal.value.wire())
    assert len(flow.transport.requests) == before+1
    uid = baseline.view["id"]
    async with flow.sessions() as session:
        record, = [a for a in await learning_turn.actions(session, flow.actor)
                   if a["action"] == refusal.value.details["action"]]
        assert record["study"] == uid and record["status"] == "failed"
        read, = record["usage"]["reads"]
        assert read["planned"] == 2 and read["kind"] == "trial" and read["status"] == "refused"
        assert read["code"] == "trial_read_failed" and not read["adopted"] and not read["complete"]
        counts = record["counts"]
        assert counts["read_refused"] == counts["read_dispatches"] == counts["queries"] == counts["receipts"] == 1
        assert counts["rows"] == 6 and counts["adopted_rows"] == counts["read_unknown"] == 0
        row = await learning.study(session, flow.actor, uid, baseline.view["revision"])
        assert row.state["learning_events"] == baseline.events and not learning.view(row)["progress"]["can_submit"]
        assert "private-error" not in str(record)

    # The failed read spent the last allowance. A new proposal has no
    # matching trial and must not inherit the former calculation.
    body = flow.request(baseline, "分母改为 score>=7", kind="correction").model_copy(update={"request_id": new_id()})
    flow.script(updated)
    async with flow.sessions() as session:
        with active.without_hints():
            revised = await learning.respond(session, flow.actor, uid, body)
        assert not revised["progress"]["can_submit"] and not revised.get("trial")
        assert revised["resources"]["remaining"]["reads"] == 0
        assert revised["resources"]["used"]["read_refused"] == 1
        assert revised["resources"]["used"]["queries"] == 3
        assert revised["resources"]["used"]["retries"] == 1
        assert revised["proposal"]["variants"][0]["right"]["where"] == [[atom("score", "ge", 7)]]
        saved = await learning.study(session, flow.actor, uid, revised["revision"])
        assert not saved.live_signature and "trial" not in saved.state
        assert saved.state["learning_events"][:-1] == baseline.events
        assert any(g["reason"] == "trial_missing" for g in saved.state["inquiry"]["gaps"])
        assert "private-error" not in str(revised) and not flow.transport.responses
    assert len(flow.transport.requests) > before+1
    for request in flow.transport.requests:
        assert "private-error" not in str(json.loads(request.content)["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["member_unconfirmed", "null_identity", "population_gap", "unknown_membership"])
async def test_non_observation_and_missing_rows_never_exclude_or_disclose(app, reason):
    data = rows()
    if reason == "null_identity":
        data[0]["node_id"] = None
    elif reason == "unknown_membership":
        data[0]["pool"] = None
    elif reason == "member_unconfirmed":
        data[1]["flag"] = None
    expected = [{k: r[k] for k in IDS} for r in data]
    if reason == "population_gap":
        expected[-1]["node_id"] = "private-row"
    first = await app.start(plan(), data=data, expected=expected)
    result, = first.results
    assert result["issue"]["code"] == ("unknown_membership" if reason == "member_unconfirmed" else reason)
    assert first.state["trial"]["feedback"]["effects"]["complete"] == [False]
    assert not first.view["question"] and not first.decisions
    assert trials.model_feedback(first.state["trial"], share=False) == {"status": "local_only"}
    assert "private-row" not in str(app.requests) and "private-error" not in str(app.requests)
    assert "private-row" not in str(trials.model_feedback(first.state["trial"], share=True))


@pytest.mark.asyncio
async def test_positive_counterexample_specific_to_key_and_authorized_repair(app):
    text = ALL.replace("唯一键 node_id 和 seq。", "唯一键 node_id。可用 seq 作复合键的另一部分。")
    initial = plan()
    initial["fact"]["keys"] = initial["roster"]["keys"] = ["node_id"]
    done = await app.start(plan(), text=text, actions=[initial, menu("fact.identity")], share=True, trial=True)
    assert [r["kind"] for r in app.reads] == ["trial", "probe", "trial"]
    assert all(r["status"] == "received" for r in app.reads)
    assert probe(done)["uniqueness"] == "counterexample" and probe(done)["duplicate_keys"] == 3
    assert done.state["investigations"][0]["purpose"] == "fact.identity"
    assert "duplicate_keys" in str(app.requests[-1][2]) and "private-row" not in str(app.requests)
    results(done, left=[3], right=[3])


@pytest.mark.asyncio
async def test_failed_trial_cannot_be_repaired_by_subtraction(app, monkeypatch):
    data = rows()
    data[0]["work_day"] = "bad-day"
    locate = trials.reader.locate
    actual_dates = []

    def observed(raw, kind, calendar):
        actual_dates.append(raw)
        return locate(raw, kind, calendar)

    with monkeypatch.context() as scoped:
        scoped.setattr(trials.reader, "locate", observed)
        with pytest.raises(Refusal) as malformed:
            await app.start(actions=[plan()], data=data, trial=True)
    assert actual_dates[-1] == "bad-day"
    assert len(app.flow.transport.requests) == 1
    assert malformed.value.code == "bad_business_date"
    assert "bad-day" not in str(app.flow.transport.requests)
    async with app.flow.sessions() as session:
        failure, = await learning_turn.actions(session, app.flow.actor)
        assert failure["action"] == malformed.value.details["action"] and failure["status"] == "failed"
        assert not failure["saved_study"] and failure["usage"]["failure"] == "bad_business_date"
        assert failure["counts"]["queries"] == failure["counts"]["receipts"] == 1
        assert failure["counts"]["rows"] == 12 and not failure["counts"]["adopted_rows"]
        assert "bad-day" not in str(failure)
    # Even if a revised source is readable, removing the required exclusion
    # cannot repair a plan with that exact grounding.
    first = await app.start(plan(), trial=True)
    shorter = plan()
    shorter["variants"][0]["left"]["where"] = None
    original = claim("left", atom("flag", "ne", "X"), "排除 flag=X")
    invalid(first, bound(shorter, original))
    assert first.state["proposal"]["variants"][0]["left"]["where"] and len(app.reads) == 1
    results(first, left=[3], right=[3])
    assert first.state["tables"]["T1"]["source_id"] != failure["usage"]["reads"][0]["queries"][0]["source_id"]
    for request in app.flow.transport.requests:
        assert "bad-day" not in str(json.loads(request.content)["messages"])


@pytest.mark.asyncio
async def test_protect_unchanged_roles_in_correction(app):
    first = await app.start(plan())
    update = plan()
    update["variants"][0]["right"]["where"] = atom("score", "gt", 6)
    tampered = dict(update, axes={"memo": "附加分组"})
    done = await app.answer(first, "分母改为 score>6", update, kind="correction", scope="right.score")
    for key in ("name", "unit", "axes", "fact", "roster"):
        assert done.state["proposal"][key] == first.state["proposal"][key]
    assert done.results[0]["inputs"]["left"] == first.results[0]["inputs"]["left"]
    assert done.results[0]["inputs"]["right"]["support"] == 1
    damaged(done, lambda state: state["proposal"].update(axes=tampered["axes"]))


@pytest.mark.asyncio
async def test_invalidated_evidence_or_actor_cannot_reuse_history(app):
    first = await app.start(plan())
    calls = len(app.flow.transport.requests)
    async with app.flow.sessions() as session:
        for key in ("materials", "actor"):
            row = await learning.study(session, app.flow.actor, first.view["id"])
            session.expunge(row)
            if key == "materials":
                row.state["materials"] = row.state["materials"].replace("flag=X", "flag=Y")
            else:
                row.actor_id = "someone-else"
            await learn_signing.authenticate(session, row, app.flow.actor)
            assert row.learning_head is None and row.learning_gap == "invalid_history"
    assert len(app.flow.transport.requests) == calls


@pytest.mark.asyncio
async def test_long_unread_range_remains_retrievable_and_checked_independently(app):
    text = BASE + RULE + ("记录为说明文字。" * 1750) + "分母排除 memo=K。"
    probe_at = len(text) - 9
    requested = plan(issues=[dict(slot="right.memo", kind="material", quote="分母排除 memo=K。")])
    first = await app.start(requested, text=text, actions=[retrieve(probe_at)])
    assert 0 < app.context["未展示起点"] < probe_at
    assert "memo=K" not in str(app.context) and "memo=K" in str(app.requests[-1][1])
    assert len(json.dumps(app.context, ensure_ascii=False)) < 11000
    assert first.view["retrievals"][0]["offset"] == probe_at
    coordinates(first, "分母排除 memo=K。")
    invalid(first, bound(requested, claim("right", atom("memo", "ne", "K"), "memo=K")))
    pending(first)


@pytest.mark.asyncio
async def test_unsupported_temporal_scope_cannot_be_silently_dropped(app):
    period = "2025年起生效。"
    scope = dict(slot="scope", kind="material", quote=period)
    requirement = dict(slot="scope", kind="requirement", quote=period)
    first = await app.start(bound(plan(issues=[scope]), requirement), text=ALL+period)
    coordinates(first, period)
    assert first.state["grounding"]["claims"][0]["slot"] == "scope"
    assert first.state["notices"][0]["quote"] == period
    assert gap(first, "unverified_notice") == ["notices[0]"]
    assert not first.view["question"] and first.results[0]["proof"]["expected"] == 6
    invalid(first, bound(plan(), dict(requirement, quote="2024年起生效。")))


@pytest.mark.asyncio
async def test_two_decisions_are_not_closed_by_one_partial_response(app):
    left_line, right_line = "分子是否排除 flag=X 待定", "分母是否排除 score=5 待定"
    text = BASE + left_line + "。" + right_line + "。"
    notices = [dict(slot="left.flag", quote=left_line), dict(slot="right.score", quote=right_line)]
    versions = []
    for keep, count in ((False, False), (True, False), (False, True), (True, True)):
        v = option(quote=left_line+"。"+right_line)
        v.update(population=None, meaning=f"分子保留{keep} 分母保留{count}")
        v["left"]["where"] = atom("flag", "present", "X") if keep else atom("flag", "ne", "X")
        v["right"]["where"] = atom("score", "present", 5) if count else atom("score", "ne", 5)
        for part in ("left", "right"):
            if v[part]["where"]["op"] == "present":
                v[part]["where"]["values"] = []
        versions.append(v)
    first = await app.start(plan(variants=versions, question="分子应排除 flag=X 吗？", issues=notices), text=text)
    assert len(first.decisions) == 2 and LEFT in first.view["question"]
    first.charge(1)
    narrowed = plan(variants=versions[0::2], question="分母应排除 score=5 吗？", issues=notices[1:])
    after = await app.answer(first, "分子排除 flag=X，分母暂不决定", narrowed, scope="left.flag")
    after.charge(2)
    assert RIGHT in after.view["question"] and LEFT not in after.view["question"]
    assert after.offer["issue_id"] != first.offer["issue_id"]
    assert [d["position"] for d in after.decisions] == [RIGHT]
    assert after.state["notices"][0]["quote"] == right_line
    results(after, left=[5, 5], right=[5, 6])


@pytest.mark.asyncio
async def test_new_targeted_counterstatement_reopens_decided_issue_only_once(app):
    first = await boundary(app)
    selected = await app.answer(first, "第一项", single(alternatives(), 0))
    selected.offered_only(first, 0)
    conflict = "另一份资料的分母规定 score>7。"
    # Treat an additional source as a supplement. A changed trial is needed
    # for a new question, and the now identical contrast is charged once.
    revised = alternatives()
    revised["variants"][1]["right"]["where"] = atom("score", "gt", 7)
    after = await app.answer(selected, conflict, revised, kind="fact", scope="right.score")
    assert after.contrast(RIGHT)["question_id"] != first.contrast(RIGHT)["question_id"]
    assert RIGHT in after.view["question"]
    results(after, left=[3, 3], right=[3, 1])
    again = await app.answer(after, conflict, revised, kind="fact", scope="right.score")
    again.charge(2)
    assert not again.view["question"] and again.state["inquiry"]["stop"] == "already_asked"
    assert again.results == after.results


@pytest.mark.asyncio
async def test_conflict_discovery_is_independent_of_model_list_and_not_waivable(app):
    other = "另一条当前条款要求总体限定 pool=B"
    text = ALL + other + "。"
    ignore = plan(aside=[dict(quote=other, reason="不想使用")])
    first = await app.start(ignore, text=text)
    coordinates(first, other)
    assert first.state["suggestions"]["aside"] == ignore["aside"]
    required = claim("population", atom("pool", "eq", "B"), "pool=B")
    invalid(first, bound(ignore, required))
    b = deepcopy(ignore)
    b["variants"][0]["population"] = atom("pool", "eq", "B")
    second = await app.start(bound(b, required), text=text)
    results(first, left=[3], right=[3])
    results(second, left=[2], right=[1])
    assert not first.view["question"] and not second.view["question"]

    # Same task, one clause omitted in the first proposal and an independent
    # reply grounded on the other clause. Neither script resolves the conflict.
    from app.tally.host import learn_reextract

    dissent = bound(plan(), required)
    dissent["variants"][0]["population"] = atom("pool", "eq", "B")
    dissent["issues"] = [dict(slot="scope", kind="material", quote=other)]
    paired = await app.start(text=text, actions=[ignore, dissent])
    results(paired, left=[3], right=[3])
    assert [m["stage"] for m in app.trace] == ["proposal", "independent"]
    original, blind = app.requests[-1]
    assert len(blind) == 2 and blind != original
    inputs = json.loads(blind[-1]["content"])
    assert inputs == dict(materials=text, answers=[], catalog=[
        dict(tag=tag, table=table["table"], name=table["name"],
             columns=[[k, table["columns"][k]] for k in table["column_order"]])
        for tag, table in sorted(paired.state["tables"].items())])
    assert "不想使用" not in str(blind)
    record = paired.state["independent_extraction"]
    assert record["task_id"] == paired.view["id"] and record["action_id"] == paired.event["action_id"]
    assert record["status"] == "compared" and record["step"] == 2
    assert paired.state["suggestions"]["aside"] == ignore["aside"]
    async with app.flow.sessions() as session:
        row = await learning.study(session, app.flow.actor, paired.view["id"], paired.view["revision"])
        await learn_signing._independent_receipt(session, row, learn_signing.projection(row)["current"])
    comparison = learn_reextract.review(paired.state)
    assert comparison["status"] == "compared" and len(comparison["pending"]) == 3
    differences = {d["path"]: d for d in comparison["pending"]}
    assert set(differences) == {"grounding.claims", "variants[0].population", "notices"}
    clause, = differences["grounding.claims"]["second"]
    start, end = clause["position"]
    assert text[start:end] == "pool=B" and start == text.index("pool=B")
    population = differences["variants[0].population"]
    assert population["kind"] == "different"
    assert population["first"] == [[atom("pool", "eq", "R")]]
    assert population["second"] == [[atom("pool", "eq", "B")]]
    unresolved = differences["notices"]
    assert unresolved["kind"] == "unresolved" and not unresolved["first"]
    assert unresolved["second"][0]["quote"] == other and not paired.offer["actions"]


@pytest.mark.asyncio
async def test_historical_illustration_does_not_create_current_restriction(app):
    sentence = "旧版示例要求分母排除 memo=H"
    result = await app.start(plan(aside=[dict(quote=sentence, reason="已替代的示例")]), text=ALL+sentence+"。")
    coordinates(result, sentence)
    assert result.state["suggestions"]["aside"][0]["quote"] == sentence
    assert result.options[0]["execution"]["right"]["where"] == [[atom("score", "ge", 5)]]
    results(result, left=[3], right=[3])
    invalid(result, bound(plan(), claim("right", atom("memo", "ne", "H"), sentence)))


@pytest.mark.asyncio
async def test_request_evidence_revalidates_and_trials_current_alternatives(app):
    first = await boundary(app)
    current = await app.answer(first, "请先告诉我会影响哪些对象", alternatives(), kind="need_evidence")
    same_question(first, current)
    assert [r["status"] for r in app.reads] == ["reused"]
    assert current.state["trial"]["receipts"] == first.state["trial"]["receipts"]
    checks = current.state["inquiry"]["checks"]
    assert [c["result"] for c in checks] == [digest(r) for r in first.results]
    assert all(c["complete"] for c in checks)


@pytest.mark.asyncio
async def test_no_authority_from_a_mere_question_or_invented_impact(app):
    msg = {"question": "请您确认一下可以吗？", "issues": [{
        "slot": "right.score", "quote": "score>5", "impact": "改变所有结果", "question": "请您确认一下可以吗？"}]}
    result = await app.start(text=BASE+EITHER, actions=[msg]*5)
    assert result.view["progress"]["status"] == "material" and not result.view["question"]
    assert gap(result, "missing_contrast") and gap(result, "missing_proposal")
    assert not result.decisions and not app.reads and not result.state.get("trial")
    result.charge(0)


@pytest.mark.asyncio
async def test_new_source_and_long_material_resume_advance_read_cursor(app):
    text = ALL + "备注文字没有计算含义。" * 1300
    first = await app.start(plan(), text=text)
    point = app.context["未展示起点"]
    assert point is not None
    advanced = await app.answer(first, "补充一条文字。", plan(), actions=[retrieve(point)], kind="fact")
    assert advanced.view["retrievals"][-1]["offset"] == point
    assert str(point+1900) in str(app.requests[-1][1])
    second = await app.start(plan(), text=text, actions=[retrieve(point+1900)])
    assert second.view["tables"]["T1"]["snapshot_id"] != first.view["tables"]["T1"]["snapshot_id"]
    assert second.view["retrievals"][0]["offset"] > point
    assert second.state["trial"]["receipts"] != first.state["trial"]["receipts"]
    assert app.reads[0]["status"] == "received" and app.reads[0]["dispatched"]


@pytest.mark.asyncio
async def test_opaque_time_role_and_exceptions_need_actual_support(app):
    literal = "例外，分子不得包含 memo=Y 的对象。"
    text = ALL+literal
    exception = dict(claim("left", atom("memo", "ne", "Y"), literal), kind="exception")
    issue = dict(slot="left.memo", quote=literal, kind="material")
    first = await app.start(plan(issues=[issue]), text=text)
    pending(first)
    invalid(first, bound(plan(), exception))
    corrected = plan()
    corrected["variants"][0]["left"]["where"] = {"all": [atom("flag", "ne", "X"), atom("memo", "ne", "Y")]}
    second = await app.start(bound(corrected, exception), text=text,
                             data=rows(memo=["K", "Y", "H", "Y", "K", "H"]))
    results(second, left=[1], right=[3])
    assert second.state["grounding"]["claims"][0]["kind"] == "exception"


@pytest.mark.asyncio
async def test_an_independent_additive_rule_keeps_an_executable_not_equal_sign(app):
    text = "Sum amount when flag!=Q. Unit kg. Unique key node_id and seq. Date work_day."
    v = option(quote=text)
    v.update(population=None, right=None, left=dict(op="sum", field="amount", where=atom("flag", "ne", "Q")),
             meaning="sum eligible amounts")
    evidence = claim("left", atom("flag", "ne", "Q"), "flag!=Q")
    p = plan(name="eligible amount", unit="kg", variants=[v])
    current = await app.start(bound(p, evidence), text=text)
    assert current.results[0]["value"] == "23" and current.results[0]["inputs"]["left"]["support"] == 5
    assert current.options[0]["execution"]["unit"] == "kg"
    coordinates(current, "flag!=Q")
    v["left"]["where"]["op"] = "eq"
    invalid(current, bound(p, evidence))


@pytest.mark.asyncio
async def test_draft_with_no_independent_roster_stops_without_a_trial(app):
    result = await app.start(plan(roster=None))
    assert result.view["progress"]["status"] == "material" and not result.view["question"]
    assert gap(result, "missing_roster") == ["observation"] and "trial" not in result.state
    assert app.reads == [] and result.view["resources"]["used"]["trials"] == 0
    assert result.state["proposal"]["roster"] is None


@pytest.mark.asyncio
async def test_unsupported_code_triggers_targeted_probe_not_a_vote(app):
    text = ALL.replace("排除 flag=X", "排除未确认记录")
    question = {"question": "未确认记录的编码是什么？"}
    result = await app.start(text=text, actions=[profile("flag"), *[question]*4])
    attempt, = result.view["probes"]
    assert attempt["status"] == "permission" and attempt["args"] == {"table": "T1", "columns": ["flag"]}
    assert not app.reads and not result.view["question"] and "trial" not in result.state
    assert "secret-code" not in str(app.requests)
    result.charge(0)


@pytest.mark.asyncio
async def test_already_answered_question_cannot_force_a_second_read_or_interview(app):
    question = plan(question="分子是否排除 flag=X？")
    result = await app.start(question)
    assert len(app.reads) == 1 and not result.view["question"]
    assert gap(result, "missing_contrast") == ["alternatives"]
    result.charge(0)
    results(result, left=[3], right=[3])


@pytest.mark.asyncio
async def test_retry_budget_and_terminal_model_failure_do_not_reuse_live_artifacts(app):
    await interrupted(app, await app.start(plan()), "继续", "unspecified")
    initial = await app.start(plan(), text=ALL+"补充资料。")
    failure = await app.answer(initial, "继续", kind="unspecified", actions=[blocked_tool()]*3)
    failed(failure)
    assert failure.view["audit"]["error"] == "agent_incomplete" and len(app.trace) == 3
    assert not app.trace[0]["adopted"] and not app.reads
    exhausted = await app.answer(failure, "查阅总体", kind="fact", actions=[retrieve(offset=i) for i in range(5)])
    failed(exhausted)
    assert len(app.trace) == 5 and exhausted.view["audit"]["error"] == "agent_incomplete"
    assert exhausted.view["resources"]["used"]["turns"] == 3 and not app.reads
    renewed = await app.answer(exhausted, "补充说明", plan(), kind="fact")
    results(renewed, left=[3], right=[3])
    assert not renewed.view["question"] and renewed.view["resources"]["used"]["turns"] == 4
    assert [len(r) for r in app.requests][2:4] == [3, 5]


@pytest.mark.asyncio
async def test_confirmed_position_and_answer_survive_model_failure(app):
    await interrupted(app, await boundary(app), "第二项", "decision")
    first = await app.start(alternatives(), text=BASE+EITHER+"补充材料。")
    saved = await app.answer(first, "第二项", actions=[blocked_tool()]*3)
    failed(saved)
    assert saved.state["answers"][0]["issue_id"] == first.offer["issue_id"]
    assert saved.events[0]["payload"]["locations"] == first.state["locations"]
    assert saved.events[0]["payload"]["trial"] == first.state["trial"]
    expected = claim("right", atom("score", "gt", 5), "score>5")
    wrong = bound(single(alternatives(), 0), expected)
    current = await app.answer(saved, "仍按第二项", single(alternatives(), 1), actions=[wrong])
    current.offered_only(first, 1)
    assert current.state["answers"][0] == saved.state["answers"][0] and not current.view["question"]
    assert steps(current) == ["repair", "submit"]


@pytest.mark.asyncio
async def test_only_positive_counterexample_is_scoped_to_the_fixed_source(app):
    original = rows()
    original[1]["seq"] = original[0]["seq"]
    result = await app.start(plan(), data=original, share=True, actions=[check_keys()])
    assert result.results[0]["issue"]["code"] == "population_gap"
    assert probe(result)["uniqueness"] == "counterexample" and probe(result)["duplicate_keys"] == 1
    assert result.state["trial"]["feedback"]["effects"]["complete"] == [False]
    later = await app.start(plan(), share=True, actions=[check_keys()])
    assert probe(later)["uniqueness"] == "no_counterexample" and probe(later)["duplicate_keys"] == 0
    assert later.state["trial"]["receipts"] != result.state["trial"]["receipts"]
    assert later.view["tables"]["T1"]["snapshot_id"] != result.view["tables"]["T1"]["snapshot_id"]
    assert later.state["inquiry"]["checks"][0]["scope"] != result.state["inquiry"]["checks"][0]["scope"]
    results(later, left=[3], right=[3])
    assert not later.view["question"] and "private-error" not in str(app.requests)


@pytest.mark.asyncio
async def test_previous_approved_baseline_kept_for_local_change(app):
    marker = "permitted-memo-sample"
    data = rows()
    data[3]["memo"] = marker
    data[1]["node_id"] = "local investigation"
    first = await app.start(plan(), data=data, share=True, actions=[profile("memo")])
    assert [marker, 1] in probe(first)["memo"]["common"]
    keys = sorted((r["work_day"], r["node_id"], str(r["seq"])) for r in data)
    assert (DAY, "local investigation", "2") in keys
    assert first.results[0]["proof"]["keys"] == digest(keys)
    initial = app.requests[-1]
    assert marker not in str(initial[0]) and marker in str(initial[1])
    assert len(initial) == 3 and app.trace[2]["stage"] == "independent"
    assert marker not in str(initial[2])
    update = plan()
    update["variants"][0]["right"]["where"]["values"] = [7]
    later = await app.answer(first, "分母改为 score>=7", update, kind="correction", scope="right.score")
    assert later.events[0]["head"] == first.event["head"]
    for name in ("name", "unit", "axes", "fact", "roster", "types"):
        assert later.state["proposal"][name] == first.state["proposal"][name]
    for name in ("object", "zone", "tables", "source_log"):
        assert later.state[name] == first.state[name]
    assert first.results[0]["inputs"]["right"]["support"] == 3
    results(later, left=[3], right=[1])
    assert "已批准版本" not in app.context and "local investigation" not in str(app.requests)
    assert later.results[0]["proof"]["keys"] == digest(keys)
    assert [step["stage"] for step in app.trace] == ["proposal", "independent"]
    assert not app.context["允许模型读取探查值"] and not later.view["probes"]
    assert all(marker not in str(messages) for messages in app.requests[-1])
    assert len(app.flow.transport.requests) == len(initial) + len(app.requests[-1])
    damaged(later, lambda state: state["proposal"].update(name="renamed"))


@pytest.mark.asyncio
async def test_nontrivial_quote_must_address_an_actual_claim(app):
    unrelated = "无关的讨论没有给出任何说明"
    wrong = bound(plan(variants=[option(quote=unrelated)]), claim("left", atom("memo", "eq", "Y"), unrelated))
    real = claim("left", atom("flag", "ne", "X"), "排除 flag=X")
    first = await app.start(bound(plan(), real), text=ALL+unrelated, actions=[wrong])
    assert steps(first) == ["repair", "submit"] and len(app.reads) == 1
    assert first.state["proposal"]["variants"][0]["quote"] == RULE
    inputs, citation = coordinates(first, real["quote"])
    rejected(inputs, citation, "wrong_value", value=unrelated)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["condition", "identity"])
async def test_whole_structured_flow_fits_in_six_steps_without_another_ask(app, mismatch):
    text = ALL.replace("唯一键 node_id 和 seq。", "唯一键 node_id。也可用 seq 共同标识。")
    bad = plan()
    bad["variants"][0]["left"]["where"] = None
    first = plan()
    first["fact"]["keys"] = first["roster"]["keys"] = ["node_id"]
    actions = [retrieve(query="身份"), profile("node_id", "seq"),
               plan(issues=[{"slot": "left", "kind": "unrecognized"}]),
               (bound(bad, claim("left", atom("flag", "ne", "X"), "排除 flag=X")) if mismatch == "condition"
                else bound(first, identity("T1", "seq", "seq")))]
    current = await app.start(plan(), text=text, actions=actions, share=True, trial=True)
    assert len(app.trace) == len(app.requests[-1]) == 6
    assert app.context["步数上限"] == 5 and app.trace[-1]["stage"] == "independent"
    assert steps(current) == ["retrieve", "profile", "repair", "repair", "submit"]
    assert [r["kind"] for r in app.reads] == ["probe", "trial"] and not current.view["question"]
    assert probe(current)["node_id"]["distinct"] == 3 and probe(current)["seq"]["distinct"] == 2
    results(current, left=[3], right=[3])


async def test_required_exclusion_must_not_be_optional_on_one_disjunction_branch(app):
    a, b = atom("flag", "ne", "X"), atom("memo", "eq", "Y")
    required = [claim("left", a, "排除 flag=X", branch=n) for n in (1, 2)]
    correct = {"any": [a, {"all": [b, a]}]}
    wrong = {"any": [a, b]}
    check = distribution("T1", ["flag", "memo"], where=correct)
    check["args"]["against"] = wrong
    result = await app.start(bound(basic(RULE, correct), *required), actions=[check], share=True)
    assert result.results[0]["value"] == "5"
    assert probe(result)["contrast"] == dict(where_only=0, against_only=1, both=5, neither=0, unknown=0)
    invalid(result, bound(basic(RULE, wrong), *required))


@pytest.mark.asyncio
async def test_draft_can_never_hide_a_named_outstanding_issue_by_omitting_question(app):
    draft = plan(issues=[{"slot": "scope", "quote": "总体限定 pool=R"}])
    result = await app.start(draft)
    results(result, left=[3], right=[3])
    pending(result)
    assert result.state["notices"][0]["slot"] == "scope"
    assert gap(result, "unverified_notice") == ["notices[0]"]


@pytest.mark.asyncio
async def test_an_interview_cannot_be_inferred_from_a_rejected_attempt(app):
    rejected_question = {"question": "分子是否需要排除 flag=X？"}
    result = await app.start(actions=[rejected_question, *[blocked_tool()]*3])
    failed(result)
    assert app.trace[0]["decision"] == "repair" and not app.trace[0]["adopted"]
    assert not app.reads and not result.state["interview_open"]
    result.charge(0)


@pytest.mark.asyncio
async def test_different_explicit_periods_are_limited_not_a_same_scope_vote(app):
    periods = ["2024年总体限定 pool=R", "2025年总体限定 pool=B"]
    text = ALL.replace("总体限定 pool=R", "。".join(periods))
    issues = [dict(slot="scope", quote=line, kind="material") for line in periods]
    result = await app.start(plan(variants=[option(quote=BASE)], issues=issues), text=text)
    pending(result)
    assert not result.decisions and len(gap(result, "unverified_notice")) == 2
    one, two = [coordinates(result, line)[1] for line in periods]
    assert one["position"]["end"] < two["position"]["start"]
    invalid(result, bound(plan(variants=[option(quote=BASE)]),
                          claim("population", atom("pool", "eq", "B"), periods[1])))


@pytest.mark.asyncio
async def test_reply_recall_respects_authorization_of_previous_data(app):
    for prior_permission in (False, True):
        first = await boundary(app, actions=[profile("memo")], share=prior_permission)
        assert ("secret-code" in str(app.requests[-1])) == prior_permission
        after = await app.answer(first, "采用第一项", single(alternatives(), 0))
        after.offered_only(first, 0)
        clue, = app.context["历次补充线索（不属于原文或签认）"]
        assert clue["issue_id"] == first.offer["issue_id"] and clue["response"] == "采用第一项"
        assert not app.context["允许模型读取探查值"] and not app.context["允许模型读取试算摘要"]
        assert "原候选试算差异" not in app.context and "secret-code" not in str(app.requests[-1])
        assert first.state["question"] == after.events[0]["payload"]["question"]


@pytest.mark.asyncio
async def test_decision_distinguishes_two_operators_on_the_same_boundary(app):
    first = await boundary(app)
    strict = single(alternatives(), 1)
    after = await app.answer(first, "正式采用分母 score>5。", strict, scope="right.score")
    after.offered_only(first, 1)
    results(after, left=[3], right=[2])
    invalid(after, bound(strict, claim("right", atom("score", "ge", 5), "score>=5")))


async def test_mentioning_an_excluded_code_does_not_choose_the_inclusion_branch(app):
    quote = "分子只保留 flag=A 或只保留 flag=B，两者择一。"
    choices = [option(quote=quote) for _ in range(2)]
    for v, code in zip(choices, "AB"):
        v["meaning"] = "保留" + code
        v["left"]["where"] = atom("flag", "eq", code)
    p = plan(variants=choices, question="分子保留哪个编码？")
    first = await app.start(p, text=BASE+quote)
    assert LEFT in first.view["question"]
    assert first.results[0]["value"] == first.results[1]["value"]
    assert first.results[0]["inputs"]["left"]["members"] != first.results[1]["inputs"]["left"]["members"]
    later = first
    for text in ("分子排除 flag=A", "见过编码 A"):
        later = await app.answer(later, text, p, kind="unspecified")
        later.charge(1)
        assert later.results == first.results and not later.view["question"]
        assert later.contrast(LEFT)["question_id"] == first.contrast(LEFT)["question_id"]
    changed = await app.answer(later, "分子保留 flag=B", single(p, 1), scope="left.flag")
    changed.offered_only(first, 1)


@pytest.mark.asyncio
async def test_unlabelled_request_for_more_evidence_reopens_action_not_approval(app):
    first = await boundary(app)
    result = await app.answer(first, "我需要更多证据才能决定，请先试算两者的影响。", alternatives(), kind="unspecified")
    same_question(first, result)
    assert len(result.state["inquiry"]["checks"]) == 2
    later = await app.answer(result, "无需更多证据，我选择第二项", single(alternatives(), 1))
    later.offered_only(first, 1)
    assert [a["answer_kind"] for a in later.state["answers"]] == ["unspecified", "decision"]


@pytest.mark.asyncio
async def test_later_proposal_cannot_silently_answer_a_request_to_compare(app):
    first = await boundary(app)
    second = await app.answer(first, "请先说明两个方案的实际影响，我才能决定。",
                              single(alternatives(), 1), kind="need_evidence")
    second.offered_only(first, 1)
    assert not second.view["question"] and second.offer["confirmed_option"] is None
    prior = second.events[0]["payload"]
    assert prior["trial"]["feedback"]["results"] == first.results
    assert prior["inquiry"]["decisions"][0]["question_id"] == first.contrast(RIGHT)["question_id"]
    assert second.state["answers"][0]["issue_id"] == first.offer["issue_id"]
    assert len(prior["trial"]["feedback"]["results"]) == 2 and len(second.results) == 1


@pytest.mark.asyncio
async def test_answerable_obligation_retains_its_identity_when_a_redraft_fails(app):
    first = await boundary(app)
    bad = alternatives()
    for v in bad["variants"]:
        v["population"] = None
    bad = bound(bad, claim("population", atom("pool", "eq", "R"), "pool=R"))
    invalid(first, bad)
    held = await app.answer(first, "仍在核对资料。", actions=[bad]*5, kind="fact")
    failed(held)
    assert held.state["answers"][0]["issue_id"] == first.offer["issue_id"]
    assert held.events[0]["payload"]["inquiry"] == first.state["inquiry"]
    chosen = await app.answer(held, "第二项", single(alternatives(), 1))
    chosen.offered_only(first, 1)
    observed = await app.answer(chosen, "抽样观测，分母输入 score=5。", single(alternatives(), 1), kind="fact")
    assert not observed.view["question"] and observed.results == chosen.results
    observed.charge(1)


@pytest.mark.asyncio
async def test_changing_slot_to_goal_does_not_reset_question_history(app):
    initial = dict(alternatives(), issues=[dict(slot="right.score", question=QUESTION, quote=EITHER)])
    first = await boundary(app, initial)
    text = "本指标在下限处是否计入？"
    other = dict(alternatives(), question=text, issues=[dict(slot="goal", question=text, quote=EITHER)])
    second = await app.answer(first, "目前没有更多材料。", other, kind="unspecified")
    same_question(first, second)
    assert [s.state["notices"][0]["slot"] for s in (first, second)] == ["right.score", "goal"]


@pytest.mark.asyncio
async def test_trial_grant_after_counterexample_opens_only_the_failed_key(app):
    text = ALL.replace("唯一键 node_id 和 seq。", "唯一键 node_id。可用 seq 作复合键的另一部分。")
    bare = plan()
    bare["fact"]["keys"] = bare["roster"]["keys"] = ["node_id"]
    first = await app.start(bare, text=text)
    assert first.results[0]["issue"]["code"] == "population_gap" and gap(first, "incomplete_observation")
    assert "duplicate_keys" not in str(app.requests) and "private-row" not in str(app.requests)
    done = await app.answer(first, "请验证键对应。", plan(), actions=[bare, menu("fact.identity")],
                            share=True, trial=True, kind="need_evidence")
    assert [r["status"] for r in app.reads] == ["reused", "received", "received"]
    assert done.state["investigations"][0]["purpose"] == "fact.identity"
    assert probe(done)["duplicate_keys"] == 3 and probe(done)["uniqueness"] == "counterexample"
    assert done.state["proposal"]["fact"]["keys"] == KEYS and not done.view["question"]
    results(done, left=[3], right=[3])


@pytest.mark.parametrize("invert", [False, True])
async def test_enumeration_preserves_all_choice_values_and_the_other_mandatory_condition(app, invert):
    text = "总体仅限 pool=H 或 K 且 flag=Y。" if not invert else "总体排除 pool=H 或 K 且 flag=Y。"
    member = dict(field="pool", op="not_in" if invert else "in", values=["H", "K"])
    retain = atom("flag", "eq", "Y")
    required = [claim("population", test, quote, branch=1) for test, quote in
                ((member, "pool=H 或 K"), (retain, "flag=Y"))]
    data = rows(pool=list("HKJHHB"), flag=list("YYYNYY"))
    correct = {"all": [member, retain]}
    wrong = [dict(all=[dict(member, values=values), retain]) for values in (["H"], ["H", "K", "J"])]
    wrong += [{"any": [member, retain]}, {"any": [correct, member]},
              {"all": [dict(member, op="in" if invert else "not_in"), retain]}]
    comparison = distribution("T1", ["pool", "flag"], where=correct, against=wrong[3])
    result = await app.start(bound(basic(text, None, population=correct), *required), text=text,
                             data=data, share=True, actions=[comparison])
    assert result.results[0]["value"] == str(2 if invert else 3)
    for change in (wrong[0], wrong[1], wrong[2], wrong[4]):
        invalid(result, bound(basic(text, None, population=change), *required))
    invalid(result, bound(basic(text, None, population=wrong[3]), *required, dict(required[1], branch=2)))
    assert probe(result)["contrast"]["against_only"] == (0 if invert else 1)


async def test_distinct_predicate_disjunction_is_not_an_enumeration(app):
    text = "分子计入 pool=H 或 flag=Y。"
    p, q = atom("pool", "eq", "H"), atom("flag", "eq", "Y")
    citations = conditions("left", [[(p, "pool=H")], [(q, "flag=Y")]])
    disjunction, intersection = {"any": [p, q]}, {"all": [p, q]}
    check = distribution("T1", ["pool", "flag"], where=disjunction, against=intersection)
    data = rows(pool=list("HHKKJJ"), flag=list("YNYYNN"))
    current = await app.start(bound(basic(text, disjunction), *citations), text=text, data=data,
                              actions=[check], share=True)
    assert current.results[0]["value"] == "4" and probe(current)["contrast"]["where_only"] == 3
    invalid(current, bound(basic(text, intersection), *citations))


@pytest.mark.asyncio
async def test_unknown_tool_exhausts_repair_allowance_with_individual_receipts(app):
    current = await app.start(actions=[blocked_tool()]*3)
    failed(current)
    assert [row["step"] for row in current.view["audit"]["steps"]] == [1, 2, 3]
    assert steps(current) == ["repair"]*3 and not app.reads
    assert [m["decision"] for m in app.trace] == ["repair", "repair", "refused"]
    assert all(not m["adopted"] and m["diagnostic"]["category"] == "tool_not_found" for m in app.trace)
    for attempt, step in zip(app.trace, current.view["audit"]["steps"], strict=True):
        assert attempt["repair_kind"] == step["repair_kind"] == "protocol"
        for field in ("input_tokens", "output_tokens"):
            assert attempt["diagnostic"][field] == step[field]


@pytest.mark.asyncio
async def test_retired_annotations_do_not_waive_current_conditions_or_authorize_new_literals(app):
    annotation = "旧注释需排除 memo=H"
    text = BASE + RULE.replace("pool=R。", "pool=R，" + annotation + "。")
    normal = plan(variants=[option(quote="总体限定 pool=R")], aside=[dict(quote=annotation, reason="旧注释")])
    required = claim("population", atom("pool", "eq", "R"), "pool=R")
    first = await app.start(bound(normal, required), text=text)
    assert first.state["suggestions"]["aside"] == normal["aside"]
    assert first.options[0]["execution"]["population"] == [[atom("pool", "eq", "R")]]
    invalid(first, bound(normal, claim("population", atom("memo", "ne", "H"), annotation)))
    for mistake in (None, {"all": [atom("pool", "eq", "R"), atom("memo", "ne", "H")]}):
        bad = deepcopy(normal)
        bad["variants"][0]["population"] = mistake
        bad["basis"] = {"population.memo": annotation}
        if mistake is None:
            invalid(first, bound(bad, required))
        else:
            revised = await app.start(bad, text=text)
            assert revised.results[0]["proof"]["population"] == 3
            assert revised.state["trial"]["rule"] != first.state["trial"]["rule"]
            damaged(first, lambda state: state.update(proposal=revised.state["proposal"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("operator,ok", [("ge", False), ("gt", True)])
async def test_a_named_boundary_requires_an_independent_operator_match(app, operator, ok):
    draft = alternatives()
    label = "备选规则，不含端点"
    draft["variants"][int(ok)]["meaning"] = label
    initial = await boundary(app, draft)
    choice = single(draft, int(ok))
    target = claim("right", atom("score", "gt", 5), "score>5")
    assert choice["variants"][0]["right"]["where"]["op"] == operator
    if not ok:
        invalid(initial, bound(choice, target))
        held = await app.answer(initial, label, draft, actions=[bound(choice, target)])
        same_question(initial, held)
        assert steps(held) == ["repair", "submit"]
    else:
        final = await app.answer(initial, label, choice)
        final.offered_only(initial, 1)
        results(final, left=[3], right=[2])


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [
    {"profile": {"columns": ["score"], "table": "T1"}, "question": "?"},
    {"tool": "profile", "args": {"columns": ["score"], "table": "T1"}, "extra": True},
])
async def test_named_calls_are_scoped_to_one_authorized_action_per_step(app, mixed):
    actions = [{"retrieve": [{"query": "范围"}, {"query": "条件"}]}, mixed,
               {"retrieve": [{"query": "分母"}]}, {"profile": [{"columns": ["score"], "table": "T1"}]}]
    result = await app.start(plan(), actions=actions, share=True)
    assert steps(result) == ["repair"]*2 + ["retrieve", "profile", "submit"]
    assert result.view["audit"]["steps"][2]["envelope"] == "named"
    assert [r["kind"] for r in app.reads] == ["probe", "trial"]
    assert result.view["probes"][0]["args"] == {"table": "T1", "columns": ["score"]}
    assert probe(result)["score"]["distinct"] == 4 and len(result.view["retrievals"]) == 1
    from agentlab_harness.dispatch import Dispatch
    assert not Dispatch().named


@pytest.mark.asyncio
async def test_physical_mapping_needs_observations_before_trial(app):
    text = ALL + "pool 和 memo 中按本批取值确定对应列。"
    query = profile("pool", "memo")
    first = await observe(app, query, text=text)
    attempt, = first.view["probes"]
    assert attempt["status"] == "permission" and not app.reads
    assert attempt["args"] == {"table": "T1", "columns": ["memo", "pool"]}
    assert "secret-code" not in str(app.requests)
    next_turn = await app.start(plan(), text=text, actions=[query], share=True)
    assert [r["kind"] for r in app.reads] == ["probe", "trial"]
    summary = probe(next_turn)
    assert "R" in distinct(summary, "pool") and "R" not in distinct(summary, "memo")
    results(next_turn, left=[3], right=[3])


@pytest.mark.parametrize("incomplete,second,permitted", [
    (False, ["A"], True), (True, ["A"], False), (False, ["A", "B"], False)])
@pytest.mark.asyncio
async def test_mapping_requires_a_distinguishing_observation_across_columns(app, incomplete, second, permitted):
    text = "flag 与 memo 中，实际同时包含 A 和 B 的那一列表示状态。"
    first, summary = await mapping(app, text, ["A", "B"], second, incomplete)
    assert dict(summary["flag"]["common"]) == {"A": 3, "B": 1}
    coordinates(first, "实际同时包含 A 和 B")
    competing = distinct(summary, "memo")
    assert (competing is not None and not {"A", "B"}.issubset(competing)) == permitted
    assert {"A", "B"}.issubset(distinct(summary, "flag"))
    if permitted:
        proposed = basic(text, atom("flag", "eq", "B"))
        result = await app.start(proposed, text=text, data=rows(4, flag=list("ABAA"), memo=list("AAAA")),
                                 share=True, actions=[profile("flag", "memo")])
        assert probe(result) == summary and result.results[0]["value"] == "1"


@pytest.mark.asyncio
async def test_axis_dependency_does_not_extend_the_fact_key_or_relax_scope(app):
    text = ALL + "每个对象的分组属性 memo 只有唯一归属。"
    axis = dict(slot="axes.memo", kind="axis", quote="每个对象的分组属性 memo 只有唯一归属", field="memo")
    good = plan(axes={"memo": "组别"})
    observed = await app.start(bound(good, axis), text=text, actions=[check_keys(dependent="memo")], share=True)
    assert probe(observed)["dependency"] == "no_counterexample" and probe(observed)["distinct"] == 6
    assert observed.options[0]["execution"]["fact"]["keys"] == KEYS
    assert observed.state["proposal"]["axes"] == good["axes"]
    results(observed, left=[3], right=[3])
    invalid(observed, bound(plan(), axis))
    duplicate = rows()
    duplicate[0]["seq"] = duplicate[1]["seq"]
    conflict = await app.start(good, data=duplicate, text=text, actions=[check_keys(dependent="memo")], share=True)
    assert probe(conflict)["dependency"] == "counterexample" and probe(conflict)["conflicts"] == 1


@pytest.mark.asyncio
async def test_explicit_policy_options_do_not_require_both_filters_in_each_variant(app):
    source = BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母计数。方案甲：分母仅计 score>=5。方案乙：分母仅计 score>5。"
    proposed = plan(variants=[option("ge", "方案甲：分母仅计 score>=5"), option("gt", "方案乙：分母仅计 score>5")],
                    question=QUESTION)
    claims = [claim("right", v["right"]["where"], v["quote"], variant=i)
              for i, v in enumerate(proposed["variants"], 1)]
    result = await app.start(bound(proposed, *claims), text=source)
    result.charge(1)
    assert RIGHT in result.view["question"] and len(result.contrast(RIGHT)["comparisons"]) == 1
    results(result, left=[3, 3], right=[3, 2])
    for c in claims:
        invalid(result, bound(proposed, dict(c, variant=3-c["variant"])))


@pytest.mark.asyncio
async def test_partition_and_grain_are_not_row_predicates_and_retired_notes_cannot_define_a_rule(app):
    old = "旧报表的批注：只计 score 为7"
    text = ALL + "memo 是分区。每一天同一 node_id 下相同的 seq 计作一项任务。" + old + "。"
    valid = plan(axes={"memo": "位置"}, aside=[dict(quote=old, reason="旧报表")])
    first = await app.start(valid, text=text)
    results(first, left=[3], right=[3])
    assert first.state["proposal"]["fact"]["keys"] == KEYS
    assert first.state["suggestions"]["aside"] == valid["aside"]
    assert first.options[0]["execution"]["right"]["where"] == [[atom("score", "ge", 5)]]
    new = "现行规定只计 memo=G。"
    current = await app.start(dict(valid, issues=[dict(slot="population.memo", quote=new)]), text=text+new)
    pending(current)
    assert current.state["notices"][0]["slot"] == "population.memo"
    invalid(current, bound(valid, claim("population", atom("memo", "eq", "G"), new)))


@pytest.mark.asyncio
async def test_attributed_alternatives_share_only_their_explicit_decision(app):
    result, choice = await attributed(app, "成员建议分母按 score>=5", "另一方主张分母按 amount>=5")
    after = await app.answer(result, "选择第二项", single(choice, 1))
    after.offered_only(result, 1)
    fused = deepcopy(choice)
    both = {"all": [v["right"]["where"] for v in choice["variants"]]}
    fused["variants"][0]["right"]["where"] = both
    # Combining the two changes the execution itself and the selected rows.
    mixed = await app.start(single(fused, 0), text=result.state["materials"])
    results(mixed, left=[3], right=[1])
    assert all(mixed.options[0]["execution"] != o["execution"] for o in result.options)
    damaged(result, lambda state: state.update(proposal=mixed.state["proposal"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("status,values,missing,share", [
    ("review", ["R34", "B1"], 0, True), ("data", ["R34", "R1"], 0, True),
    ("data", ["R34", "B1"], 1, True), ("permission", ["R34", "B1"], 0, False),
    ("data", ["A34", "B1"], 0, True)])
async def test_code_binding_requires_a_unique_material_designation_and_complete_authorized_profile(
        app, status, values, missing, share):
    text = BASE + "总体仅纳入 pool 优先类。优先类指 pool 列中以 R 开头的唯一完整代码。" + RULE.split("。", 1)[1]
    data = rows(2+missing, pool=[*values, *(["R"+"z"*90]*missing)])
    first = await observe(app, profile("pool"), text=text, data=data, share=share)
    assert len(app.reads) == int(share)
    coordinates(first, "优先类指 pool 列中以 R 开头的唯一完整代码")
    if not share:
        assert status == "permission" and first.view["probes"][0]["status"] == "permission"
        assert "R34" not in str(app.requests)
        return
    summary = probe(first)
    assert summary["pool"]["distinct"] == len(values)+missing
    assert {v for v, _ in summary["pool"]["common"]} == set(values)
    observed = distinct(summary, "pool")
    unique = observed is not None and {v for v in observed if v.startswith("R")} == {"R34"}
    assert (status == "review") == unique
    if unique:
        draft = option(quote="总体仅纳入 pool 优先类")
        draft["population"]["values"] = ["R34"]
        current = await app.start(plan(variants=[draft]), text=text, data=data, share=True, actions=[profile("pool")])
        assert probe(current) == summary and current.results[0]["proof"]["population"] == 1
        assert current.options[0]["execution"]["population"] == [[atom("pool", "eq", "R34")]]
    else:
        assert status == "data" and not first.state.get("trial")


async def test_an_opinion_cannot_waive_an_adjacent_mandatory_comparison(app):
    text = "一人认为 score 至少 4，同时正式规定 amount>3。"
    given, required = atom("score", "ge", 4), atom("amount", "gt", 3)
    proposal = basic(text, required, aside=[dict(quote="一人认为 score 至少 4", reason="个人意见")])
    evidence = claim("left", required, "正式规定 amount>3")
    current = await app.start(bound(proposal, evidence), text=text)
    assert excluded(current) == [[required]] and current.results[0]["value"] == "3"
    assert current.state["suggestions"]["aside"] == proposal["aside"]
    invalid(current, bound(basic(text, given), evidence))
    invalid(current, bound(basic(text, None), evidence))


@pytest.mark.parametrize(("one", "two", "extra", "expected"), [
    (["A", "B"], ["A"], 0, "flag"), (["A", "B"], ["A"], 1, None),
    (["A"], ["D"], 0, None), (["A", "B"], ["B", "A"], 0, None),
    (["AA", "B"], ["A", "B"], 0, "memo")])
async def test_mapping_evidence_starts_with_the_declared_set_and_never_infers_it_from_observations(app, one, two, extra, expected):
    text = "实际同时出现 A 和 B 的列才可以在 flag 与 memo 中选用。"
    first, summary = await mapping(app, text, one, two, extra)
    coordinates(first, "同时出现 A 和 B")
    columns = {key: distinct(summary, key) for key in ("flag", "memo")}
    candidates = [k for k, v in columns.items() if v is not None and {"A", "B"}.issubset(v)]
    if expected:
        assert candidates == [expected] and all(v is not None for v in columns.values())
    else:
        assert len(candidates) != 1 or columns["memo"] is None
    partial = await observe(app, profile("flag"), text=text, share=True, data=rows(len(one), flag=one))
    assert set(probe(partial)) == {"flag"} and "memo" not in probe(partial)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, quota, outcome", [
    ("分母的资格规则应如何认定？", 1, "interview"),
    ("分母的资格规则应如何认定？", 0, "budget"),
    ("分子是否要排除 flag=X？", 1, "semantic"),
    ("请确认一下", 1, "semantic")])
async def test_unexecutable_policy_choice_is_a_question_only_when_authority_is_actually_missing(
        app, monkeypatch, prompt, quota, outcome):
    declaration = "总体限定 pool=R。分子计数，排除 flag=X。分母计数。"
    text = BASE + declaration + "分母仅纳入有效对象。分母资格定义尚未确认。"
    monkeypatch.setenv("AGENTLAB_TALLY_LEARNING_INTERVIEWS", str(quota))
    v = option(quote=declaration)
    v["right"]["where"] = None
    incomplete = plan(variants=[v], question=prompt, issues=[dict(slot="right", quote="分母资格定义尚未确认")])
    result = await app.start(incomplete, text=text)
    pending(result)
    assert result.state["proposal"]["question"] == prompt and not result.decisions
    assert gap(result, "missing_contrast") == ["alternatives"]
    result.charge(0)
    if outcome in ("interview", "budget"):
        # A separately supplied and measured contrast tests both quota settings.
        controlled = await app.start(dict(alternatives(), question=prompt), text=BASE+EITHER)
        controlled.contrast(RIGHT)
        controlled.charge(quota)
        assert bool(controlled.view["question"]) == (outcome == "interview")
        if not quota:
            assert controlled.state["inquiry"]["stop"] == "interview_limit"
    else:
        assert outcome == "semantic" and not result.view["question"]


@pytest.mark.asyncio
async def test_missing_explicit_comparison_is_not_a_licence_to_interview(app):
    text = ALL + "分母的业务依据仍待确认。"
    missing = option()
    missing["right"]["where"] = None
    incomplete = plan(variants=[missing], question="分母是否需要限制 score？")
    explicit = claim("right", atom("score", "ge", 5), "score>=5")
    result = await app.start(text=text, actions=[bound(incomplete, explicit)]*5)
    failed(result)
    assert not app.reads and steps(result) == ["repair"]*5
    result.charge(0)
    invalid(result, bound(incomplete, explicit))


@pytest.mark.asyncio
async def test_absent_selection_is_not_permission_to_combine_suggested_rules(app):
    sentence = "成员建议分母同时限制 amount>=6，其他人尚未确认。"
    text = ALL + sentence
    draft = plan(issues=[dict(slot="right.amount", quote=sentence)])
    draft["variants"][0]["right"]["where"] = {"all": [atom("score", "ge", 5), atom("amount", "ge", 6)]}
    mixed = await app.start(draft, text=text)
    pending(mixed)
    assert mixed.state["notices"][0]["slot"] == "right.amount"
    original = await app.start(plan(aside=[dict(quote=sentence, reason="未决建议")]), text=text)
    results(original, left=[3], right=[3])
    results(mixed, left=[3], right=[1])
    assert mixed.options[0]["execution"] != original.options[0]["execution"]


async def test_reference_index_supports_qualified_codes_and_scopes_explicit_punctuation_names(app):
    for label, prefix in [("星号", "*"), ("横线", "横线"), ("“星号”", "星号"), ("+", "+")]:
        text = f"分母只计 flag 高优且有效的记录。另有说明，高优是 flag 栏中以{label}开头的完整编码。"
        code = prefix+"A4"
        data = rows(3, pool=["R"]*3, flag=[code, "A"+prefix, "A"])
        v = option(quote="分母只计 flag 高优且有效的记录")
        v["right"]["where"] = atom("flag", "eq", code)
        proof = claim("right", v["right"]["where"], text)
        result = await app.start(bound(plan(variants=[v]), proof), text=text, data=data,
                                 share=True, actions=[profile("flag")])
        assert {x for x in distinct(probe(result), "flag") if x.startswith(prefix)} == {code}
        results(result, left=[3], right=[1])
        coordinates(result, label)
        invalid(result, bound(plan(variants=[v]), dict(proof, values=[prefix])))
        uncertain = text.replace("高优是", "不确定高优是")
        held = await app.start(plan(variants=[v], issues=[dict(slot="right.flag", quote=uncertain)]),
                               text=uncertain, data=data)
        pending(held)
        invalid(held, bound(plan(variants=[v]), proof))


@pytest.mark.parametrize("limit, op, value", [("严格大于九次", "gt", "9"), ("低于二十一", "lt", "21"),
                                                ("不少于八", "ge", "8"), ("为七", "eq", "七")])
async def test_textual_comparisons_preserve_operator_and_codes(app, limit, op, value):
    text = "score " + limit + "才有效。"
    values = ["七", "7", "七次", "十七"] if op == "eq" else [8, 9, 10, 21]
    rule = atom("score", op, value if op == "eq" else int(value))
    requirement = claim("left", rule, limit)
    result = await app.start(bound(basic(text, rule), requirement), text=text, data=rows(4, score=values))
    assert result.results[0]["value"] == {"eq": "1", "gt": "2", "lt": "3", "ge": "4"}[op]
    assert excluded(result) == [[rule]]
    coordinates(result, limit)
    wrong = dict(rule, op={"eq": "ne", "gt": "ge", "lt": "le", "ge": "gt"}[op])
    invalid(result, bound(basic(text, wrong), requirement))


async def test_literal_delimiters_and_the_following_noun_do_not_extend_unquoted_values(app):
    for word, expected in (("真", "真"), ("“真的词”", "真的词")):
        text = f"只计 pool 为西或东、同时 flag 为{word}的数据。"
        side = dict(field="pool", op="in", values=["西", "东"])
        literal = atom("flag", "eq", expected)
        data = rows(5, pool=["西", "东", "北", "东", "西"],
                    flag=[expected, expected, expected, expected+"的数据", word+"的"])
        rule = {"all": [side, literal]}
        claims = [claim("left", side, "西或东"), claim("left", literal, word)]
        result = await app.start(bound(basic(text, rule), *claims), text=text, data=data)
        assert result.results[0]["value"] == "2" and excluded(result) == [[side, literal]]
        invalid(result, bound(basic(text, rule), claims[0], dict(claims[1], values=[expected+"的数据"])))


@pytest.mark.asyncio
async def test_choice_by_source_attribution_and_explicit_withdrawal(app):
    initial, choices = await attributed(app, "甲组建议分母按 score>=5", "乙组主张分母按 amount>=5")
    chosen = await app.answer(initial, "采纳乙组的意见", single(choices, 1), scope="right.amount")
    chosen.offered_only(initial, 1)
    assert chosen.state["proposal"]["variants"][0]["quote"] == "乙组主张分母按 amount>=5"
    reopened = await app.answer(chosen, "撤回前次决定。", choices, kind="correction")
    assert reopened.results == initial.results and not reopened.view["question"]
    assert reopened.contrast(RIGHT)["question_id"] == initial.contrast(RIGHT)["question_id"]
    for reply in ["采纳未知组的意见", "采纳乙组的意见，分母按 score>=5", "不赞成乙组的意见"]:
        second = choices["variants"][1]
        attempt = plan(variants=[dict(second, quote=reply)])
        invalid(reopened, attempt)
        reopened = await app.answer(reopened, reply, choices, actions=[attempt])
        assert steps(reopened) == ["repair", "submit"] and reopened.results == initial.results
        reopened.charge(1)


@pytest.mark.asyncio
async def test_a_named_qualification_requires_the_actual_predicate_not_a_column_disclaimer(app):
    text = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入合格的对象。"
            "目录字段含 score 和 flag，不含合格标志位。score 严格大于五次才合格。")
    required = claim("right", atom("score", "gt", 5), "score 严格大于五次才合格")
    right, wrong = [plan(variants=[option(op, quote="分母只纳入合格的对象")]) for op in ("gt", "ge")]
    item = await app.start(bound(right, required), text=text, actions=[bound(wrong, required)])
    assert steps(item) == ["repair", "submit"] and len(app.reads) == 1
    results(item, left=[3], right=[2])
    invalid(item, bound(wrong, required))
    changed = text.replace("目录字段含", "计入记录有")
    notice = dict(slot="right", quote="计入记录有 score 和 flag，不含合格标志位")
    held = await app.start(dict(right, issues=[notice]), text=changed)
    pending(held)
    assert "合格标志位" not in held.state["tables"]["T1"]["columns"]
    invalid(held, bound(right, dict(required, quote="目录字段含 score 和 flag")))


async def test_a_leading_choice_marker_is_an_observation_without_invented_options(app):
    text = "二者择一。总体限定 pool=R。"
    required = atom("pool", "eq", "R")
    proposal = basic("总体限定 pool=R", None, population=required, question="二者择一")
    current = await app.start(bound(proposal, claim("population", required, "pool=R")), text=text)
    coordinates(current, "二者择一")
    assert len(current.options) == 1 and not current.decisions and not current.view["question"]
    assert gap(current, "missing_contrast") == ["alternatives"]
    assert current.results[0]["value"] == "4"


async def test_enumeration_distinguishes_union_of_branches_from_intersection_of_atoms(app):
    text = "总体仅限 pool=H 或 K。"
    h, k = atom("pool", "eq", "H"), atom("pool", "eq", "K")
    either = dict(field="pool", op="in", values=["H", "K"])
    data = rows(pool=list("HHKKJB"))
    for expression, count in (({"any": [h, k]}, 4), (either, 4), ({"all": [h, k]}, 0),
                              ({"all": [either, h]}, 2), ({"any": [{"all": [either, h]}, k]}, 4)):
        check = distribution("T1", ["pool"], where=expression, against=either)
        current = await app.start(basic(text, None, population=expression), text=text,
                                  actions=[check], data=data, share=True)
        assert probe(current)["matched"] == count
        assert probe(current)["contrast"]["against_only"] == 4-count
        assert probe(current)["contrast"]["where_only"] == probe(current)["unknown"] == 0
        if count:
            assert current.results[0]["value"] == str(count)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["complete", "missing", "inverted", "other_role", "weakened", "unresolved"])
async def test_an_action_defined_by_a_separate_code_is_required_on_every_qualifying_branch(app, mutation):
    source = "分子只计 flag 不为 X 且未封存的项。"
    text = BASE + "总体限定 pool=R。" + source + "分母只计 score>=5。"
    if mutation != "unresolved":
        text += "未封存指 memo 栏为“可用”。"
    draft = option(quote=source)
    a = draft["left"]["where"]
    b = atom("memo", "ne" if mutation == "inverted" else "eq", "可用")
    if mutation == "other_role":
        draft["right"]["where"] = {"all": [draft["right"]["where"], b]}
    elif mutation not in ("missing", "unresolved"):
        draft["left"]["where"] = {"any" if mutation == "weakened" else "all": [a, b]}
    data = rows(memo=["可用", "可用", "已封存", "可用", "可用", "可用"])
    memo = atom("memo", "eq", "可用")
    both = [claim("left", a, source, branch=1), claim("left", memo, "未封存指 memo 栏为“可用”。", branch=1)]
    p = bound(plan(variants=[draft]), *both)
    if mutation == "complete":
        current = await app.start(p, text=text, data=data)
        results(current, left=[2], right=[3])
        assert excluded(current) == [[a, memo]]
        for snippet in ("未封存的项", "可用"):
            coordinates(current, snippet)
    else:
        failed_proposal = await app.start(actions=[p]*5, text=text, data=data)
        failed(failed_proposal)
        invalid(failed_proposal, p)
        assert not app.reads and steps(failed_proposal) == ["repair"]*5


async def test_source_linking_uses_literals_and_requires_an_independent_predicate_occurrence(app):
    ambiguous = "记录须满足入册且未归档的要求。未归档为档位新。"
    missing = await observe(app, text=ambiguous)
    assert "档位" not in missing.state["tables"]["T1"]["columns"]
    definition = "未归档为档位新。"
    usage = "分母仅计完成且未归档的记录。"
    text = "原版说明。" + definition + usage
    draft = option(quote=usage)
    draft["right"]["where"] = rule = atom("档位", "eq", "新")
    evidence = [claim("right", rule, quote) for quote in (definition, usage)]
    current = await app.start(bound(plan(variants=[draft]), *evidence), text=text, data=rows(档位=list("新旧旧新新新")))
    results(current, left=[3], right=[2])
    a, b = [coordinates(current, q)[1] for q in (definition, usage)]
    assert a["position"]["end"] == b["position"]["start"]
    assert [c["slot"] for c in current.state["grounding"]["claims"]] == ["right.档位"]*2
    historical = "旧版说明未归档为档位新。"
    held = await app.start(plan(variants=[draft], issues=[dict(slot="right.档位", quote=historical)]),
                           text=historical+usage, data=rows(档位=list("新旧旧新新新")))
    pending(held)
    invalid(held, bound(plan(variants=[draft]), dict(evidence[0], start=a["position"]["start"])))


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,selected", [
    ("这次我方选择夜班组的意见，按该意见执行。", True),
    ("此次讨论决定选择夜班组的意见，今后沿用。", True),
    ("这次签发选择夜班组的意见，今后沿用。", True),
    ("这次评议选择夜班组的意见。", True),
    ("本次仅举例选择夜班组的意见。", False),
    ("这次选择夜班组的意见，但稍后再作决定。", False),
    ("这次已决定采纳夜班组的意见。", True),
    ("这次有人建议选择夜班组的意见。", False),
    ("这次暂不选择夜班组的意见。", False),
    ("本次听说会上选择夜班组的意见。", False),
    ("主管本次决定采纳夜班组的建议。", True),
    ("这次不选择夜班组的意见。", False),
    ("如果本次选择夜班组的意见，能否先比较后果？", False),
    ("听说主管选择夜班组的意见。", False),
    ("考虑选择夜班组的意见。", False),
    ("这次我方选择夜班组的意见，但分母按日班>=4。", False),
])
async def test_scoped_choice_refers_to_speaker_not_the_field_in_their_name(app, reply, selected):
    clauses = ("日班组建议分母按日班>=4", "夜班组主张分母按夜班>=4")
    source = BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母计数。" + "；".join(clauses) + "。两者择一。"
    variants = []
    for name, sentence in zip(["日班", "夜班"], clauses):
        opt = option(quote=sentence)
        opt.update(meaning=name + "值", right=dict(op="count", field=None, where=atom(name, "ge", 4)))
        variants.append(opt)
    proposal = plan(variants=variants, question="分母按日班还是夜班限定？")
    first = await app.start(proposal, text=source, data=rows(日班=[4, 3, 6, 7, 8, 9], 夜班=[3, 6, 2, 1, 9, 7]))
    assert RIGHT in first.view["question"]
    results(first, left=[3, 3], right=[3, 1])
    invalid(first, plan(variants=[dict(variants[1], quote=reply)]))
    # A supplement by itself is never a literal in the original source.
    held = await app.answer(first, reply, proposal)
    same_question(first, held)
    if selected:
        narrow = await app.answer(held, "仅核对夜班列", single(proposal, 1), kind="fact", scope="right.夜班")
        narrow.offered_only(first, 1)
        assert narrow.state["proposal"]["variants"][0]["quote"] == clauses[1]
        again = await app.answer(narrow, "撤回夜班组先前的意见。", proposal, kind="correction")
        same_question(first, again)
    else:
        assert [v["execution"]["right"]["where"][0][0]["field"] for v in held.options] == ["日班", "夜班"]
        assert [source[a:b] for a, b in held.state["locations"]] == list(clauses)


@pytest.mark.parametrize("prior,description", [("两列分别存放 score 和 amount", True),
                                                 ("这张表有 score、amount", True),
                                                 ("计入的记录有 score 和 amount", False)])
async def test_dictionary_absence_is_distinct_from_a_negative_qualification(app, prior, description):
    text = prior + "，不含晋级标记。"
    current = await observe(app, text=text)
    columns = current.state["tables"]["T1"]["columns"]
    assert {"score", "amount"} <= columns.keys() and "晋级标记" not in columns
    coordinates(current, prior)
    coordinates(current, "不含晋级标记")
    invalid(current, basic(text, atom("晋级标记", "ne", "Y")))
    if description:
        assert {"score", "amount"} <= {c[1] for c in app.context["列[表，名称，物理类型]"]["条目"]}
    else:
        item = await app.start(basic(text, atom("晋级标记", "ne", "Y")), text=text, data=rows(晋级标记=list("NYNNYY")))
        assert item.results[0]["value"] == "3" and excluded(item) == [[atom("晋级标记", "ne", "Y")]]


@pytest.mark.asyncio
async def test_signed_change_to_evidence_does_not_imply_a_new_effectivity_vote(app):
    text = ALL + "提供者已签署调整单并补报数据。"
    extra = {"question": "补报数据何时生效？"}
    current = await app.start(plan(), text=text, actions=[extra])
    assert steps(current) == ["repair", "submit"] and not current.view["question"]
    assert not current.state.get("answers")
    current.charge(0)
    results(current, left=[3], right=[3])
    for appendix in ("补报调整尚未签署。", "提供者签署调整单，另有适用期待定。"):
        held = await app.start(plan(issues=[dict(slot="scope", quote=appendix)]), text=ALL+appendix)
        pending(held)
        assert held.state["notices"][0]["quote"] == appendix and not held.state.get("answers")


@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.asyncio
async def test_explicit_recorded_codes_precede_decision_and_cannot_be_set_by_distribution(app, allow):
    slot = "分区"
    doc = BASE + "总体仅含东分区。东分区记为甲，西分区记为乙。分子计数，排除 flag=X。分母只计 score>=5。"
    before = option(quote="总体仅含东分区")
    before["population"] = atom(slot, "eq", "东分区")
    corrected = deepcopy(before)
    corrected["population"]["values"] = ["甲"]
    evidence = claim("population", atom(slot, "eq", "甲"), "东分区记为甲")
    bad = bound(plan(variants=[before]), evidence)
    data = rows(62, 分区=["乙", "甲"]+["乙"]*60)
    current = await app.start(bound(plan(variants=[corrected]), evidence), text=doc, data=data,
                              actions=[profile(slot), bad], share=allow)
    assert [r["kind"] for r in app.reads] == ["probe"]*int(allow)+["trial"]
    if allow:
        assert dict(probe(current)[slot]["common"]) == {"乙": 61, "甲": 1}
    else:
        assert current.view["probes"][0]["status"] == "permission"
    assert current.options[0]["execution"]["population"] == [[atom(slot, "eq", "甲")]]
    results(current, left=[1], right=[1])
    invalid(current, bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("document,eligible", [
    ("规则组正式签发长期规定。score 大于五才入围。", True),
    ("规则组签发长期规定。代理组另行规定 score 大于五才入围。", False),
    ("规则组签发长期规定的消息不实。score 大于五才入围。", False),
    ("规则组签发长期规定的提案遭否决。score 大于五才入围。", False),
    ("规则组签发长期规定已作废。score 大于五才入围。", False),
    ("规则组签发长期规定。score 大于五才入围。该决定已经撤销。", False),
    ("代理组签发长期规定。score 大于五才入围。", False),
    ("规则组尚未签发。score 大于五才入围。", False),
    ("规则组建议 score 大于五才入围。", False),
    ("规则组已签发临时决定。score 大于五才入围。", False),
    ("规则组已签发长期规定。score 不少于五才入围。", False),
])
async def test_required_class_question_and_new_rule_are_scoped_documentary_evidence(app, document, eligible):
    first, variants = await entrance(app)
    waiting = await app.answer(first, "需要更多证据才能决定", variants, kind="need_evidence")
    same_question(first, waiting)
    unsupported = plan(variants=[dict(variants["variants"][1], quote=document)])
    invalid(waiting, unsupported)
    current = await app.answer(waiting, document, variants, kind="fact", actions=[unsupported])
    same_question(first, current)
    assert steps(current) == ["repair", "submit"]
    assert [a["answer_kind"] for a in current.state["answers"]] == ["need_evidence", "fact"]
    assert current.state["locations"] == first.state["locations"] and not current.offer["actions"]
    if eligible:
        # A fresh original permits measurement of its exact threshold. Even
        # a text that says it was issued supplies no authority to this actor.
        strict = claim("right", atom("score", "gt", 5), "score 大于五才入围")
        separate = await app.start(bound(unsupported, strict), text=first.state["materials"]+document)
        results(separate, left=[3], right=[2])
        coordinates(separate, document)
        invalid(separate, bound(unsupported, dict(strict, op="ge")))


@pytest.mark.asyncio
@pytest.mark.parametrize("message,live", [
    ("原规定已被规则组撤销。", False),
    ("规则组签发的规定没有被撤销。", True),
    ("其他部门的值班规定已作废。", True),
    ("入围标准已经作废。", False),
])
async def test_document_retraction_invalidates_only_the_linked_evidence(app, message, live):
    initial, variants = await entrance(app)
    document = "规则组新签发长期规定。score 大于五才入围。"
    evidence = await app.answer(initial, document, single(variants, 1), kind="fact", scope="right.score")
    evidence.offered_only(initial, 1)
    current = await app.answer(evidence, message, single(variants, 1) if live else variants, kind="fact")
    assert current.state["answers"][0] == evidence.state["answers"][0]
    assert current.state["answers"][0]["response"] == document
    assert all(r["inputs"]["left"] == initial.results[0]["inputs"]["left"] for r in current.results)
    if live:
        current.offered_only(initial, 1)
    else:
        same_question(initial, current)
    invalid(current, plan(variants=[dict(variants["variants"][1], quote=document)]))


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("wording", ["达标依哪位负责人的正式判据？", "达标的正式尺度是什么？", "达标按何标准认定？"])
async def test_missing_class_delegation_without_a_proposal(app, complete, wording):
    doc = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母计数。只纳入达标的对象。"
           "达标的正式判据未附，须由审校组定。观察员建议 score 至少五，登记员主张 score 大于五。二人均无权裁决。")
    one = option(quote="观察员建议 score 至少五")
    two = option("gt", quote="登记员主张 score 大于五")
    draft = (plan(variants=[one, two], question=wording) if complete else {"question": wording})
    report = "审校组新签发的达标规定写明，score 大于五才达标。长期适用。"
    if complete:
        first = await app.start(draft, text=doc)
        assert first.state["proposal"]["question"] == wording
        assert RIGHT in first.view["question"] and first.view["question"] != wording
        prior = await app.answer(first, "请补充证据再确认", draft, kind="need_evidence")
        same_question(first, prior)
        last = await app.answer(prior, report, draft, kind="fact")
        same_question(first, last)
    else:
        first = await observe(app, text=doc, question=wording)
        prior = await app.answer(first, "请补充证据再确认", actions=[draft]*5, kind="need_evidence")
        last = await app.answer(prior, report, actions=[draft]*5, kind="fact")
        for current in (first, prior, last):
            assert gap(current, "missing_proposal") and "trial" not in current.state
            current.charge(0)
    invalid(last, plan(variants=[dict(two, quote=report)]))
    assert [a["answer_kind"] for a in last.state["answers"]] == ["need_evidence", "fact"]
    coordinates(last, "达标的正式判据未附，须由审校组定")


@pytest.mark.asyncio
async def test_an_authorised_definition_is_not_an_invitation_to_reconfirm(app):
    source = BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入达标的对象。达标由审校组定。score 大于五才达标。"
    quote = "score 大于五才达标"
    correct = plan(variants=[option("gt", quote=quote)])
    evidence = claim("right", atom("score", "gt", 5), quote)
    first = await app.start(bound(correct, evidence), text=source, actions=[{"question": "达标的正式判据是什么？"}])
    assert steps(first) == ["repair", "submit"] and not first.view["question"]
    first.charge(0)
    results(first, left=[3], right=[2])
    invalid(first, bound(plan(variants=[option("ge", quote=quote)]), evidence))


@pytest.mark.asyncio
@pytest.mark.parametrize("consent,aligned", [(True, True), (True, False), (False, True)])
async def test_check_snapshot_amendment_uses_both_sources_before_asking(app, consent, aligned):
    material = ALL + "已签署的清单变更。撤去 2032-01-09 西区 A15 并补录同日西区 A18。"
    note = "本批原来的调整是否已同步，是否影响总体？"
    data = ledger_data("西区", ["A18"])
    expected = [dict(work_day=DAY, node_id="西区", seq="A18" if aligned else "A15")]
    if consent and aligned:
        result = await app.start(plan(unresolved=[note]), text=material, data=data, expected=expected,
                                 actions=[correspondence(), group()], share=True)
        assert [r["kind"] for r in app.reads] == ["probe", "probe", "trial"]
        assert joined(result)["one_to_one"] == "no_counterexample" and joined(result)["matched"] == 1
        assert domain(result)["common"] == [[[DAY, "西区", "A18"], 1]]
        assert domain(result)["unknown"] == 0 and domain(result)["distinct"] == 1
        results(result, left=[1], right=[1])
        pending(result)
    else:
        result = await observe(app, correspondence(), text=material, data=data, expected=expected,
                               share=consent, question=note)
        assert len(app.reads) == int(consent)
        if consent:
            assert joined(result)["one_to_one"] == "counterexample" and joined(result)["matched"] == 0
            assert joined(result)["right_examples"] == [[DAY, "西区", "A15"]]
            assert joined(result)["left_examples"] == [[DAY, "西区", "A18"]]
        else:
            assert result.view["probes"][0]["status"] == "permission"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["explicit", "incomplete", "collision", "ambiguous", "untouched", "no_permission"])
async def test_literal_grounding_requires_a_bijection_and_preserves_other_paths(app, kind):
    slot = "分区"
    doc = BASE + "总体仅含东分区。东分区记为甲，西分区记为乙。分子计数，排除 flag=X。分母按 score>=5 还是 score>5 待定。"
    if kind == "ambiguous":
        doc += "东分区记为乙。"
    variants = []
    for op in ("gt", "ge"):
        opt = option(op, quote="总体仅含东分区")
        opt["population"] = atom(slot, "eq", "甲" if kind == "untouched" else "东分区")
        variants.append(opt)
    before = plan(variants=variants, question=QUESTION)
    data = ["甲"]*7 + (["东分区"] if kind == "collision" else ["乙"])*3
    if kind == "incomplete":
        data.append("x"*91)
    sample = rows(len(data), 分区=data)
    evidence = claim("population", atom(slot, "eq", "甲"), "东分区记为甲")
    if kind in ("explicit", "untouched"):
        fixed = deepcopy(before)
        for v in fixed["variants"]:
            v["population"] = atom(slot, "eq", "甲")
        attempts = [profile(slot)]
        if kind == "explicit":
            attempts.append(bound(before, evidence))
        first = await app.start(bound(fixed, evidence), text=doc, data=sample, actions=attempts, share=True)
        assert steps(first) == ["profile"] + ["repair"]*int(kind == "explicit") + ["submit"]
        assert distinct(probe(first), slot) == {"甲", "乙"}
        assert [o["execution"]["population"] for o in first.options] == [[[atom(slot, "eq", "甲")]]]*2
        assert [o["execution"]["right"]["where"][0][0]["op"] for o in first.options] == ["gt", "ge"]
        assert RIGHT in first.view["question"] and len(first.contrast(RIGHT)["comparisons"]) == 1
        assert [r["score"] for r in sample if r[slot] == "甲"] == [5, 8, 4, 6, 6, 4, 5]
        results(first, left=[5, 5], right=[3, 5])
    else:
        held = await observe(app, profile(slot), text=doc, data=sample, share=kind != "no_permission")
        invalid(held, bound(before, evidence))
        if kind == "no_permission":
            assert not app.reads and held.view["probes"][0]["status"] == "permission"
        elif kind == "incomplete":
            assert distinct(probe(held), slot) is None and probe(held)[slot]["distinct"] == 3
        elif kind == "collision":
            assert distinct(probe(held), slot) == {"甲", "东分区"}
        else:
            new = coordinates(held, "东分区记为乙")[1]
            assert coordinates(held, evidence["quote"])[1]["position"] != new["position"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["", "wrong_day", "wrong_side", "unknown_code", "unsourced", "partial_list",
                                   "duplicate", "not_complete", "extra_claim", "wrong_order"])
async def test_joint_ledger_check_is_supported_by_records_not_a_model_waiver(app, error):
    await check_moves(app, error, "清单变更已签署，删除 2032-01-09 东区 B2，新增同日东区 B4。")


@pytest.mark.asyncio
@pytest.mark.parametrize("removal,insertion,tail,valid", [
    ("已经删除", "新增", "", True),
    ("确定删除", "实际新增", "", True),
    ("删除", "并已新增", "，无其他变更", True),
    ("撤销", "补录缺失记录", "，无需其他操作", True),
    ("删除", "补入未提供的记录", "", True),
    ("删除", "补交", "，缺少的是旧版资料", True),
    ("删除", "补交", "，无需再次确认", True),
    ("删除", "新增", "，本次签发已撤销", False),
    ("删除", "新增", "，该变更未经批准", False),
    ("删除", "并未按原计划新增", "", False),
    ("删除", "不能在本版新增", "", False),
    ("删除", "没有在本次新增", "", False),
    ("删除", "严禁新增", "", False),
    ("删除", "新增", "，决定暂缓执行", False),
    ("并未删除", "新增", "", False),
    ("不删除", "新增", "", False),
    ("暂缓删除", "新增", "", False),
    ("建议删除", "新增", "", False),
    ("若删除", "新增", "", False),
    ("删除", "不可新增", "", False),
    ("删除", "并没有实际新增", "", False),
    ("删除", "考虑新增", "", False),
    ("删除", "计划新增", "", False),
    ("删除", "新增", "，仅供讨论", False),
    ("删除", "新增", "，签发消息不实", False),
    ("删除", "新增", "，尚待核准", False),
    ("删除", "新增", "，方案已经被否决", False),
])
async def test_matching_domain_cannot_confirm_a_nonbinding_notice(app, removal, insertion, tail, valid):
    doc = f"清单变更已签署，{removal} 2032-01-09 东区 B2，{insertion}同日东区 B4{tail}。"
    await check_moves(app, "" if valid else "unasserted", doc)


@pytest.mark.parametrize("source,excerpt,restored", [
    ("观察。甲。\n乙。记录。", "甲。乙。", "甲。\n乙。"),
    ("复核。\r\n  可用。", "复核。可用。", "复核。\r\n  可用。"),
    ("甲。\n乙。\n丙。", "甲。乙。丙。", "甲。\n乙。\n丙。"),
    ("甲。\n乙。甲。\n乙。", "甲。乙。", None),
    ("甲。\n乙。\n丙。", "甲。丙。", None),
    ("甲。\n乙。", "甲。丁。", None),
    ("上限1\n2", "上限12", None),
    ("只算 A\nB", "只算 AB", None),
    ("甲。\n\n乙。", "甲。乙。", None),
    ("甲。\n业务方补充或纠正（最新）：乙。", "甲。业务方补充或纠正（最新）：乙。", None),
    ("甲。\n乙。", "甲。 乙。", None),  # already handled by ordinary quote verification
])
async def test_omitted_line_break_requires_a_unique_contiguous_source(app, source, excerpt, restored):
    accepted = restored or source
    first = await app.start(basic(accepted, None), text=source)
    assert first.results[0]["value"] == "6"
    start, end = first.state["locations"][0]
    assert source[start:end] == accepted and source.count(accepted) == 1
    invalid(first, basic(excerpt, None))
    if restored is not None:
        assert accepted == restored and (start, end) == (source.index(restored), source.index(restored)+len(restored))
    elif source.count("甲。\n乙。") > 1:
        invalid(first, basic("甲。\n乙。", None))
    damaged(first, lambda state: state["proposal"]["variants"][0].update(quote=excerpt))


@pytest.mark.asyncio
async def test_review_uses_the_literal_source_and_unambiguous_predicate_path(app):
    source = RULE.replace("。分子", "。\n分子")
    support = claim("left", atom("flag", "ne", "X"), "排除 flag=X")
    attempt = plan(basis={"left.where": "排除 flag=X"}, variants=[option(quote=source)])
    result = await app.start(bound(attempt, support), text=BASE+source)
    assert result.state["proposal"]["variants"][0]["quote"] == source
    lo, hi = result.state["locations"][0]
    assert result.view["materials"][lo:hi] == source and len(app.reads) == 1
    assert result.state["grounding"]["claims"][0]["slot"] == "left.flag"
    assert result.state["suggestions"]["basis"] == attempt["basis"]
    coordinates(result, "排除 flag=X")
    results(result, left=[3], right=[3])
    invalid(result, plan())
    invalid(result, bound(attempt, dict(support, slot="right.flag")))


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["wrong_source", "missing", "other_side", "collision", "unknown"])
async def test_structural_basis_cannot_invent_or_broaden_evidence(app, reason):
    key = "left.where" if reason != "unknown" else "left.misspelled"
    hint = {"wrong_source": "pool=R", "missing": "没有这样的原文", "other_side": "score>=5"}
    basis = {key: hint.get(reason, "排除 flag=X")}
    if reason == "collision":
        basis["left.flag"] = "排除 flag=X"
    draft = plan(basis=basis)
    first = await app.start(plan())
    if reason == "missing":
        invalid(first, draft)
        return
    hinted = await app.start(draft)
    assert hinted.state["suggestions"]["basis"] == basis
    assert not hinted.state.get("grounding") and hinted.state["proposal"] == first.state["proposal"]
    assert hinted.results == first.results and not hinted.view["question"]
    required = claim("left", atom("flag", "ne", "X"), "排除 flag=X")
    for proposal in (dict(draft, variants=[dict(option(), left=dict(op="count"))]),
                     dict(draft, variants=[dict(option(), left=dict(op="count", where=atom("flag", "eq", "X")))])):
        invalid(hinted, bound(proposal, required))


@pytest.mark.asyncio
@pytest.mark.parametrize("claim,qualification,valid", [
    ("本批已签清单删除原记录并新增记录，确认调整是否已生效并反映在明细表。", "", True),
    ("签发的变更单删除旧记录，新增替换项；须核实该变更生效与否，以此调整实收数据。", "", True),
    ("调整单新增的记录是否生效，据此核实当前清单。", "本单需另行批准。", False),
    ("调整单新增的记录是否生效，据此核实当前清单。", "另设生效日。", False),
    ("调整单新增的记录是否生效，据此核实当前清单。", "变更已撤回。", False),
    ("调整单新增的记录是否生效，据此核实当前清单。", "业务方对该变更有异议。", False),
    ("调整单新增的记录是否生效，据此核实当前清单。", "须等管理员确认后方可使用。", False),
    ("调整单新增的记录是否生效，据此核实当前清单。", "本次调整自下月起施行。", False),
    ("数据对齐，是否应该批准变更并立即生效？", "", False),
    ("调整的长期规则是否生效并影响名单？", "", False),
    ("新增记录何时生效？", "", False),
    ("2033-10-05 的新增记录是否生效，核对实收数据。", "", False),
    ("数据调整是否生效，还要确定业务费率。", "", False),
    ("删除的清单记录是否已生效，授权人是谁？", "", False),
    ("数据新增记录的口径是否生效？", "", False),
])
async def test_current_physical_effect_is_not_authority_to_decide_policy(app, claim, qualification, valid):
    doc = "已签署的变更清单：删除 2032-01-09 东区 B2，新增同日东区 B4。" + qualification
    await check_moves(app, "" if valid else "scope", doc, claim)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["both_roles", "named", "no_permission", "conflict", "unspecified",
                                   "unrelated", "withdrawn", "multiple", "different_source", "unconfirmed",
                                   "repeated", "drift", "other_binding", "other_key"])
async def test_control_mapping_must_be_sourced_checked_and_proposed(app, case):
    scope = "本次事前独立登记与实际记录都按相同业务日和标识对照。"
    if case == "named":
        scope = "expected 另为独立应报名册，按业务日和相同标识核对。"
    if case == "unrelated":
        scope = "附件 expected 仅供示例，非独立清单。"
    if case == "unspecified":
        scope = ""
    if case == "withdrawn":
        scope = "事前独立登记已经作废，与实际数据不再对应。"
    text = BASE+scope+EITHER
    stub = dict(alternatives(), roster=None)
    expected = [{k: r[k] for k in IDS} for r in rows()]
    if case == "conflict":
        expected[0]["node_id"] = "other"
    if case == "unconfirmed":
        expected[0]["seq"] = None
    first = await app.start(stub, text=text, expected=expected, separate=case == "different_source",
                            spare=case == "multiple")
    assert gap(first, "missing_roster") and first.view["question"] == stub["question"] and not app.reads
    assert first.state["proposal"]["roster"] is None and "trial" not in first.state
    tables = first.state["tables"]
    assert (tables["T1"]["source_id"] != tables["T2"]["source_id"]) == (case == "different_source")
    assert len(tables) == (3 if case == "multiple" else 2)
    if case in ("unspecified", "unrelated", "withdrawn", "multiple", "different_source"):
        if scope:
            coordinates(first, scope)
        invalid(first, bound(stub, source_claim("roster", "T2", scope or "应报清单独立")))
        return
    if case == "no_permission":
        held = await app.answer(first, "核实清单对应", stub, actions=[correspondence()], kind="need_evidence")
        assert held.view["probes"][0]["status"] == "permission" and not app.reads
        assert gap(held, "missing_roster") and not held.view["question"]
        return
    if case in ("both_roles", "named"):
        ready = bound(alternatives(), source_claim("roster", "T2", scope))
        current = await app.answer(first, "核实清单对应", ready, actions=[correspondence()],
                                   kind="need_evidence", share=True)
        assert joined(current)["one_to_one"] == "no_counterexample" and joined(current)["matched"] == 6
        assert [r["kind"] for r in app.reads] == ["probe", "trial"]
        assert current.state["proposal"]["roster"] == dict(table="T2", keys=KEYS, day="work_day")
        assert RIGHT in current.view["question"] and len(current.contrast(RIGHT)["comparisons"]) == 1
        results(current, left=[3, 3], right=[3, 2])
        return
    # Probe evidence is available even if no complete proposal follows.
    request = correspondence()
    if case == "other_key":
        request["args"]["other_keys"] = list(reversed(KEYS))
    held = await app.answer(first, "核实清单对应", actions=[request, *[{"question": QUESTION}]*4],
                            kind="need_evidence", share=True)
    assert len(app.reads) == 1 and not held.view["question"] and "trial" not in held.state
    if case == "other_key":
        assert probe(held)["matched"] == 0 and probe(held)["one_to_one"] == "counterexample"
        assert held.view["probes"][0]["args"]["other_keys"] == ["seq", "node_id"]
        return
    expected_status = {"conflict": "counterexample", "unconfirmed": "insufficient"}.get(case, "no_counterexample")
    assert joined(held)["one_to_one"] == expected_status
    if case == "drift":
        changed = alternatives()
        changed["variants"].pop()
        invalid(held, bound(changed, claim("right", atom("score", "gt", 5), "score>5", variant=2)))
    elif case == "other_binding":
        changed = alternatives()
        changed["roster"]["table"] = "T1"
        with active.without_hints(), pytest.raises(ValidationError, match="应报依据须独立于明细"):
            active.candidate(held.state, bound(changed, source_claim("roster", "T2", scope)))
    elif case == "repeated":
        repeated = await app.answer(held, "仍待核实", stub, kind="fact")
        assert gap(repeated, "missing_roster") and "trial" not in repeated.state and not app.reads
    elif case == "conflict":
        assert joined(held)["left_only"] == joined(held)["right_only"] == 1
    else:
        assert case == "unconfirmed" and joined(held)["right"]["incomplete"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["middle", "last", "numeric", "first", "wrong_index", "calendar_gap", "different_scope",
                                   "other_window", "no_anchor", "wrong_receipt", "two_ordinals", "uncertain",
                                   "negative", "explicit_period", "incomplete", "repeated_window", "retention", "prior", "two_sources"])
async def test_relative_source_day_needs_a_single_complete_window_and_checked_trial(app, kind):
    valid = kind in ("middle", "last", "numeric", "first")
    days = ["2032-01-31", "2032-02-01", "2032-02-02"]
    position = {"first": 0, "last": 2}.get(kind, 1)
    word = {"first": "首日", "last": "最后一天", "numeric": "第2天",
            "wrong_index": "第三天", "two_ordinals": "第二天或第三天"}.get(kind, "第二天")
    declaration = "本批共观察三天。"
    if kind == "calendar_gap":
        days[-1] = "2032-02-03"
    if kind == "different_scope":
        declaration = "上批共观察三天。"
    if kind == "repeated_window":
        declaration += "本次另有三天观察。"
    if kind == "other_window":
        declaration = "本次共观察四天。"
    if kind == "no_anchor":
        declaration = ""
    if kind == "uncertain":
        declaration = "本次可能观察三天。"
    if kind == "explicit_period":
        declaration += "观察从 2031-12-18 起。"
    if kind == "retention":
        declaration = "本次保留三天后归还。"
    if kind == "prior":
        declaration = "本次引用旧版的三天观察样例。"
    if kind == "two_sources":
        declaration = "本批存在两个观察期，各为三天。"
    change = f"已签发的清单调整，{word}移除西岸 D7，补入西岸 A9。"
    if kind == "negative":
        change = change.replace("移除", "并未移除")
    old = [days[position], "西岸", "D7"]
    new = [days[position], "西岸", "A9"]
    sequence = {"first": ["A9", "R2", "R3"], "last": ["R1", "R2", "A9"]}.get(kind, ["R1", "A9", "R3"])
    per_day = [[d, "西岸", code] for d, code in zip(days, sequence, strict=True)]
    data = ledger_data("西岸", sequence[::-1], work_day=list(reversed(days)),
                       memo=["Y", None if kind == "incomplete" else "Y", "Y"])
    condition = atom("memo", "eq", "Y") if kind == "incomplete" else None
    draft = plan(unresolved=["本批记录是否已按签发说明同步？"])
    delta = {"membership": [dict(key=old, present=False), dict(key=new, present=True)]}
    current = await app.start(draft, text=ALL+declaration+change, data=data, share=True,
                              actions=[correspondence(), group(where=condition), delta])
    assert steps(current) == ["check_correspondence", "check_distribution", "repair", "submit"]
    assert [r["kind"] for r in app.reads] == ["probe", "probe", "trial"]
    assert joined(current)["matched"] == 3 and joined(current)["one_to_one"] == "no_counterexample"
    snapshot = domain(current, where=condition)
    assert snapshot["unknown"] == int(kind == "incomplete")
    assert snapshot["excluded"] == 0 and snapshot["matched"] == snapshot["distinct"] == 3-snapshot["unknown"]
    observed = [key for key, count in snapshot["common"] if count == 1]
    assert old not in observed and (new in observed) == (kind != "incomplete")
    assert sorted(observed) == [key for key in per_day if kind != "incomplete" or key != new]
    receipt, = current.state["trial"]["receipts"]
    query, = app.reads[-1]["queries"]
    assert receipt["query_id"] == query["query_id"] and query["rows"] == receipt["row_count"] == 6
    assert receipt["execution_id"] == current.event["action_id"]
    assert receipt["snapshot"] == current.state["tables"]["T1"]["snapshot_id"]
    feedback = current.state["trial"]["feedback"]
    period = feedback["period"]
    offset = coordinates(current, change)[1]["position"]
    assert offset["start"] == len(ALL+declaration)
    assert current.state["materials"][offset["start"]:offset["end"]] == change
    pending(current)
    assert not current.state.get("answers")
    if kind == "calendar_gap":
        assert feedback["effects"]["complete"] == [False] and gap(current, "incomplete_observation")
        assert period == {"start": days[0], "end": "2032-02-04"}
        issue = current.results[0]["issue"]
        assert issue["code"] == "population_gap" and issue["examples"] == {"uncovered_days": ["2032-02-02"]}
        assert issue["proof"]["keys"] == digest(per_day)
        return
    assert period == {"start": days[0], "end": "2032-02-03"} and feedback["effects"]["complete"] == [True]
    assert current.state["inquiry"]["checks"][0]["period"] == period
    assert current.results[0]["proof"]["keys"] == digest(per_day)
    results(current, left=[3], right=[3])
    if valid:
        assert sorted(observed)[position] == new and len(observed) == 3
        assert [key[0] for key in sorted(observed)] == days
        selected = await manual(app.flow, current, period={"start": new[0], "end": days[position+1]
                                if position < 2 else period["end"]})
        assert selected.state["trial"]["feedback"]["period"]["start"] == new[0]
        results(selected, left=[1], right=[1])
        assert selected.results[0]["proof"]["keys"] == digest([new])
        bound_read, = selected.state["trial"]["receipts"]
        assert bound_read["execution_id"] == selected.event["action_id"]
        assert bound_read["query_id"] != receipt["query_id"] and bound_read["snapshot"] == receipt["snapshot"]
        # Keep the facts fixed. With the earlier roster only the target day's
        # membership should differ, even when the physical row order is reversed.
        before = [old if key == new else key for key in per_day]
        earlier = await app.start(draft, text=ALL+declaration+change, data=data,
                                  expected=[dict(zip(IDS, key, strict=True)) for key in before])
        issue = earlier.results[0]["issue"]
        assert issue["code"] == "population_gap" and issue["proof"]["keys"] == digest(before)
        assert issue["examples"] == {"missing": [old], "extra": [new]}
        assert earlier.state["trial"]["feedback"]["period"] == period
    elif kind == "wrong_receipt":
        wrong = dict(period, start="2032-01-30")
        damaged(current, lambda state: state["trial"]["feedback"].update(period=wrong))
        extra = await manual(app.flow, current, period=wrong)
        assert extra.state["trial"]["feedback"]["period"] == wrong
        assert extra.state["trial"]["feedback"]["effects"]["complete"] == [False]
        assert extra.results[0]["issue"]["examples"] == {"uncovered_days": ["2032-01-30"]}
    elif kind == "wrong_index":
        assert new != sorted(observed)[2] and word == "第三天"
        third = await manual(app.flow, current, period={"start": "2032-02-02", "end": "2032-02-03"})
        assert third.results[0]["proof"]["keys"] == digest([["2032-02-02", "西岸", "R3"]])
        assert third.results[0]["proof"]["keys"] != digest([new])
    elif kind == "no_anchor":
        assert current.state["materials"] == ALL+change
    elif kind == "negative":
        coordinates(current, "并未移除")
    else:
        coordinates(current, declaration)
        invalid(current, plan(issues=[dict(slot="scope", quote="2032-02-01移除西岸 D7")]))
