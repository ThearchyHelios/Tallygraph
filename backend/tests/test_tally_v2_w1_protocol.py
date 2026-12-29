"""Offline protocol and convergence checks over real reservations and the HTTP boundary."""
from __future__ import annotations

import ast
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import httpx2
import pytest
from jsonschema import Draft202012Validator

from app.tally.contracts import Refusal
from app.tally.host import (
    active_learning, learn_guard_reads, learn_output, learn_reextract, learn_tasks, learning, learning_checks,
    learning_turn,
)
from app.tally.host.learn_guard_models import LearningModelClient
from app.tally.v2_contracts.llm_protocol import (
    LearningModelClient as ClientPort, ModelCallSpec, ModelDecodeDiagnostic, ModelResponseEnvelope, ProtocolPolicy,
)
from app.tally.v2_contracts.tse_plan import ExecutionRequestV2
from tests.test_tally_learning_runtime import task, turn  # noqa: F401
from tests.test_tally_p3_model_output import configure, proposal
from tests.test_tally_p3_native_tools import call, submit
from tests.test_tally_p4_reextract import begin, isolated, opened  # noqa: F401
from tests.test_tally_r4_guard_models import wire  # noqa: F401


def test_structured_dispatch_has_no_backend_or_contextvar_dependency():
    root = Path(__file__).resolve().parents[2] / "packages/harness/src/agentlab_harness"
    for file in ("agent/structured.py", "dispatch.py"):
        for node in ast.walk(ast.parse((root / file).read_text())):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [n.name for n in node.names]
            else:
                continue
            assert not any(n.split(".")[0] in {"app", "contextvars"} for n in names)


async def setup_model(t, name="unused", mode="native_tools_tolerant"):
    t.prov.default_model = name
    await t.s.commit()
    await t.s.refresh(t.prov)
    await configure(t, mode)


def completion(answer, model, *, reasoning=None):
    answer["model"] = model
    msg = answer["choices"][0]["message"]
    msg["content"] = " \n\t "
    msg["tool_calls"][0]["index"] = 0
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    return answer


def minimal(t):
    full = proposal(t)
    return dict(name=full["name"], unit=full["unit"], axes=[], fact=dict(table="T1", keys=["seq"], day="day"),
                roster=dict(table="T2", keys=["seq"], day="day"),
                variants=[dict(meaning="按编号计数", quote=t.body.materials, left=dict(op="count"))],
                grounding=dict(version=1, claims=[dict(kind="source", slot="fact", table="T1",
                                                       quote=t.body.materials)]))


async def test_qwen4_lm_studio_optional_keys_whitespace_index_and_verbatim_replay(isolated, wire):
    t = isolated
    model = "qwen/qwen4-35b-a3b"
    await setup_model(t, model)
    reasoning = "  first  line\n 私有推理 \t \n"
    probe = completion(call("profile", dict(table="T1", columns=["seq"])), model, reasoning=reasoning)
    probe["usage"] = dict(prompt_tokens=None, completion_tokens=None)
    second = completion(call("submit_proposal", minimal(t)), model)
    wire.responses.extend([probe, second, deepcopy(second)])
    state, event, usage = await begin(t, share_values=True)
    assert state["proposal"]["variants"][0]["right"] is None and learn_reextract.verify(event, usage)
    first, retry, blind = [json.loads(r.content) for r in wire.requests]
    assert first["enable_thinking"] is False and first["chat_template_kwargs"] == {"enable_thinking": False}
    function = next(f["function"] for f in first["tools"] if f["function"]["name"] == "submit_proposal")
    params = function["parameters"]
    assert function["strict"] is False
    Draft202012Validator.check_schema(params)
    assert "roster" not in params["required"] and "variants" in params["required"]
    assert "right" not in params["$defs"]["Interpretation"]["required"]
    assert set(params["$defs"]["Claim"]["required"]) == {"kind", "slot", "quote"}
    assert retry["messages"][2]["reasoning_content"] == reasoning
    assert retry["messages"][2]["tool_calls"][0]["id"] == retry["messages"][3]["tool_call_id"]
    assert len(blind["messages"]) == 2 and "私有推理" not in json.dumps(blind, ensure_ascii=False)
    assert "私有推理" not in json.dumps(usage, ensure_ascii=False)
    assert usage["models"][0]["diagnostic"]["input_tokens"] is None
    assert usage["models"][0]["diagnostic"]["output_tokens"] is None
    assert state["resources"]["used"]["output_unknown"] == 1


@pytest.mark.parametrize("model", ["deepseek-chat", "glm-4", "moonshotai/kimi-k2", "doubao-pro"])
async def test_provider_thinking_option_on_every_dispatch(isolated, wire, model):
    await setup_model(isolated, model)
    wire.responses.extend([completion(submit(isolated), model) for _ in range(2)])
    _, event, usage = await begin(isolated)
    assert learn_reextract.verify(event, usage)
    assert [json.loads(r.content)["thinking"] for r in wire.requests] == [{"type": "disabled"}] * 2


@pytest.mark.parametrize(("policy", "category"), [
    (ProtocolPolicy(allow_extra_tool_call_keys=()), "envelope_extra_keys"),
    (ProtocolPolicy(strip_whitespace_content=False), "non_empty_content"),
    (ProtocolPolicy(allow_reasoning_content=False), "envelope_extra_keys"),
])
async def test_decoder_obeys_explicit_policy(task, wire, policy, category):
    client = LearningModelClient(task.prov)
    assert isinstance(client, ClientPort)
    spec = ModelCallSpec(stage="propose", destination_model=task.prov.default_model,
                         endpoint_url=task.prov.base_url, keyless=True, messages=[dict(role="user", content="x")],
                         tools=[dict(type="function", function=dict(name="probe", parameters={"type": "object"}))],
                         policy=policy)
    wire.responses.append(completion(call("probe", {}), "unused", reasoning=" \n keep \t"))
    result = await client.invoke(spec)
    assert not result.ok and result.diagnostic.category == category
    assert result.diagnostic.finish_reason == "tool_calls" and result.diagnostic.output_tokens == 13
    assert result.diagnostic.recoverable is policy.allow_reasoning_content and len(wire.requests) == 1


async def test_strict_missing_nullable_field_repairs_on_second_attempt(isolated, wire):
    t = isolated
    await setup_model(t, mode="native_tools_strict")
    bad = proposal(t)
    del bad["variants"][0]["right"]
    bad_answer = completion(call("submit_proposal", bad), "unused", reasoning="\n  opaque  \t")
    wire.responses.extend([bad_answer, submit(t), submit(t)])
    state, event, usage = await begin(t)
    rejected, accepted, blind = usage["models"]
    d = ModelDecodeDiagnostic.model_validate(rejected["diagnostic"])
    assert d.category == "missing_optional_fields" and d.recoverable
    assert d.field_path == "variants.0.right" and d.finish_reason == "tool_calls"
    assert d.tool_name == "submit_proposal" and d.input_tokens == 71 and d.output_tokens == 13
    assert rejected["decision"] == "repair" and not rejected["adopted"]
    assert accepted["correction"] and accepted["adopted"] and blind["stage"] == "independent"
    retry = json.loads(wire.requests[1].content)
    assert retry["tools"][0]["function"]["strict"] is True
    assert retry["messages"][2]["reasoning_content"] == "\n  opaque  \t"
    feedback = json.loads(retry["messages"][-1]["content"])["rejected"]
    assert d.field_path in feedback and len(feedback) <= ProtocolPolicy().max_repair_feedback_chars
    assert len(usage["reads"]) == 1 and learn_reextract.verify(event, usage)
    assert state["resources"]["used"]["step_metrics"]["counts"]["correction"] == 1


async def test_pydantic_rule_validation_keeps_diagnostic_and_native_reply(isolated, wire):
    t = isolated
    await setup_model(t, mode="native_tools_strict")
    bad = proposal(t)
    bad["variants"][0]["left"]["field"] = "seq"  # forbidden with count by Input's model validator
    patch = {k: proposal(t)[k] for k in learn_tasks.FIELDS["rules"]}
    wire.responses.extend([completion(call("submit_proposal", bad), "unused", reasoning="  keep  "),
                           call("revise_rules", patch), submit(t)])
    _, event, usage = await begin(t)
    d = ModelDecodeDiagnostic.model_validate(usage["models"][0]["diagnostic"])
    assert d.category == "schema_validation" and d.recoverable and d.field_path == "variants.0.left"
    assert d.finish_reason == "tool_calls" and d.output_tokens == 13
    retry = json.loads(wire.requests[1].content)
    assert retry["messages"][2]["reasoning_content"] == "  keep  "
    assert d.field_path in json.loads(retry["messages"][-1]["content"])["rejected"]
    assert learn_reextract.verify(event, usage)


@pytest.mark.parametrize("level", ["L1", "L2"])
async def test_exploration_keeps_a_question_without_a_proposal(task, wire, level):
    await setup_model(task)
    op = turn(task)
    op.execution_request = ExecutionRequestV2(release_id="explore", requested_assurance=level,
                                               period=dict(start="2025-01-01", end="2025-01-02"))
    await op.reserve()
    question = "本次只计实收编号吗？"
    wire.responses.append(call("report_gap", dict(question=question)))
    with op.model_scope():
        state = await active_learning.run(op.s, op.p, op.state, op.consent, op)
    assert state["question"] == question and state["interview_open"]
    assert "proposal" not in state and not op.usage["reads"] and len(wire.requests) == 1
    await op.abort(RuntimeError())


async def test_explicit_prompt_validated_declaration_uses_destination_binding(task):
    from app.api.settings import _declare_learning_output

    task.prov.kind = "anthropic"
    _declare_learning_output(task.prov, "prompt_validated")
    assert learn_output.profile(task.prov)["format"] == "prompt_validated"
    task.prov.default_model = "different"
    assert learn_output.profile(task.prov)["status"] == "unsupported"


async def test_injected_native_client_cannot_extend_a_scoped_schema(task):
    await setup_model(task, mode="native_tools_strict")

    class Script:
        specs = []

        async def invoke(self, spec):
            self.specs.append(spec)
            args = proposal(task)
            if len(self.specs) == 1:
                args["approved"] = True
            return ModelResponseEnvelope(ok=True, model_id=spec.destination_model, tool_name="submit_proposal",
                                         tool_call_id="c1", arguments=args,
                                         diagnostic=ModelDecodeDiagnostic(category="ok", finish_reason="tool_calls"))

    op = turn(task)
    await op.reserve()
    client = Script()
    with op.model_scope(client=client):
        state = await active_learning.run(op.s, op.p, op.state, op.consent, op)
    first, second = op.usage["models"][:2]
    assert first["decision"] == "repair" and first["diagnostic"]["category"] == "schema_validation"
    assert second["adopted"] and second["correction"] and "approved" not in state["proposal"]
    assert len(op.usage["reads"]) == 1
    await op.abort(RuntimeError())


async def test_fresh_turn_rejects_inherited_source_history_before_dispatch(task, wire):
    state = deepcopy(task.state)
    state["source_log"] = [{"action": "other"}]
    op = learning_turn.Turn(task.s, task.p, state, None, task.body, "begin")
    await op.reserve()
    with op.model_scope(), pytest.raises(Refusal) as caught:
        await active_learning.run(op.s, op.p, state, op.consent, op)
    assert caught.value.code == "unreserved_turn" and not wire.requests and not op.usage["models"]
    await op.abort(caught.value)


@pytest.mark.parametrize("category", ["uncertain_dispatch", "budget_exhausted"])
async def test_injected_terminal_diagnostic_cannot_retry(task, category):
    class Terminal:
        specs = []

        async def invoke(self, spec):
            self.specs.append(spec)
            return ModelResponseEnvelope(ok=False, diagnostic=ModelDecodeDiagnostic(category=category))

    op = turn(task)
    await op.reserve()
    client = Terminal()
    with op.model_scope(client=client), pytest.raises(Refusal) as caught:
        await active_learning.run(op.s, op.p, op.state, op.consent, op)
    attempt, = op.usage["models"]
    spec, = client.specs
    assert spec.mode == "prompt_validated" and spec.stage == "propose"
    assert spec.endpoint_url == task.prov.base_url and spec.keyless
    assert attempt["diagnostic"]["category"] == category and not attempt["adopted"]
    assert not op.usage["reads"] and not attempt.get("correction")
    assert caught.value.details["diagnostic"] == attempt["diagnostic"]
    assert attempt["status"] == ("unknown" if category == "uncertain_dispatch" else "refused")
    await op.abort(caught.value)


async def test_repair_policy_limits_feedback_and_dispatches(task):
    class Invalid:
        specs = []

        async def invoke(self, spec):
            self.specs.append(spec)
            return ModelResponseEnvelope(ok=False, diagnostic=ModelDecodeDiagnostic(
                category="schema_validation", field_path="variants.0.left", detail="x" * 850, recoverable=True))

    client = Invalid()
    op = turn(task)
    op.policy = ProtocolPolicy(max_repair_attempts=1, max_repair_feedback_chars=128)
    await op.reserve()
    with op.model_scope(client=client):
        state = await active_learning.run(op.s, op.p, op.state, op.consent, op)
    _, retry = client.specs
    feedback = json.loads(retry.messages[-1]["content"])["rejected"]
    assert len(feedback) == 128 and "variants.0.left" in feedback
    assert state["proposal_failed"] and not op.usage["reads"]
    assert [m["decision"] for m in op.usage["models"]] == ["repair", "refused"]
    await op.abort(RuntimeError())


async def choose_trial(request):
    choice = json.loads(json.loads(request.content)["messages"][1]["content"])["menu"]
    trial = next(a for a in choice["actions"] if a["kind"] == "trial")
    return httpx2.Response(200, request=request, json=call(
        "select_evidence", dict(action_id=trial["action_id"], fingerprint=choice["fingerprint"])))


async def test_contrast_amendment_can_repair_variants_and_grounding_before_blind_extraction(isolated, wire):
    t = isolated
    await setup_model(t, mode="native_tools_strict")
    first = proposal(t)
    atom = dict(field="seq", op="eq", values=[1])
    first["variants"].append({**first["variants"][0], "meaning": "只计第一项", "population": atom})
    first["question"] = "是否只计第一项？"
    final = proposal(t)
    final["variants"][0]["population"] = atom
    claim = final["grounding"]["claims"][0]
    claim.update(kind="condition", slot="population.seq", op="eq", values=[1])
    patch = {key: final[key] for key in learn_tasks.FIELDS["rules"]}
    bad = deepcopy(patch)
    bad["grounding"]["claims"][0]["values"] = [2]
    wire.responses.extend([call("submit_proposal", first), choose_trial, call("revise_rules", bad),
                           call("revise_rules", patch), call("submit_proposal", final)])
    state, event, usage = await begin(t, share_values=True, share_trial=True)
    assert [m["stage"] for m in usage["models"]] == ["proposal", "inquiry", "amend", "amend", "independent"]
    for i in (2, 3):
        fn, = json.loads(wire.requests[i].content)["tools"]
        assert fn["function"]["name"] == "revise_rules"
        assert {"variants", "grounding"} <= fn["function"]["parameters"]["properties"].keys()
        assert usage["models"][i]["repair_scope"] == "rules_with_grounding"
    assert usage["models"][2]["decision"] == "repair" and usage["models"][3]["correction"]
    assert "comparisons" in wire.requests[2].content.decode()
    assert len(usage["reads"]) == 2 and state["trial"]["feedback"]["results"][0]["value"] == "1"
    assert state["grounding"]["claims"][0]["values"] == [1] and learn_reextract.verify(event, usage)
    assert "comparisons" not in wire.requests[-1].content.decode()


async def test_repeated_inquiry_preserves_a_blind_step_and_operator_clarifications(isolated, wire):
    t = isolated
    await setup_model(t)
    draft = minimal(t)
    draft.update(name="PRIVATE_FIRST", roster=None, question="哪些编号属于本次范围？")

    async def choose(request):
        data = json.loads(json.loads(request.content)["messages"][1]["content"])["menu"]
        choice = dict(action_id=data["actions"][0]["action_id"], fingerprint=data["fingerprint"])
        return httpx2.Response(200, request=request, json=call("select_evidence", choice))

    amended = deepcopy(draft)
    amended["variants"][0]["population"] = dict(field="seq", op="eq", values=[1])
    # A prior material/probe step leaves precisely four requests after the first proposal.
    wire.responses.extend([call("profile", dict(table="T1", columns=["day"])), call("submit_proposal", draft),
                           choose, call("submit_proposal", amended), call("submit_proposal", amended)])
    state, event, usage = await begin(t, share_values=True)
    assert [m["stage"] for m in usage["models"]] == ["proposal", "proposal", "inquiry", "amend", "independent"]
    assert state["question"] == draft["question"] and state["interview_open"] and learn_reextract.verify(event, usage)
    answers = ["编号范围是 [1, 3]，业务分类为 {A, B}。", "补充 [2] 也计入，空集合写 {}。"]
    for revision, response in enumerate(answers, 1):
        wire.responses.extend([submit(t), submit(t)])
        req = learning.Continue(revision=revision, answer_kind="fact", response=response, consent=t.body.consent,
                                issue_id=state["mandate"]["issue_id"])
        updated = await learning.respond(t.s, t.p, event["task_id"], req)
        state, event, usage = await opened(t, updated)
        messages = json.loads(wire.requests[-1].content)["messages"]
        assert len(messages) == 2 and "PRIVATE_FIRST" not in str(messages)
        assert json.loads(messages[-1]["content"])["answers"] == answers[:revision]
        assert not state["independent_extraction"]["withheld"] and learn_reextract.verify(event, usage)


async def test_profile_larger_than_former_cap_is_bounded_and_never_a_full_proof(isolated, monkeypatch):
    t = isolated
    path = Path(t.snap.db_path)
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO events VALUES ('2025-01-01', ?)", ((i,) for i in range(4, 50006)))
    db.close()
    t.snap.db_sha256 = sha256(path.read_bytes()).hexdigest()
    await t.s.commit()
    monkeypatch.setattr(learn_guard_reads, "_PROFILE_ROWS", 50002)
    op = turn(t, share_values=True)
    op.execution_request = ExecutionRequestV2(release_id="explore", query_budget=1, timeout_s=20,
                                               period=dict(start="2025-01-01", end="2025-01-02"))
    await op.reserve()
    profile = learning_checks.make_tools(t.s, t.p, op.state, op)[0]
    result = await profile.ainvoke(dict(table="T1", columns=["seq"]))
    assert result["status"] == "sampled" and result["sample_rows"] == 50002
    read, = op.usage["reads"]
    assert read["truncated"] and not read["complete"] and read["sampled"]
    assert read["key"] not in op.memo and result["summary"]["seq"]["distinct"] == 50002
    with pytest.raises(Refusal) as caught:
        await profile.ainvoke(dict(table="T1", columns=["day"]))
    assert caught.value.code == "read_budget" and op.resources["used"]["queries"] == 1
    await op.abort(caught.value)
