"""Mechanism tests with new synthetic sources and a scripted, local Harness response stream.

The host's validator and B's physical reads have separate owners. No model,
application data or external service participates in these tests.
"""
from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning as active
from app.tally.host.learn_sources import Sources
from app.tally.tsm.knowledge import Proposal
from agentlab_harness.agent import AgentProfile
from agentlab_harness.agent.structured import Repair, run_structured


BASE = "计算通行占比，单位 %。唯一键 node_id 和 seq。业务日 work_day。应报清单独立。"
RULE = "总体限定 pool=R。分子计数，排除 flag=X。分母只计 score>=5。"
QUESTION = "分母应包含分值恰为五的对象，还是只含高于五的对象？"
EITHER = "总体限定 pool=R。分子计数，排除 flag=X。分母按 score>=5 还是 score>5 待定。"
ALL = BASE + RULE


def state(text=ALL):
    cols = dict(node_id="TEXT", seq="INTEGER", work_day="DATE", other_day="DATE", pool="TEXT",
                flag="TEXT", score="INTEGER", amount="INTEGER", memo="TEXT")
    return {"materials": text, "object": "generic", "zone": "UTC",
            "tables": {"T1": {"table": "observed", "name": "a", "columns": cols, "snapshot_id": "batch"},
                       "T2": {"table": "expected", "name": "b", "columns": {k: cols[k] for k in (
                           "node_id", "seq", "work_day")}, "snapshot_id": "batch"}}}


def atom(field, op, value):
    return {"field": field, "op": op, "values": [value]}




def option(op="ge", quote=None):
    return dict(meaning="含边界" if op == "ge" else "不含边界", quote=quote or RULE,
                population=atom("pool", "eq", "R"),
                left=dict(op="count", field=None, where=atom("flag", "ne", "X")),
                right=dict(op="count", field=None, where=atom("score", op, 5)))


def plan(*, variants=None, question="", **kwargs):
    link = dict(day="work_day", keys=["node_id", "seq"])
    body = dict(name="通行占比", unit="%", fact=dict(table="T1", **link),
                roster=dict(table="T2", **link), axes={}, variants=variants or [option()],
                question=question, unresolved=[])
    return {**body, **kwargs}


def alternatives():
    return plan(variants=[option("ge", EITHER), option("gt", EITHER)], question=QUESTION)


def prepared(obj, tables, text):
    """Test fixture adapter for the literal single-atom plans above, prior to integration."""
    assert set(obj) <= Proposal.model_fields.keys()
    for v in obj["variants"]:
        v["population"] = [[v["population"]]] if v["population"] else []
        for k in ("left", "right"):
            if v[k]:
                atom = v[k]["where"]
                v[k]["where"] = [[atom]] if atom else []
    result = Proposal.model_validate(obj).wire()
    spans = [[text.index(v["quote"]), text.index(v["quote"]) + len(v["quote"])] for v in obj["variants"]]
    return dict(proposal=result, locations=spans, question=result["question"])


class Script:
    """Only the model response transport, not the action parser or step limit, is replaced."""

    def __init__(self, monkeypatch):
        self.replies = []
        self.prompts = []
        self.contexts = []
        self.evaluations = []
        self.failures = []
        self.shared = []
        self.reads = []
        self.asks = []
        self.with_tools = True
        self.different = 2
        if not hasattr(active.learning, "validate_proposal"):
            monkeypatch.setattr(active.learning, "validate_proposal", prepared, raising=False)
        monkeypatch.setattr(active.agent, "ask", self.ask)
        monkeypatch.setattr(active.trials, "evaluate", self.evaluate, raising=False)
        monkeypatch.setattr(active.trials, "model_feedback", self.model_feedback, raising=False)
        monkeypatch.setattr(active, "tools_for", self.tools)

    def tools(self, s, p, work, turn):
        assert not work["probes"]

        @tool
        async def profile(table: str, columns: list[str]):
            """受控检查原值与缺失。"""
            self.reads.append((table, columns))
            work["probes"].append({"table": table, "receipts": ["restricted-receipt"]})
            return {"status": "local"} if not turn.share_values else {"codes": ["secret-code"]}

        return [profile] if self.with_tools else []

    async def ask(self, s, p, consent, prompt, context, finish, *, tools, steps):
        self.asks.append(steps)
        self.contexts.append(context)
        trace = []
        try:
            answer = await run_structured(AgentProfile("synthetic", system_prompt=prompt, max_steps=steps),
                                          self, context, list(tools), finish, trace)
        except Repair as exc:
            raise Refusal("agent_incomplete", str(exc), diagnostics=trace[-2:]) from None
        return answer, {"steps": trace}

    async def ainvoke(self, messages):
        self.prompts.append([m.content for m in messages])
        assert self.replies, self.prompts[-1][-1]
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(content=json.dumps(reply, ensure_ascii=False))

    async def evaluate(self, s, p, work, turn, period=None):
        self.evaluations.append(deepcopy(work))
        assert "trial" not in work and "locations" in work and "proposal" in work
        results = [dict(value="3000", proof={"complete": True}) for _ in work["proposal"]["variants"]]
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            results[0] = {"issue": {"code": failure, "message": "private-error", "sample": "private-row"}}
        return {"vector": {"T1": {"snapshot": "b1"}}, "method": "test", "rule": digest(work["proposal"]),
                "feedback": {"different": self.different, "results": results, "examples": ["private-row"]}}

    def model_feedback(self, trial, *, share):
        self.shared.append(share)
        return {"check": "typed"} if share else {"status": "local"}

    async def run(self, data, *replies, incoming=None, revision=None, **options):
        before = deepcopy(data)
        version = data.get("knowledge", {}).get("revision", 0)
        if incoming:
            data = {**data, "materials": data["materials"] + "\n业务方补充或纠正（最新）：" + incoming["response"]}
        opts = dict(uid="case", revision=revision or version+1, actor="same-owner", fresh=not version,
                    share_trial=False, share_values=False, steps_left=6, interviews_left=3, incoming=incoming or {})
        self.replies = list(replies)
        result = await active.run(None, None, data, None, SimpleNamespace(**{**opts, **options}))
        assert "resources" not in result
        assert result["question"] or result["progress"]["status"] != "interview"
        if not incoming:
            assert data == before
        return json.loads(json.dumps(result))


@pytest.fixture
def app(monkeypatch):
    return Script(monkeypatch)


@pytest.mark.asyncio
async def test_one_harness_call_and_trial_without_extra_metadata(app):
    source = state()
    result = await app.run(source, plan(), steps_left=12)
    assert app.asks == [6]
    assert len(app.evaluations) == 1
    assert result["progress"]["can_submit"]
    assert result["progress"]["status"] == "review"
    assert result["knowledge"]["claims"][0]["support"]["left.flag"]
    assert not result["question"] and result["trial"]["rule"] == digest(result["proposal"])
    assert "approved" not in result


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
    result = await app.run(state(BASE+EITHER), bad, bad)
    assert result["progress"]["status"] == "semantic"
    assert not app.evaluations
    assert not result["progress"]["can_submit"]
    assert result["knowledge"]["gaps"]
    assert "trial" not in result and "proposal" not in result


@pytest.mark.asyncio
async def test_even_equal_trial_values_require_a_real_decision(app):
    app.different = 0
    result = await app.run(state(BASE+EITHER), alternatives())
    assert result["question"] == QUESTION
    assert result["progress"]["status"] == "interview"
    assert not result["progress"]["can_submit"]
    assert result["trial"]["feedback"]["different"] == 0
    assert len(app.evaluations) == 1
    key = result["progress"]["issue_id"]
    answer = {"answer_kind": "decision", "issue_id": key, "response": "选择第二个", "scope": "本任务"}
    selected = plan(variants=[option("gt", EITHER)])
    done = await app.run(result, selected, incoming=answer)
    assert done["progress"]["can_submit"], done["progress"]
    assert not done["question"]
    assert done["knowledge"]["answers"][0]["state"] == "decision"
    assert done["knowledge"]["excluded"][0]["kind"] == "decision"
    assert "private-row" not in json.dumps(app.contexts)
    assert len(app.evaluations) == 2



@pytest.mark.asyncio
async def test_unearned_interview_is_repaired_without_pending_ghosts(app):
    fake = {"question": "分子是否需要排除 flag=X？"}
    done = await app.run(state(), fake, plan())
    assert not done["question"] and done["progress"]["can_submit"]
    assert not done["knowledge"]["issues"]
    assert app.asks == [6]
    assert [x["action"] for x in done["audit"]["steps"]] == ["repair", "submit"]


@pytest.mark.asyncio
async def test_rewording_fact_and_evidence_request_cannot_decide_policy(app):
    start = await app.run(state(BASE+EITHER), alternatives())
    key = start["progress"]["issue_id"]
    changed = alternatives()
    changed["question"] = "边界分数的记录在分母里要算吗？"
    for kind, text, expected in [("fact", "实测有两条这样的记录", "stalled"),
                                 ("unspecified", "还没有想好", "stalled"),
                                 ("need_evidence", "请先核对记录", "trial")]:
        current = await app.run(start, changed, incoming=dict(issue_id=key, response=text, answer_kind=kind))
        assert current["progress"]["status"] == expected, current["progress"]
        assert not current["question"] and not current["progress"]["can_submit"]
        row = next(r for r in current["knowledge"]["issues"] if r["id"] == key)
        assert len(row["asked"]) == 1 and row["state"] != "decided"
        start = current


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"issue_id": "stale"}, {"scope": "left"}, {"response": "暂不决定"}, {"answer_kind": "unspecified"},
    {"response": "我也不知道"}, {"response": "仅本期选择第二个", "scope": "仅本期"},
])
async def test_scope_partial_and_unbound_answer_do_not_decide(app, options):
    start = await app.run(state(BASE+EITHER), alternatives())
    answer = dict(response="选第二个", answer_kind="decision", issue_id=start["progress"]["issue_id"])
    current = await app.run(start, alternatives(), incoming={**answer, **options})
    assert not current["question"] and not current["progress"]["can_submit"]
    assert current["knowledge"]["answers"][-1]["state"] != "decision"


@pytest.mark.asyncio
async def test_rejected_alternative_cannot_replace_choice_or_be_resent_for_review(app):
    start = await app.run(state(BASE+EITHER), alternatives())
    answer = dict(response="选第一项", answer_kind="decision", issue_id=start["progress"]["issue_id"])
    incorrect = plan(variants=[option("gt", EITHER)])
    current = await app.run(start, incorrect, incorrect, incoming=answer)
    assert current["progress"]["status"] == "semantic"
    assert "trial" not in current and "proposal" not in current
    assert len(app.evaluations) == 1


@pytest.mark.asyncio
async def test_zero_interview_and_zero_step_limits(app):
    result = await app.run(state(BASE+EITHER), alternatives(), interviews_left=0)
    assert result["progress"]["status"] == "budget"
    assert not result["question"]
    assert result["trial"] and not any(x["asked"] for x in result["knowledge"]["issues"])
    result = await app.run(result, steps_left=0)
    assert app.asks == [6]
    assert not result["question"] and "trial" not in result and "proposal" not in result


@pytest.mark.asyncio
async def test_probe_before_question_and_no_unauthorized_feedback(app):
    direct = {"question": "flag 实际有哪些编码取值？"}
    result = await app.run(state(), direct)
    assert app.reads == [("T1", ["flag"])]
    assert result["probes"] and not result["question"]
    assert result["progress"]["status"] == "permission"
    assert "secret-code" not in str(app.prompts)
    result = await app.run(state(), direct, plan(), share_values=True)
    assert "secret-code" in str(app.prompts)
    assert result["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_real_harness_menu_includes_bounded_retrieval_and_check_tools(app):
    result = await app.run(state(), {"tool": "retrieve", "args": {"query": "分母"}},
                           {"tool": "profile", "args": {"table": "T1", "columns": ["score"]}}, plan(),
                           share_values=True)
    assert result["progress"]["can_submit"]
    assert [x["action"] for x in result["audit"]["steps"]] == ["retrieve", "profile", "submit"]
    assert app.asks == [6]


@pytest.mark.asyncio
async def test_automatic_trial_refusal_and_no_stale_trial(app):
    done = await app.run(state(), plan())
    app.failures.append(Refusal("query_budget", "private-error"))
    now = await app.run(done, plan(), incoming={"answer_kind": "fact", "response": "补充原文说明"})
    assert now["progress"]["status"] == "budget"
    assert not now["progress"]["can_submit"] and "trial" not in now
    assert now["knowledge"]["trials"][-1]["code"] == "query_budget"
    assert "private-error" not in str(app.contexts)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["member_unconfirmed", "null_identity", "population_gap", "unknown_membership"])
async def test_non_observation_and_missing_rows_never_exclude_or_disclose(app, reason):
    app.failures = [reason]
    result = await app.run(state(), plan())
    assert not result["question"] and result["progress"]["status"] == "data"
    assert "trial" in result and not result["knowledge"]["excluded"]
    assert app.shared == [False]
    assert not result["progress"]["can_submit"]
    assert "private-error" not in str(app.prompts)


@pytest.mark.asyncio
async def test_positive_counterexample_specific_to_key_and_authorized_repair(app):
    app.failures = ["duplicate_fact"]
    text = ALL.replace("唯一键 node_id 和 seq。", "唯一键 node_id。可用 seq 作复合键的另一部分。")
    initial = plan()
    initial["fact"]["keys"] = initial["roster"]["keys"] = ["node_id"]
    done = await app.run(state(text), initial, plan(), share_trial=True)
    assert done["progress"]["can_submit"], done["progress"]
    assert [t["status"] for t in done["knowledge"]["trials"]] == ["failed", "evaluated"]
    assert done["knowledge"]["excluded"][0]["kind"] == "counterexample"
    assert app.asks == [6] and app.shared == [True]
    assert "private-error" not in str(app.prompts) and "private-row" not in str(app.prompts)
    assert "typed" in app.prompts[1][-1]


@pytest.mark.asyncio
async def test_failed_trial_cannot_be_repaired_by_subtraction(app):
    app.failures = ["invalid_date"]
    shorter = plan()
    shorter["variants"][0]["left"]["where"] = None
    result = await app.run(state(), plan(), shorter, shorter, share_trial=True)
    assert not result["progress"]["can_submit"]
    assert len(app.evaluations) == 1
    assert result["trial"]["feedback"]["results"][0]["issue"]["code"] == "invalid_date"
    assert result["proposal"]["variants"][0]["left"]["where"]


@pytest.mark.asyncio
async def test_protect_unchanged_roles_in_correction(app):
    original = await app.run(state(), plan())
    answer = {"answer_kind": "correction", "response": "分母改为 score>6", "scope": "right.score"}
    update = plan()
    update["variants"][0]["right"]["where"] = atom("score", "gt", 6)
    tampered = {**update, "axes": {"memo": "附加分组"}}
    done = await app.run(original, tampered, update, incoming=answer)
    assert done["progress"]["can_submit"], done["progress"]
    assert not done["proposal"]["axes"] and len(app.evaluations) == 2
    assert "恢复" in app.prompts[-1][-1]


@pytest.mark.asyncio
async def test_invalidated_evidence_or_actor_cannot_reuse_history(app):
    original = await app.run(state(), plan())
    original["materials"] = original["materials"].replace("flag=X", "flag=Y")
    with pytest.raises(Refusal, match="失效"):
        await app.run(original, plan())
    with pytest.raises(Refusal, match="主体"):
        await app.run(original, plan(), actor="someone-else")
    assert app.asks == [6]


@pytest.mark.asyncio
async def test_long_unread_range_remains_retrievable_and_checked_independently(app):
    text = BASE + RULE + ("记录为说明文字。" * 1750) + "分母排除 memo=K。"
    book = Sources(state(text))
    assert book.context("目标", True)["未展示段数"] > 0
    last = await book.retrieve(offset=len(text)-9)
    assert "memo=K" in str(last)
    result = await app.run(state(text), plan(), plan())
    assert result["progress"]["status"] == "semantic"
    assert not app.evaluations
    assert len(json.dumps(app.contexts[0], ensure_ascii=False)) < 11000


@pytest.mark.asyncio
async def test_unsupported_temporal_scope_cannot_be_silently_dropped(app):
    result = await app.run(state(ALL+"2025年起生效。"), plan())
    assert result["progress"]["status"] == "semantic" and not app.evaluations
    assert result["knowledge"]["gaps"][0]["slot"] == "scope"



@pytest.mark.asyncio
async def test_two_decisions_are_not_closed_by_one_partial_response(app):
    text = BASE + "分子是否排除 flag=X 待定。分母是否排除 score=5 待定。"
    question = {"question": "分子应排除 flag=X 吗？", "issues": [
        {"slot": "left.flag", "quote": "分子是否排除 flag=X 待定", "question": "分子应排除 flag=X 吗？"},
        {"slot": "right.score", "quote": "分母是否排除 score=5 待定", "question": "分母应排除 score=5 吗？"}]}
    first = await app.run(state(text), question)
    assert len(first["knowledge"]["issues"]) == 2
    assert sum(len(r["asked"]) for r in first["knowledge"]["issues"]) == 1
    answer = dict(issue_id=first["progress"]["issue_id"], answer_kind="decision",
                  response="分子排除 flag=X，分母暂不决定")
    later = await app.run(first, {"question": "分母应排除 score=5 吗？"}, incoming=answer)
    assert later["progress"]["status"] == "interview" and "分母" in later["question"]
    assert later["progress"]["issue_id"] != answer["issue_id"]
    assert later["knowledge"]["answers"][0]["partial"] is True
    assert [r["state"] for r in later["knowledge"]["issues"]] == ["decided", "asked"]
    assert "分母" not in later["progress"]["facts"][0]


@pytest.mark.asyncio
async def test_new_targeted_counterstatement_reopens_decided_issue_only_once(app):
    first = await app.run(state(BASE+EITHER), alternatives())
    key = first["progress"]["issue_id"]
    selected = plan(variants=[option("ge", EITHER)])
    decided = await app.run(first, selected, incoming=dict(issue_id=key, answer_kind="decision", response="第一项"))
    assert decided["progress"]["can_submit"]
    conflict = dict(answer_kind="fact", response="另一份资料的分母规定 score>7。")
    question = {"question": "新资料与原决定的分母下限不同，应以哪种为准？"}
    reopened = await app.run(decided, question, incoming=conflict)
    assert reopened["progress"]["conflicts"] and reopened["progress"]["issue_id"] == key
    assert reopened["progress"]["status"] == "interview"
    assert not reopened["progress"]["can_submit"]
    again = await app.run(reopened, question, incoming=conflict)
    assert not again["question"] and again["progress"]["status"] == "stalled"
    assert len(again["knowledge"]["issues"][0]["asked"]) == 2


@pytest.mark.asyncio
async def test_conflict_discovery_is_independent_of_model_list_and_not_waivable(app):
    text = BASE + RULE + "另一条当前条款要求总体限定 pool=B。"
    proposed = plan(aside=[dict(quote="另一条当前条款要求总体限定 pool=B", reason="不想使用")])
    result = await app.run(state(text), proposed, proposed)
    assert result["progress"]["conflicts"]
    assert not result["question"] and not result["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_historical_illustration_does_not_create_current_restriction(app):
    text = ALL + "旧版示例要求分母排除 memo=H。"
    result = await app.run(state(text), plan(aside=[dict(quote="旧版示例要求分母排除 memo=H", reason="已替代的示例")]))
    assert result["progress"]["can_submit"]
    assert any(x["slot"] == "right.memo" for x in result["knowledge"]["restricted"])


@pytest.mark.asyncio
async def test_request_evidence_revalidates_and_trials_current_alternatives(app):
    first = await app.run(state(BASE+EITHER), alternatives())
    incoming = dict(answer_kind="need_evidence", response="请先告诉我会影响哪些对象", issue_id=first["progress"]["issue_id"])
    result = await app.run(first, {"question": QUESTION}, incoming=incoming)
    assert not result["question"] and result["progress"]["status"] == "trial"
    assert len(app.evaluations) == 2
    assert not result["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_no_authority_from_a_mere_question_or_invented_impact(app):
    msg = {"question": "请您确认一下可以吗？", "issues": [{
        "slot": "right.score", "quote": "score>5", "impact": "改变所有结果", "question": "请您确认一下可以吗？"}]}
    result = await app.run(state(BASE+EITHER), msg, msg)
    assert result["progress"]["status"] == "material"
    assert not result["question"]
    assert not any(r["asked"] for r in result["knowledge"]["issues"])


@pytest.mark.asyncio
async def test_new_source_and_long_material_resume_advance_read_cursor(app):
    text = ALL + "备注文字没有计算含义。" * 1300
    initial = await app.run(state(text), plan())
    point = initial["knowledge"]["unread"]
    assert point is not None
    initial["tables"]["T1"]["snapshot_id"] = "batch-2"
    later = await app.run(initial, plan(), incoming={"answer_kind": "fact", "response": "补充一条文字。"})
    assert later["knowledge"]["unread"] is None or later["knowledge"]["unread"] > point
    assert any("重新核验" in action for action in later["progress"]["actions"])


@pytest.mark.asyncio
async def test_opaque_time_role_and_exceptions_need_actual_support(app):
    text = ALL + "例外，分子不得包含 memo=Y 的对象。"
    result = await app.run(state(text), plan(), plan())
    assert result["knowledge"]["gaps"]
    assert not app.evaluations


@pytest.mark.asyncio
async def test_an_independent_additive_rule_keeps_an_executable_not_equal_sign(app):
    text = "Sum amount when flag!=Q. Unit kg. Unique key node_id and seq. Date work_day."
    v = option(quote=text)
    v.update(population=None, right=None, left=dict(op="sum", field="amount", where=atom("flag", "ne", "Q")),
             meaning="sum eligible amounts")
    result = await app.run(state(text), plan(name="eligible amount", unit="kg", variants=[v]))
    assert result["progress"]["can_submit"]
    assert result["knowledge"]["claims"][0]["support"]["condition.flag"]



@pytest.mark.asyncio
async def test_draft_with_no_independent_roster_stops_without_a_trial(app):
    result = await app.run(state(), plan(roster=None))
    assert result["progress"]["status"] == "material"
    assert not result["question"] and not app.evaluations and not result["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_unsupported_code_triggers_targeted_probe_not_a_vote(app):
    text = ALL.replace("排除 flag=X", "排除未确认记录")
    v = option(quote=text)
    result = await app.run(state(text), plan(variants=[v]))
    assert app.reads == [("T1", ["flag"])] and not app.evaluations
    assert not result["question"] and result["progress"]["status"] == "permission"


@pytest.mark.asyncio
async def test_already_answered_question_cannot_force_a_second_read_or_interview(app):
    question = plan(question="分子是否排除 flag=X？")
    result = await app.run(state(), question, question)
    assert len(app.evaluations) == 1 and not result["question"]
    assert result["progress"]["status"] == "stalled"


@pytest.mark.asyncio
async def test_retry_budget_and_terminal_model_failure_do_not_reuse_live_artifacts(app):
    result = await app.run(state(), plan())
    failure = await app.run(result, Refusal("model_timeout", "local-error"),
                            incoming={"answer_kind": "unspecified", "response": "继续"})
    assert failure["progress"]["status"] == "error"
    assert "proposal" not in failure and "trial" not in failure
    too_short = await app.run(failure, {"tool": "retrieve", "args": {"query": "总体"}}, steps_left=1)
    assert too_short["progress"]["status"] == "budget"
    assert app.asks == [6, 6, 1]
    assert not too_short["question"] and not too_short["progress"]["can_submit"]
    recovered = await app.run(too_short, plan())
    assert recovered["progress"]["status"] == "review"


@pytest.mark.asyncio
async def test_confirmed_position_and_answer_survive_model_failure(app):
    old = await app.run(state(BASE+EITHER), alternatives())
    answer = {"response": "第二项", "answer_kind": "decision", "issue_id": old["progress"]["issue_id"]}
    saved = await app.run(old, Refusal("model_timeout", "local-error"), incoming=answer)
    assert saved["knowledge"]["answers"][0]["state"] == "decision"
    assert "trial" not in saved and "proposal" not in saved
    wrong = plan(variants=[option("ge", EITHER)])
    right = plan(variants=[option("gt", EITHER)])
    current = await app.run(saved, wrong, right)
    assert current["progress"]["can_submit"] and not current["question"]
    assert len(app.evaluations) == 2


@pytest.mark.asyncio
async def test_only_positive_counterexample_is_scoped_to_the_fixed_source(app):
    app.failures = ["duplicate_fact"]
    result = await app.run(state(), plan())
    assert result["knowledge"]["excluded"][0]["current"]
    result["tables"]["T1"]["snapshot_id"] = "other"
    updated = await app.run(result, plan())
    assert not updated["knowledge"]["excluded"][0]["current"]
    assert updated["progress"]["can_submit"]
    assert "private-error" not in str(app.prompts)


@pytest.mark.asyncio
async def test_previous_approved_baseline_kept_for_local_change(app):
    original = await app.run(state(), plan())
    p = original["proposal"]
    base = {**{k: p[k] for k in ("name", "unit", "axes", "fact", "roster", "types")}, "rule": p["variants"][0]}
    old = {**state(), "previous": "prior", "base": base, "readers": ["r"], "lead": "local investigation",
           "feedback": {"record": "ref"}, "question": "请说明要纠正的业务决定。"}
    update = plan()
    update["variants"][0]["right"]["where"]["values"] = [7]
    answer = {"answer_kind": "correction", "response": "分母改为 score>=7"}
    done = await app.run(old, {**update, "name": "renamed"}, update, incoming=answer)
    for k in ("base", "readers", "lead", "feedback", "previous", "object", "zone"):
        assert done[k] == old[k]
    assert done["progress"]["can_submit"] and done["proposal"]["name"] == p["name"]
    assert "local investigation" not in str(app.prompts)


@pytest.mark.asyncio
async def test_nontrivial_quote_must_address_an_actual_claim(app):
    unrelated = "无关的讨论没有给出任何说明"
    result = await app.run(state(ALL+unrelated), plan(variants=[option(quote=unrelated)]), plan())
    assert app.evaluations[0]["proposal"]["variants"][0]["quote"] == RULE
    assert result["progress"]["can_submit"]



@pytest.mark.asyncio
async def test_whole_structured_flow_fits_in_six_steps_without_another_ask(app):
    text = ALL.replace("唯一键 node_id 和 seq。", "唯一键 node_id。也可用 seq 共同标识。")
    app.failures = ["duplicate_fact"]
    bad = plan()
    bad["variants"][0]["left"]["where"] = None
    first = plan()
    first["fact"]["keys"] = first["roster"]["keys"] = ["node_id"]
    result = await app.run(state(text),
                           {"tool": "retrieve", "args": {"query": "身份"}},
                           {"tool": "profile", "args": {"table": "T1", "columns": ["node_id", "seq"]}},
                           plan(issues=[{"slot": "left", "kind": "unrecognized"}]),
                           bad, first, plan(), share_values=True, share_trial=True)
    assert app.asks == [6] and len(app.prompts) == 6
    assert result["progress"]["can_submit"] and not result["question"], result["audit"]["steps"]
    assert [e["action"] for e in result["audit"]["steps"]] == [
        "retrieve", "profile", "repair", "repair", "repair", "submit"]
    assert len(app.evaluations) == 2
    assert all(sum(map(len, prompt)) <= 42000 for prompt in app.prompts)


def test_required_exclusion_must_not_be_optional_on_one_disjunction_branch():
    from app.tally.host.learn_review import anchors, matches
    book = Sources(state())
    need = next(n for n in anchors(book) if n.slot == "left.flag" and n.kind == "test")
    rule = {"population": [], "left": {"where": [[atom("flag", "ne", "X")], [atom("memo", "eq", "Y")]]}}
    assert not matches(need, {}, rule, book, {})
    rule["left"]["where"][1].append(atom("flag", "ne", "X"))
    assert matches(need, {}, rule, book, {})


@pytest.mark.asyncio
async def test_draft_can_never_hide_a_named_outstanding_issue_by_omitting_question(app):
    draft = plan(issues=[{"slot": "scope", "quote": "总体限定 pool=R"}])
    result = await app.run(state(), draft, draft)
    assert result["trial"] and not result["progress"]["can_submit"]
    assert not result["question"] and result["progress"]["open"]


@pytest.mark.asyncio
async def test_an_interview_cannot_be_inferred_from_a_rejected_attempt(app):
    result = await app.run(state(), {"question": "分子是否需要排除 flag=X？"}, steps_left=1)
    assert not result["question"]
    assert all(not row["asked"] for row in result["knowledge"]["issues"])
    assert result["progress"]["status"] == "stalled"



@pytest.mark.asyncio
async def test_different_explicit_periods_are_limited_not_a_same_scope_vote(app):
    text = BASE + RULE.replace("总体限定 pool=R。", "2024年总体限定 pool=R。2025年总体限定 pool=B。")
    result = await app.run(state(text), plan(variants=[option(quote=BASE)]))
    assert not result["progress"]["conflicts"] and not result["question"]
    assert result["progress"]["status"] == "semantic"
    assert not result["progress"]["can_submit"] and not app.evaluations


@pytest.mark.asyncio
async def test_reply_recall_respects_authorization_of_previous_data(app):
    asked = await app.run(state(BASE+EITHER), alternatives())
    incoming = {"response": "采用第一项", "answer_kind": "decision", "issue_id": asked["progress"]["issue_id"]}
    await app.run(asked, plan(variants=[option(quote=EITHER)]), incoming=incoming)
    ctx = app.contexts[-1]
    assert ctx["近期访谈"][-1]["提问"] == QUESTION
    assert ctx["近期访谈"][-1]["编号"] == incoming["issue_id"]
    asked["knowledge"]["shared_data"] = True
    await app.run(asked, plan(variants=[option(quote=EITHER)]), incoming=incoming)
    assert "近期访谈" not in app.contexts[-1] and "上次草案" not in app.contexts[-1]


@pytest.mark.asyncio
async def test_decision_distinguishes_two_operators_on_the_same_boundary(app):
    start = await app.run(state(BASE+EITHER), alternatives())
    reply = {"answer_kind": "decision", "issue_id": start["progress"]["issue_id"],
             "response": "正式采用分母 score>5。"}
    strict_rule = plan(variants=[option("gt", quote=EITHER)])
    result = await app.run(start, strict_rule, incoming=reply)
    assert result["knowledge"]["answers"][-1]["choice"] == 1
    assert result["progress"]["can_submit"]


def test_mentioning_an_excluded_code_does_not_choose_the_inclusion_branch():
    from app.tally.host.learn_knowledge import choose

    one, two = option(), option()
    one["left"]["where"] = [[atom("flag", "eq", "A")]]
    two["left"]["where"] = [[atom("flag", "eq", "B")]]
    p = {"variants": [one, two]}
    sources = Sources(state())
    assert choose("分子排除 flag=A", p, ["left.flag"], sources) is None
    assert choose("见过编码 A", p, ["left.flag"], sources) is None
    assert choose("分子保留 flag=B", p, ["left.flag"], sources) == 1


@pytest.mark.asyncio
async def test_unlabelled_request_for_more_evidence_reopens_action_not_approval(app):
    first = await app.run(state(BASE+EITHER), alternatives())
    reply = {"response": "我需要更多证据才能决定，请先试算两者的影响。"}
    result = await app.run(first, {"question": QUESTION}, incoming=reply)
    assert result["progress"]["status"] == "trial" and not result["progress"]["can_submit"]
    assert result["knowledge"]["answers"][-1]["state"] == "requested"
    assert not result["question"] and len(app.evaluations) == 2
    next_reply = {"response": "无需更多证据，我选择第二项", "answer_kind": "decision"}
    from app.tally.host.learn_knowledge import requests_evidence
    assert not requests_evidence(next_reply["response"])


@pytest.mark.asyncio
async def test_later_proposal_cannot_silently_answer_a_request_to_compare(app):
    first = await app.run(state(BASE + EITHER), alternatives())
    request = dict(issue_id=first["progress"]["issue_id"], answer_kind="need_evidence",
                   response="请先说明两个方案的实际影响，我才能决定。")
    one = plan(variants=[option("gt", quote=EITHER)])
    second = await app.run(first, one, incoming=request)
    assert not second["progress"]["can_submit"] and not second["question"]
    assert len(second["trial"]["feedback"]["results"]) == 2
    assert second["progress"]["issue_id"] == request["issue_id"]


@pytest.mark.asyncio
async def test_answerable_obligation_retains_its_identity_when_a_redraft_fails(app):
    first = await app.run(state(BASE + EITHER), alternatives())
    key = first["progress"]["issue_id"]
    bad = alternatives()
    for v in bad["variants"]:
        v["population"] = None
    held = await app.run(first, bad, bad, incoming=dict(answer_kind="fact", response="仍在核对资料。"))
    assert not held["progress"]["can_submit"] and not held["question"]
    assert held["progress"]["issue_id"] == key
    single = plan(variants=[option("gt", EITHER)])
    chosen = await app.run(held, single, incoming=dict(issue_id=key, answer_kind="decision", response="第二项"))
    assert chosen["progress"]["can_submit"]
    sample = dict(answer_kind="fact", response="抽样观测，分母输入 score=5。")
    observation = await app.run(chosen, {"question": QUESTION}, single, incoming=sample)
    assert not observation["question"] and not observation["progress"]["conflicts"]


@pytest.mark.asyncio
async def test_changing_slot_to_goal_does_not_reset_question_history(app):
    q1 = {"question": QUESTION, "issues": [dict(slot="right.score", question=QUESTION, quote=EITHER)]}
    first = await app.run(state(BASE + EITHER), q1)
    assert first["question"]
    text = "本指标在下限处是否计入？"
    q2 = {"question": text, "issues": [dict(slot="goal", question=text, quote=EITHER)]}
    second = await app.run(first, q2, q2, incoming=dict(response="目前没有更多材料。"))
    assert not second["question"] and sum(len(i["asked"]) for i in second["knowledge"]["issues"]) == 1


@pytest.mark.asyncio
async def test_trial_grant_after_counterexample_opens_only_the_failed_key(app):
    text = ALL.replace("唯一键 node_id 和 seq。", "唯一键 node_id。可用 seq 作复合键的另一部分。")
    bare = plan()
    bare["fact"]["keys"] = bare["roster"]["keys"] = ["node_id"]
    app.failures = ["duplicate_fact", "duplicate_fact"]
    first = await app.run(state(text), bare)
    assert not first["progress"]["can_submit"] and app.shared == [False]
    assert "private-row" not in str(app.prompts)
    done = await app.run(first, bare, plan(), share_trial=True,
                         incoming=dict(answer_kind="need_evidence", response="请验证键对应。"))
    assert done["progress"]["can_submit"] and app.shared == [False, True]
    assert done["proposal"]["fact"]["keys"] == ["node_id", "seq"]


@pytest.mark.parametrize("invert", [False, True])
def test_enumeration_preserves_all_choice_values_and_the_other_mandatory_condition(invert):
    from app.tally.host.learn_review import anchors, matches
    text = "总体仅限 pool=H 或 K 且 flag=Y。" if not invert else "总体排除 pool=H 或 K 且 flag=Y。"
    book = Sources(state(text))
    needs = list(anchors(book))
    condition, extra, connective = needs
    assert condition.alternatives == ("K",)
    assert not condition.disjunct and connective.value == "all" and extra.op == "eq"
    member = dict(field="pool", op="not_in" if invert else "in", values=["H", "K"])
    retain = atom("flag", "eq", "Y")

    def agrees(*branches):
        return all(matches(n, {}, {"population": branches}, book, {}) for n in needs)

    assert agrees([member, retain])
    assert not agrees([{**member, "values": ["H"]}, retain])
    assert not agrees([{**member, "values": ["H", "K", "J"]}, retain])
    assert not agrees([member], [retain])
    assert not agrees([member, retain], [member])
    assert not agrees([{**member, "op": "in" if invert else "not_in"}, retain])


def test_distinct_predicate_disjunction_is_not_an_enumeration():
    from app.tally.host.learn_review import anchors, matches
    book = Sources(state("分子计入 pool=H 或 flag=Y。"))
    needs = list(anchors(book))
    assert needs[-1].value == "any"
    predicates = [atom("pool", "eq", "H"), atom("flag", "eq", "Y")]
    assert all(matches(n, {}, {"left": {"where": [[p] for p in predicates]}}, book, {}) for n in needs)
    assert not matches(needs[-1], {}, {"left": {"where": [predicates]}}, book, {})


@pytest.mark.asyncio
async def test_six_rejected_replies_remain_individually_auditable(app):
    from agentlab_harness.agent.structured import invocation_trace

    result = await app.run(state(), *([{"tool": "unavailable", "args": {}}] * 6))
    assert not result["question"] and result["progress"]["status"] == "budget"
    assert [row["step"] for row in result["audit"]["steps"]] == list(range(1, 7))
    assert all(row["action"] == "repair" for row in result["audit"]["steps"])
    assert invocation_trace.get() is None


@pytest.mark.asyncio
async def test_retired_annotations_do_not_waive_current_conditions_or_authorize_new_literals(app):
    annotation = "旧注释需排除 memo=H"
    text = BASE + RULE.replace("pool=R。", "pool=R，" + annotation + "。")
    normal = plan(variants=[option(quote="总体限定 pool=R")])
    ok = await app.run(state(text), normal)
    assert ok["progress"]["can_submit"] and ok["knowledge"]["restricted"]
    for mistake in (None, {"all": [atom("pool", "eq", "R"), atom("memo", "ne", "H")]}):
        bad = deepcopy(normal)
        bad["variants"][0]["population"] = mistake
        bad["basis"] = {"population.memo": annotation}
        fail = await app.run(state(text), bad, bad)
        assert not fail["progress"]["can_submit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operator,ok", [("ge", False), ("gt", True)])
async def test_a_named_boundary_requires_an_independent_operator_match(app, operator, ok):
    draft = alternatives()
    label = "备选规则，不含端点"
    draft["variants"][int(ok)]["meaning"] = label
    initial = await app.run(state(BASE + EITHER), draft)
    choice = plan(variants=[option(operator, quote=EITHER)])
    answer = dict(issue_id=initial["progress"]["issue_id"], answer_kind="decision", response=label)
    final = await app.run(initial, choice, choice, incoming=answer)
    assert final["progress"]["can_submit"] is ok


@pytest.mark.asyncio
async def test_named_calls_are_scoped_to_one_authorized_action_per_step(app):
    from agentlab_harness.agent.structured import accept_named_calls

    result = await app.run(state(),
                           {"retrieve": [{"query": "范围"}, {"query": "条件"}]},
                           {"profile": {"columns": ["score"], "table": "T1"}, "question": "?"},
                           {"tool": "profile", "args": {"columns": ["score"], "table": "T1"}, "extra": True},
                           {"retrieve": [{"query": "分母"}]},
                           {"profile": [{"columns": ["score"], "table": "T1"}]}, plan(), share_values=True)
    assert result["progress"]["can_submit"] and app.reads == [("T1", ["score"])]
    assert [x["action"] for x in result["audit"]["steps"]] == ["repair"]*3 + ["retrieve", "profile", "submit"]
    assert result["audit"]["steps"][3]["envelope"] == "named"
    assert not accept_named_calls.get()


@pytest.mark.asyncio
async def test_physical_mapping_needs_observations_before_trial(app):
    mapping = "pool 和 memo 中按本批取值确定对应列。"
    result = await app.run(state(ALL + mapping), plan())
    assert result["progress"]["status"] == "permission"
    assert not result["question"] and not app.evaluations
    assert app.reads == [("T1", ["pool", "memo"])]


@pytest.mark.parametrize("incomplete,second,permitted", [
    (False, ["A"], True), (True, ["A"], False), (False, ["A", "B"], False)])
@pytest.mark.asyncio
async def test_mapping_requires_a_distinguishing_observation_across_columns(incomplete, second, permitted):
    text = "flag 与 memo 中，实际同时包含 A 和 B 的那一列表示状态。"
    material = state(text)
    book = Sources(material)
    summary = {"flag": {"common": [["A", 3], ["B", 1]], "distinct": 2},
               "memo": {"common": [[v, 1] for v in second], "distinct": len(second) + int(incomplete)}}
    session = SimpleNamespace(work={"probes": [dict(tool="profile", table="T1", status="observed",
                                                     summary=summary)]}, turn=SimpleNamespace(share_values=True))
    prop = active.learning.validate_proposal(plan(variants=[option(quote=text)]), material["tables"], text)["proposal"]
    result = await active.Session.verify_mapping(session, book.parts[0], prop)
    if permitted:
        assert result is None
    else:
        assert result.status == "data"


@pytest.mark.asyncio
async def test_axis_dependency_does_not_extend_the_fact_key_or_relax_scope(app):
    text = ALL + "每个对象的分组属性 memo 只有唯一归属。"
    good = plan(axes={"memo": "组别"})
    observed = await app.run(state(text), good)
    assert observed["progress"]["can_submit"], observed["progress"]
    bad = await app.run(state(text), plan(), plan())
    assert not bad["progress"]["can_submit"]
    assert any(x["slot"] == "axes.memo" for x in bad["knowledge"]["gaps"])


@pytest.mark.asyncio
async def test_explicit_policy_options_do_not_require_both_filters_in_each_variant(app):
    source = BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母计数。方案甲：分母仅计 score>=5。方案乙：分母仅计 score>5。"
    proposed = plan(variants=[option("ge", "方案甲：分母仅计 score>=5"), option("gt", "方案乙：分母仅计 score>5")],
                    question=QUESTION)
    result = await app.run(state(source), proposed, proposed)
    assert result["progress"]["status"] == "interview", result["progress"]
    assert len(result["trial"]["feedback"]["results"]) == 2
    assert not result["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_partition_and_grain_are_not_row_predicates_and_retired_notes_cannot_define_a_rule(app):
    text = ALL + "memo 是分区。每一天同一 node_id 下相同的 seq 计作一项任务。旧报表的批注：只计 score 为7。"
    valid = plan(axes={"memo": "位置"})
    result = await app.run(state(text), valid, valid)
    assert result["progress"]["can_submit"], result["progress"]
    assert result["knowledge"]["restricted"]
    missing = await app.run(state(text + "现行规定只计 memo=G。"), valid, valid)
    assert not missing["progress"]["can_submit"]
    assert any(item["slot"].endswith(".memo") for item in missing["knowledge"]["gaps"])


@pytest.mark.asyncio
async def test_attributed_alternatives_share_only_their_explicit_decision(app):
    common = "总体限定 pool=R。分子计数，排除 flag=X。分母计数。"
    one, two = "成员建议分母按 score>=5", "另一方主张分母按 amount>=5"
    text = BASE + common + one + "；" + two + "。二者择一，不得混合。"
    first, second = option(quote=one), option(quote=two)
    second["right"]["where"]["field"] = "amount"
    second["meaning"] = "改按数量"
    choice = plan(variants=[first, second], question="分母应按 score 还是 amount 限定？")
    result = await app.run(state(text), choice, choice)
    assert result["progress"]["status"] == "interview", result["progress"]
    assert len(result["trial"]["feedback"]["results"]) == 2
    fused = deepcopy(choice)
    fused["variants"][0]["right"]["where"] = {"all": [v["right"]["where"] for v in choice["variants"]]}
    failed = await app.run(state(text), fused, fused)
    assert not failed.get("trial") and any("互斥" in g["problem"] for g in failed["knowledge"]["gaps"])
    answer = dict(issue_id=result["progress"]["issue_id"], response="选择第二项", answer_kind="decision")
    after = await app.run(result, plan(variants=[second]), plan(variants=[second]), incoming=answer)
    assert after["progress"]["can_submit"], after["progress"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,values,missing,share", [
    ("review", ["R34", "B1"], 0, True), ("data", ["R34", "R1"], 0, True),
    ("data", ["R34", "B1"], 1, True), ("permission", ["R34", "B1"], 0, False),
    ("data", ["A34", "B1"], 0, True)])
async def test_code_binding_requires_a_unique_material_designation_and_complete_authorized_profile(
        app, monkeypatch, status, values, missing, share):
    text = BASE + "总体仅纳入 pool 优先类。优先类指 pool 列中以 R 开头的唯一完整代码。" + RULE.split("。", 1)[1]
    draft = option(quote="总体仅纳入 pool 优先类")
    draft["population"]["values"] = ["R34"]
    def tools(s, p, work, turn):
        @tool
        async def profile(table: str, columns: list[str]):
            """取值核验。"""
            assert columns == ["pool"] and table == "T1"
            app.reads.append(table)
            summary = {"pool": {"common": [[v, 1] for v in values], "distinct": len(values) + missing}}
            work["probes"].append(dict(tool="profile", status="observed", table=table, summary=summary))
            return {"summary": summary}
        return [profile]
    monkeypatch.setattr(active, "tools_for", tools)
    proposed = plan(variants=[draft])
    result = await app.run(state(text), proposed, proposed, share_values=share)
    assert result["progress"]["status"] == status, result["progress"]
    assert bool(result.get("trial")) == (status == "review")
    assert len(app.reads) == int(share)


def test_an_opinion_cannot_waive_an_adjacent_mandatory_comparison():
    from app.tally.host.learn_review import anchors

    needs = list(anchors(Sources(state("一人认为 score 至少 4，同时正式规定 amount>3。"))))
    assert [(n.field, n.choice) for n in needs if n.kind == "test"] == [("score", True), ("amount", False)]


@pytest.mark.parametrize(("one", "two", "extra", "expected"), [
    (["A", "B"], ["A"], 0, "flag"), (["A", "B"], ["A"], 1, None),
    (["A"], ["D"], 0, None), (["A", "B"], ["B", "A"], 0, None),
    (["AA", "B"], ["A", "B"], 0, "memo")])
def test_mapping_evidence_starts_with_the_declared_set_and_never_infers_it_from_observations(
        one, two, extra, expected):
    from app.tally.host.learn_sources import column_evidence

    book = Sources(state("实际同时出现 A 和 B 的列才可以在 flag 与 memo 中选用。"))
    probe = {key: dict(common=[[v, 1] for v in values], distinct=len(values)+(extra if key == "memo" else 0))
             for key, values in (("flag", one), ("memo", two))}
    result = column_evidence(book.parts[0], probe)
    assert result["条件"] == ["A", "B"]
    assert result["可定位"] == expected
    assert column_evidence(book.parts[0], {"flag": probe["flag"]}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt, quota, outcome", [
    ("分母的资格规则应如何认定？", 1, "interview"),
    ("分母的资格规则应如何认定？", 0, "budget"),
    ("分子是否要排除 flag=X？", 1, "semantic"),
    ("请确认一下", 1, "semantic")])
async def test_unexecutable_policy_choice_is_a_question_only_when_authority_is_actually_missing(
        app, prompt, quota, outcome):
    declaration = "总体限定 pool=R。分子计数，排除 flag=X。分母计数。"
    text = BASE + declaration + "分母仅纳入有效对象。分母资格定义尚未确认。"
    v = option(quote=declaration)
    v["right"]["where"] = None
    incomplete = plan(variants=[v], question=prompt)
    result = await app.run(state(text), incomplete, incomplete, interviews_left=quota)
    assert result["progress"]["status"] == outcome, result["progress"]
    assert bool(result["question"]) is (outcome == "interview")
    assert not result.get("proposal") and not app.evaluations
    assert not result["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_missing_explicit_comparison_is_not_a_licence_to_interview(app):
    text = ALL + "分母的业务依据仍待确认。"
    missing = option()
    missing["right"]["where"] = None
    incomplete = plan(variants=[missing], question="分母是否需要限制 score？")
    result = await app.run(state(text), incomplete, incomplete)
    assert not result["question"] and not app.evaluations
    assert result["knowledge"]["gaps"]


@pytest.mark.asyncio
async def test_absent_selection_is_not_permission_to_combine_suggested_rules(app):
    text = ALL + "成员建议分母同时限制 amount>=6，其他人尚未确认。"
    draft = plan()
    draft["variants"][0]["right"]["where"] = {"all": [atom("score", "ge", 5), atom("amount", "ge", 6)]}
    result = await app.run(state(text), draft, draft)
    assert not result["progress"]["can_submit"]
    assert not result["question"] and result["progress"]["open"]


def test_reference_index_supports_qualified_codes_and_scopes_explicit_punctuation_names():
    from app.tally.host.learn_review import code_references

    for label, prefix in [("星号", "*"), ("横线", "横线"), ("“星号”", "星号"), ("+", "+")]:
        text = f"分母只计 flag 高优且有效的记录。另有说明，高优是 flag 栏中以{label}开头的完整编码。"
        use, part, observed = next(code_references(Sources(state(text))))
        assert (use.slot, use.value, use.op, observed) == ("right.flag", "高优", "eq", prefix)
    assert not list(code_references(Sources(state(text.replace("高优是", "不确定高优是")))))


@pytest.mark.parametrize("limit, op, value", [("严格大于九次", "gt", "9"), ("低于二十一", "lt", "21"),
                                                ("不少于八", "ge", "8"), ("为七", "eq", "七")])
def test_textual_comparisons_preserve_operator_and_codes(limit, op, value):
    from app.tally.host.learn_review import anchors

    needs = [n for n in anchors(Sources(state("score " + limit + "才有效。"))) if n.kind == "test"]
    assert [(n.value, n.op) for n in needs] == [(value, op)]


def test_literal_delimiters_and_the_following_noun_do_not_extend_unquoted_values():
    from app.tally.host.learn_review import anchors
    for word, expected in (("真", "真"), ("“真的词”", "真的词")):
        text = f"只计 pool 为西或东、同时 flag 为{word}的数据。"
        items = [n for n in anchors(Sources(state(text))) if n.kind in ("test", "connective")]
        assert [n.value for n in items] == ["西", expected, "all"]
        assert items[0].alternatives == ("东",)


@pytest.mark.asyncio
async def test_choice_by_source_attribution_and_explicit_withdrawal(app):
    common = "总体限定 pool=R。分子计数，排除 flag=X。分母计数。"
    one, two = "甲组建议分母按 score>=5", "乙组主张分母按 amount>=5"
    text = BASE + common + one + "；" + two + "。二者择一，不得混合。"
    first, second = option(quote=one), option(quote=two)
    second["right"]["where"]["field"] = "amount"
    second["meaning"] = "改按数量"
    draft = plan(variants=[first, second], question="分母应按 score 还是 amount 限定？")
    result = await app.run(state(text), draft)
    answer = dict(issue_id=result["progress"]["issue_id"], response="采纳乙组的意见", answer_kind="decision")
    chosen = plan(variants=[dict(second, quote=answer["response"])])
    accepted = await app.run(result, chosen, chosen, incoming=answer)
    assert accepted["progress"]["can_submit"], accepted["progress"]
    assert accepted["knowledge"]["answers"][-1]["choice"] == 1
    reopened = await app.run(accepted, draft, draft, incoming=dict(answer_kind="correction", response="撤回前次决定。"))
    assert reopened["question"] == draft["question"], reopened["progress"]
    assert not reopened["progress"]["can_submit"]
    assert not any(n.get("current") for n in reopened["knowledge"]["excluded"])
    for reply in ["采纳未知组的意见", "采纳乙组的意见，分母按 score>=5", "不赞成乙组的意见"]:
        attempt = plan(variants=[dict(second, quote=reply)])
        rejected = await app.run(result, attempt, attempt, incoming={**answer, "response": reply})
        assert rejected["knowledge"]["answers"][-1]["state"] != "decision"
        assert not rejected["progress"]["can_submit"]


@pytest.mark.asyncio
async def test_a_named_qualification_requires_the_actual_predicate_not_a_column_disclaimer(app):
    text = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入合格的对象。"
            "目录字段含 score 和 flag，不含合格标志位。score 严格大于五次才合格。")
    for op, good in (("gt", True), ("ge", False)):
        x = option(op, quote="分母只纳入合格的对象")
        result = await app.run(state(text), plan(variants=[x]), plan(variants=[x]))
        assert result["progress"]["can_submit"] is good, result["progress"]
    assert len(app.evaluations) == 1
    text = text.replace("目录字段含", "计入记录有")
    x = option("gt", quote="分母只纳入合格的对象")
    blocked = await app.run(state(text), plan(variants=[x]), plan(variants=[x]))
    assert not blocked["progress"]["can_submit"] and blocked["knowledge"]["gaps"]


def test_a_leading_choice_marker_is_an_observation_without_invented_options():
    from app.tally.host.learn_review import anchors, exclusive_groups
    book = Sources(state("二者择一。总体限定 pool=R。"))
    needs = list(anchors(book))
    assert needs[0].kind == "exclusive" and needs[0].text(book) == "二者择一"
    assert not list(exclusive_groups(needs))
    assert any(n.kind == "test" and n.value == "R" for n in needs)


def test_enumeration_distinguishes_union_of_branches_from_intersection_of_atoms():
    from app.tally.host.learn_review import anchors, matches

    book = Sources(state("总体仅限 pool=H 或 K。"))
    condition, = list(anchors(book))
    h, k = atom("pool", "eq", "H"), atom("pool", "eq", "K")
    either = dict(field="pool", op="in", values=["H", "K"])

    def covers_source(*branches):
        return matches(condition, {}, {"population": branches}, book, {})

    assert covers_source([h], [k])
    assert covers_source([either])
    assert not covers_source([h, k])
    assert not covers_source([either, h])
    assert covers_source([either, h], [k])


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["complete", "missing", "inverted", "other_role", "weakened", "unresolved"])
async def test_an_action_defined_by_a_separate_code_is_required_on_every_qualifying_branch(app, mutation):
    # Separate definitions are real evidence, not an implicit mapping of 未 to false.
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
    result = await app.run(state(text), plan(variants=[draft]), plan(variants=[draft]))
    assert result["progress"]["can_submit"] is (mutation == "complete"), result["progress"]
    assert len(app.evaluations) == int(mutation == "complete")
    if mutation == "complete":
        refs = result["knowledge"]["claims"][0]["support"]["left.memo"]
        assert any("未封存的项" in text[i:j] for i, j, _ in refs)
        assert any("可用" in text[i:j] for i, j, _ in refs)


def test_source_linking_uses_literals_and_requires_an_independent_predicate_occurrence():
    from app.tally.host.learn_review import predicate_links

    book = Sources(state("记录须满足入册且未归档的要求。未归档为档位新。"))
    assert not list(predicate_links(book))
    batch = state("原版说明。未归档为档位新。分母仅计完成且未归档的记录。")
    batch["tables"]["T1"]["columns"]["档位"] = "TEXT"
    use, declaration, label = list(predicate_links(Sources(batch)))[0]
    assert label == "未归档"
    assert (use.slot, use.op, use.value) == ("right.档位", "eq", "新")
    assert declaration.body == "未归档为档位新。"
    batch["materials"] = "旧版说明未归档为档位新。分母仅计完成且未归档的记录。"
    assert not list(predicate_links(Sources(batch)))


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
    initial = state(source)
    initial["tables"]["T1"]["columns"].update(日班="INTEGER", 夜班="INTEGER")
    variants = []
    for name, sentence in zip(["日班", "夜班"], clauses):
        opt = option(quote=sentence)
        opt.update(meaning=name + "值", right=dict(op="count", field=None, where=atom(name, "ge", 4)))
        variants.append(opt)
    proposal = plan(variants=variants, question="分母按日班还是夜班限定？")
    first = await app.run(initial, proposal, proposal)
    assert first["progress"]["status"] == "interview", first["progress"]
    answer = dict(issue_id=first["progress"]["issue_id"], answer_kind="decision", response=reply)
    second = plan(variants=[dict(variants[1], quote=reply)])
    after = await app.run(first, second, second, incoming=answer)
    assert (after["knowledge"]["answers"][-1]["state"] == "decision") is selected, after["progress"]
    assert after["progress"]["can_submit"] is selected, after["progress"]
    if selected:
        revoke = dict(answer_kind="correction", response="撤回夜班组先前的意见。")
        again = await app.run(after, proposal, proposal, incoming=revoke)
        assert again["progress"]["status"] == "interview", again["progress"]
        assert again["knowledge"]["answers"][-1]["state"] == "withdrawal"


@pytest.mark.parametrize("prior,description", [("两列分别存放 score 和 amount", True),
                                                 ("这张表有 score、amount", True),
                                                 ("计入的记录有 score 和 amount", False)])
def test_dictionary_absence_is_distinct_from_a_negative_qualification(prior, description):
    from app.tally.host.learn_review import anchors
    needs = list(anchors(Sources(state(prior + "，不含晋级标记。"))))
    assert any(n.kind == "absent_column" for n in needs) == description
    assert any(n.kind == "restriction" and n.op == "negative" for n in needs) != description


@pytest.mark.asyncio
async def test_signed_change_to_evidence_does_not_imply_a_new_effectivity_vote(app):
    text = ALL + "提供者已签署调整单并补报数据。"
    extra = plan(question="补报数据何时生效？")
    result = await app.run(state(text), extra, plan())
    assert result["progress"]["can_submit"], result["progress"]
    assert not result["question"] and len(app.prompts) == 2
    assert not any(i["asked"] for i in result["knowledge"]["issues"])
    assert not result["knowledge"]["answers"]
    for appendix in ("补报调整尚未签署。", "提供者签署调整单，另有适用期待定。"):
        open_issue = await app.run(state(ALL+appendix), extra, extra)
        assert not open_issue["progress"]["can_submit"]


@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.asyncio
async def test_explicit_recorded_codes_precede_decision_and_cannot_be_set_by_distribution(app, monkeypatch, allow):
    slot = "分区"
    doc = BASE + "总体仅含东分区。东分区记为甲，西分区记为乙。分子计数，排除 flag=X。分母只计 score>=5。"
    task = state(doc)
    task["tables"]["T1"]["columns"][slot] = "TEXT"
    before = option(quote="总体仅含东分区")
    before["population"] = atom(slot, "eq", "东分区")
    corrected = deepcopy(before)
    corrected["population"]["values"] = ["甲"]

    def tools(s, p, work, turn):
        @tool
        async def profile(table: str, columns: list[str]):
            """读列。"""
            assert columns == [slot]
            app.reads.append(table)
            summary = {slot: {"common": [["乙", 61], ["甲", 1]], "distinct": 2}}
            work["probes"].append(dict(tool="profile", status="observed", table=table, summary=summary))
            return {"summary": summary}
        return [profile]
    monkeypatch.setattr(active, "tools_for", tools)
    first, second = [plan(variants=[x]) for x in [before, corrected]]
    result = await app.run(task, first, second, second, share_values=allow)
    assert result["progress"]["can_submit"], result["progress"]
    assert len(app.reads) == int(allow)
    assert len(app.evaluations) == 1
    assert result["proposal"]["variants"][0]["population"][0][0]["values"] == ["甲"]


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
    doc = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入入围的对象。"
           "由规则组裁定入围标准，尚未制定正式定义。有人建议 score 至少五。")
    one = option(quote="分母只纳入入围的对象")
    two = option("gt", quote=one["quote"])
    variants = plan(variants=[one, two], question="请问入围采用哪种标准？")
    first = await app.run(state(doc), variants, variants)
    assert first["progress"]["status"] == "interview", first["progress"]
    assert not first.get("trial") and first["question"]
    pending = await app.run(first, dict(question=first["question"]), dict(question=first["question"]),
                            incoming=dict(response="需要更多证据才能决定", answer_kind="need_evidence"))
    assert not pending["question"]
    final = plan(variants=[dict(two, quote=document)])
    result = await app.run(pending, final, final, incoming=dict(response=document, answer_kind="fact"))
    assert result["progress"]["can_submit"] is eligible, result["progress"]
    assert all(i["state"] != "decided" for i in result["knowledge"]["issues"])
    if eligible:
        assert result["knowledge"]["answers"][-1]["state"] == "lead"
        assert any(i.get("document") and i["state"] == "evidenced" for i in result["knowledge"]["issues"])


@pytest.mark.asyncio
@pytest.mark.parametrize("message,live", [
    ("原规定已被规则组撤销。", False),
    ("规则组签发的规定没有被撤销。", True),
    ("其他部门的值班规定已作废。", True),
    ("入围标准已经作废。", False),
])
async def test_document_retraction_invalidates_only_the_linked_evidence(app, message, live):
    doc = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入入围的对象。"
           "由规则组裁定入围标准，尚未制定正式定义。有人建议 score 至少五。")
    one = option(quote="分母只纳入入围的对象")
    two = option("gt", quote=one["quote"])
    variants = plan(variants=[one, two], question="请问入围采用哪种标准？")
    initial = await app.run(state(doc), variants, variants)
    document = "规则组新签发长期规定。score 大于五才入围。"
    rule = plan(variants=[dict(two, quote=document)])
    evidence = await app.run(initial, rule, rule, incoming=dict(response=document, answer_kind="fact"))
    assert evidence["progress"]["can_submit"], evidence["progress"]
    current = await app.run(evidence, rule, rule, incoming=dict(response=message, answer_kind="fact"))
    assert current["progress"]["can_submit"] is live, current["progress"]
    issue = next(i for i in current["knowledge"]["issues"] if i["slot"] == "condition.score")
    assert (issue["state"] == "evidenced") is live
    if not live:
        assert issue["reopened"] == 3
        assert issue["document"]["verification"] == "withdrawn"
        assert current["knowledge"]["answers"][0]["state"] == "withdrawn"


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("wording", ["达标依哪位负责人的正式判据？", "达标的正式尺度是什么？", "达标按何标准认定？"])
async def test_missing_class_delegation_without_a_proposal(app, complete, wording):
    doc = (BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母计数。只纳入达标的对象。"
           "达标的正式判据未附，须由审校组定。观察员建议 score 至少五，登记员主张 score 大于五。二人均无权裁决。")
    one = option(quote="观察员建议 score 至少五")
    two = option("gt", quote="登记员主张 score 大于五")
    draft = (plan(variants=[one, two], question=wording) if complete else {"question": wording})
    ask = await app.run(state(doc), draft, draft)
    assert ask["question"] == wording, ask["progress"]
    assert ask["progress"]["status"] == "interview" and not ask.get("trial")
    prior = await app.run(ask, draft, draft, incoming={"response": "请补充证据再确认", "answer_kind": "need_evidence"})
    assert not prior["question"]
    report = "审校组新签发的达标规定写明，score 大于五才达标。长期适用。"
    revised = plan(variants=[dict(two, quote=report)])
    verified = await app.run(prior, revised, revised, incoming={"response": report, "answer_kind": "fact"})
    assert verified["progress"]["can_submit"], verified["progress"]
    assert not any(i["state"] == "decided" for i in verified["knowledge"]["issues"])


@pytest.mark.asyncio
async def test_an_authorised_definition_is_not_an_invitation_to_reconfirm(app):
    source = BASE + "总体限定 pool=R。分子计数，排除 flag=X。分母只纳入达标的对象。达标由审校组定。score 大于五才达标。"
    done = await app.run(state(source), {"question": "达标的正式判据是什么？"},
                         plan(variants=[option("gt", quote="score 大于五才达标")]))
    assert not done["question"] and done["progress"]["can_submit"], done["progress"]


@pytest.mark.asyncio
@pytest.mark.parametrize("consent,aligned", [(True, True), (True, False), (False, True)])
async def test_check_snapshot_amendment_uses_both_sources_before_asking(app, monkeypatch, consent, aligned):
    material = ALL + "已签署的清单变更。撤去 2032-01-09 西区 A15 并补录同日西区 A18。"
    note = "本批原来的调整是否已同步，是否影响总体？"

    def tools(s, p, work, turn):
        @tool
        async def check_correspondence(table: str, keys: list[str], day: str, other_table: str,
                                       other_keys: list[str], other_day: str):
            """查核。"""
            assert table == "T1" and other_table == "T2"
            assert keys == other_keys == ["node_id", "seq"] and day == other_day == "work_day"
            app.reads.append("join")
            return {"summary": {"one_to_one": "no_counterexample" if aligned else "counterexample"}}

        @tool
        async def check_distribution(table: str, columns: list[str], types: dict):
            """看分布。"""
            assert table == "T1" and columns == ["work_day", "node_id", "seq"]
            assert types == {"work_day": "date", "node_id": "identity", "seq": "identity"}
            app.reads.append("distinct")
            return {"summary": {"common": [[["2032-01-09", "西区", "A18"], 1]], "distinct": 1, "unknown": 0}}
        return [check_correspondence, check_distribution]

    monkeypatch.setattr(active, "tools_for", tools)
    before = plan(question=note, unresolved=[note])
    result = await app.run(state(material), before, plan(), share_values=consent)
    assert not result["question"]
    assert app.reads == (["join", "distinct"] if consent and aligned else ["join"] if consent else [])
    assert result["progress"]["can_submit"] is (consent and aligned), result["progress"]
    assert ("完整的联合键域" in app.prompts[-1][-1]) is (consent and aligned)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["explicit", "incomplete", "collision", "ambiguous", "untouched", "no_permission"])
async def test_literal_grounding_requires_a_bijection_and_preserves_other_paths(app, monkeypatch, kind):
    slot = "分区"
    doc = BASE + "总体仅含东分区。东分区记为甲，西分区记为乙。分子计数，排除 flag=X。分母按 score>=5 还是 score>5 待定。"
    if kind == "ambiguous":
        doc += "东分区记为乙。"
    task = state(doc)
    task["tables"]["T1"]["columns"][slot] = "TEXT"
    variants = []
    for op in ("gt", "ge"):
        opt = option(op, quote="总体仅含东分区")
        opt["population"] = atom(slot, "eq", "甲" if kind == "untouched" else "东分区")
        variants.append(opt)

    def tools(s, p, work, turn):
        @tool
        async def profile(table: str, columns: list[str]):
            """取值。"""
            app.reads.append(table)
            common = [["甲", 7], ["东分区" if kind == "collision" else "乙", 3]]
            summary = {slot: {"common": common, "distinct": 3 if kind == "incomplete" else 2, "nulls": 0}}
            work["probes"].append(dict(tool="profile", table=table, summary=summary, status="observed"))
            return {"summary": summary}
        return [profile]

    monkeypatch.setattr(active, "tools_for", tools)
    before = plan(variants=variants, question=QUESTION)
    after = await app.run(task, before, before, share_values=kind != "no_permission")
    assert len(app.reads) <= 1
    if kind in ("explicit", "untouched"):
        assert after["question"] == QUESTION, after["progress"]
        assert len(app.evaluations) == 1
        assert [v["population"][0][0] for v in after["proposal"]["variants"]] == [atom(slot, "eq", "甲")] * 2
        assert [v["right"]["where"][0][0]["op"] for v in after["proposal"]["variants"]] == ["gt", "ge"]
        assert bool(after["knowledge"].get("adjustments")) is (kind == "explicit")
    else:
        assert not after.get("trial") and not after["question"]
        assert not after["progress"]["can_submit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["", "wrong_day", "wrong_side", "unknown_code", "unsourced", "partial_list",
                                   "duplicate", "not_complete", "extra_claim", "wrong_order"])
async def test_joint_ledger_check_is_supported_by_records_not_a_model_waiver(app, monkeypatch, error):
    await check_moves(app, monkeypatch, error, "清单变更已签署，删除 2032-01-09 东区 B2，新增同日东区 B4。")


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
async def test_matching_domain_cannot_confirm_a_nonbinding_notice(app, monkeypatch, removal, insertion, tail, valid):
    doc = f"清单变更已签署，{removal} 2032-01-09 东区 B2，{insertion}同日东区 B4{tail}。"
    await check_moves(app, monkeypatch, "" if valid else "unasserted", doc)


async def check_moves(app, monkeypatch, error, notice, claim=None):
    doc = ALL + notice
    removed = ["2032-01-09", "东区", "B2"]
    added = ["2032-01-09", "东区", "B4"]

    def tools(s, p, work, turn):
        @tool
        async def check_correspondence(table: str, keys: list[str], day: str, other_table: str,
                                       other_keys: list[str], other_day: str):
            """对账。"""
            app.reads.append("join")
            return {"summary": {"one_to_one": "no_counterexample"}}

        @tool
        async def check_distribution(table: str, columns: list[str], types: dict):
            """核实完整对象。"""
            app.reads.append("domain")
            return {"summary": {"common": [[added, 1]], "distinct": 2 if error == "not_complete" else 1,
                                "unknown": 0, "matched": 1, "excluded": 0}}
        return [check_correspondence, check_distribution]

    monkeypatch.setattr(active, "tools_for", tools)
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
    result = await app.run(state(doc), draft, check, check, check, check, check, share_values=True)
    assert result["progress"]["can_submit"] is (not error), result["progress"]
    if not error:
        assert result.get("trial") and len(app.evaluations) == 1 and result["proposal"]["unresolved"] == []
        assert app.reads == ["join", "domain"]
        assert result["knowledge"]["adjustments"][-1]["claim"] == q
        if claim:
            assert result["knowledge"]["adjustments"][-1]["scope"] == "snapshot"
            assert not result["knowledge"]["answers"]
        assert not result["question"]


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
def test_omitted_line_break_requires_a_unique_contiguous_source(source, excerpt, restored):
    book = Sources(state(source))
    assert book.restore_line_breaks(excerpt) == restored


@pytest.mark.asyncio
async def test_review_uses_the_literal_source_and_unambiguous_predicate_path(app):
    source = RULE.replace("。分子", "。\n分子")
    attempt = plan(basis={"left.where": "排除 flag=X"})
    result = await app.run(state(BASE+source), attempt)
    assert result["progress"]["can_submit"]
    assert result["proposal"]["variants"][0]["quote"] == source
    adjustment = result["knowledge"]["adjustments"][-1]
    assert adjustment["kind"] == "source" and "left.flag" in adjustment["basis"]
    lo, hi = result["locations"][0]
    assert result["materials"][lo:hi] == source
    assert result["knowledge"]["claims"][0]["support"]["left.flag"]
    assert len(app.prompts) == len(app.evaluations) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["wrong_source", "missing", "other_side", "collision", "unknown"])
async def test_structural_basis_cannot_invent_or_broaden_evidence(app, reason):
    key = "left.where" if reason != "unknown" else "left.misspelled"
    hint = {"wrong_source": "pool=R", "missing": "没有这样的原文", "other_side": "score>=5"}
    basis = {key: hint.get(reason, "排除 flag=X")}
    if reason == "collision":
        basis["left.flag"] = "排除 flag=X"
    draft = plan(basis=basis)
    result = await app.run(state(), *([draft]*6))
    assert not result["progress"]["can_submit"] and not app.evaluations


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
async def test_current_physical_effect_is_not_authority_to_decide_policy(app, monkeypatch, claim, qualification, valid):
    doc = "已签署的变更清单：删除 2032-01-09 东区 B2，新增同日东区 B4。" + qualification
    await check_moves(app, monkeypatch, "" if valid else "scope", doc, claim)

@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["both_roles", "named", "no_permission", "conflict", "unspecified",
                                   "unrelated", "withdrawn", "multiple", "different_source", "unconfirmed",
                                   "repeated", "drift", "other_binding", "other_key"])
async def test_control_mapping_must_be_sourced_checked_and_proposed(app, monkeypatch, case):
    scope = "本次事前独立登记与实际记录都按相同业务日和标识对照。"
    if case == "named":
        scope = "expected 另为独立应报名册，按业务日和相同标识核对。"
    if case == "unrelated":
        scope = "附件 expected 仅供示例，非独立清单。"
    if case == "unspecified":
        scope = ""
    if case == "withdrawn":
        scope = "事前独立登记已经作废，与实际数据不再对应。"
    data = state(BASE+scope+EITHER)
    if case == "different_source":
        data["tables"]["T2"]["source_id"] = "other"
    if case == "multiple":
        data["tables"]["T3"] = dict(data["tables"]["T2"], table="third")
    stub = alternatives()
    stub["roster"] = None

    def available(s, p, work, turn):
        @tool
        async def check_correspondence(table: str, keys: list[str], day: str, other_table: str,
                                       other_keys: list[str], other_day: str):
            """Confirm or challenge a provisional common identity."""
            assert table=="T1" and other_table=="T2" and keys==other_keys==["node_id","seq"]
            assert day==other_day=="work_day"
            app.reads.append("pair")
            status = {"conflict":"counterexample", "unconfirmed":"insufficient"}.get(case,"no_counterexample")
            return {"summary":{"one_to_one":status}}
        return [check_correspondence]
    monkeypatch.setattr(active, "tools_for", available)
    again = alternatives() if case in ("both_roles","named","drift","other_binding","other_key") else deepcopy(stub)
    if case == "drift":
        again["variants"].pop()
    if case == "other_binding":
        again["roster"]["table"] = "T1"
    if case == "other_key":
        again["roster"]["keys"].reverse()
    current = await app.run(data, stub, *([again]*5), share_values=case!="no_permission")
    assert app.reads == (["pair"] if case in ("both_roles","named","conflict","unconfirmed","repeated","drift","other_binding","other_key") else [])
    if case in ("both_roles","named"):
        assert current["question"] and current["progress"]["status"]=="interview"
        assert len(current["proposal"]["variants"])==2 and len(app.evaluations)==1
        assert len(app.prompts)==2 and "roster" in app.prompts[-1][-1]
    else:
        assert not current["progress"]["can_submit"] and not current["question"] and not app.evaluations


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["middle", "last", "numeric", "first", "wrong_index", "calendar_gap", "different_scope",
                                   "other_window", "no_anchor", "wrong_receipt", "two_ordinals", "uncertain",
                                   "negative", "explicit_period", "incomplete", "repeated_window", "retention", "prior", "two_sources"])
async def test_relative_source_day_needs_a_single_complete_window_and_checked_trial(app, monkeypatch, kind):
    valid = kind in ("middle", "last", "numeric", "first")
    days = ["2032-01-31", "2032-02-01", "2032-02-02"]
    position = {"first":0, "last":2}.get(kind,1)
    word = {"first":"首日", "last":"最后一天", "numeric":"第2天",
            "wrong_index":"第三天", "two_ordinals":"第二天或第三天"}.get(kind,"第二天")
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
    old = [days[position],"西岸","D7"]
    new = [days[position],"西岸","A9"]

    def tools(s, p, work, turn):
        @tool
        async def check_correspondence(table: str, keys: list[str], day: str, other_table: str,
                                       other_keys: list[str], other_day: str):
            """双侧核验。"""
            return {"summary":{"one_to_one":"no_counterexample"}}
        @tool
        async def check_distribution(table: str, columns: list[str], types: dict):
            """按完整身份分组。"""
            return {"summary":{"common":[[[d,"西岸","A9"],1] for d in reversed(days)],
                               "distinct":len(days), "unknown":int(kind=="incomplete"), "excluded":0}}
        return [check_correspondence,check_distribution]
    monkeypatch.setattr(active, "tools_for", tools)
    async def evaluate(*args, **kwargs):
        proof = await app.evaluate(*args, **kwargs)
        proof["feedback"]["period"] = {"start":"2032-01-30" if kind=="wrong_receipt" else days[0],"end":"2032-02-03"}
        return proof
    monkeypatch.setattr(active.trials,"evaluate",evaluate)
    draft = plan(unresolved=["本批记录是否已按签发说明同步？"])
    data = {"membership":[dict(key=old,present=False),dict(key=new,present=True)]}
    result = await app.run(state(ALL+declaration+change), draft, *([data]*5), share_values=True)
    assert result["progress"]["can_submit"] is valid, result["progress"]
    if valid:
        proof = result["knowledge"]["adjustments"][-1]["window"]
        assert proof["day"] == days[position] and proof["period"] == result["trial"]["feedback"]["period"]
        assert proof["verified"] and result["knowledge"]["answers"]==[]
        assert len(app.evaluations)==1 and not result["question"]
    elif kind == "wrong_receipt":
        assert len(app.evaluations)==1
        assert result["progress"]["open"]
