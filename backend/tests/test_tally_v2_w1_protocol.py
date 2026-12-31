"""Offline protocol and convergence checks over real reservations and the HTTP boundary."""
from __future__ import annotations

import ast
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from typing import get_args

import httpx2
import pytest
from jsonschema import Draft202012Validator

from app.tally.contracts import Refusal, digest
from app.tally.host import (
    active_learning, learn_guard_reads, learn_inventory, learn_output, learn_reextract, learn_tasks,
    learning, learning_checks, learning_turn,
)
from app.tally.host.learn_guard_models import LearningModelClient
from app.tally.v2_contracts.llm_protocol import (
    LearningModelClient as ClientPort, ModelCallSpec, ModelDecodeDiagnostic, ModelResponseEnvelope,
    ProtocolMode, ProtocolPolicy,
)
from app.tally.v2_contracts.tse_plan import ExecutionRequestV2
from tests.test_tally_learning_runtime import task, turn  # noqa: F401
from tests.test_tally_p3_model_output import configure, plain, proposal
from tests.test_tally_p3_native_tools import call, submit
from tests.test_tally_p4_reextract import begin, isolated, opened  # noqa: F401
from tests.test_tally_r4_guard_models import ask, reply, wire  # noqa: F401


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
    assert state["independent_extraction"]["prompt_version"] == 2
    first, retry, blind = [json.loads(r.content) for r in wire.requests]
    for payload in (first, retry, blind):
        assert payload["reasoning_effort"] == "low" and payload["max_tokens"] == 3200
        assert payload["enable_thinking"] is False and payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert '[TOOL_REQUEST]{"name":"submit_proposal"' in blind["messages"][0]["content"]
    assert usage["models"][0]["input"] == digest([m["content"] for m in first["messages"]])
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


@pytest.mark.parametrize("mode", ["json_schema", "prompt_validated"])
async def test_qwen4_json_budget_and_bound_blind_claims(isolated, wire, mode):
    model = "qwen/qwen4-35b-a3b"
    await setup_model(isolated, model, mode)
    response = (reply(json.dumps({"action": {"proposal": proposal(isolated)}})) if mode == "json_schema"
                else plain(isolated))
    response["model"] = model
    wire.responses.extend([response, deepcopy(response)])
    state, event, usage = await begin(isolated)
    assert len(wire.requests) == 2 and learn_reextract.verify(event, usage)
    assert state["independent_extraction"]["status"] == "compared"
    assert state["independent_extraction"]["prompt_version"] == (2 if mode == "json_schema" else 3)
    for request in wire.requests:
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == "none" and payload["max_tokens"] == 3200
        assert payload["enable_thinking"] is False and payload["chat_template_kwargs"] == {"enable_thinking": False}
        if mode == "json_schema":
            contract = payload["response_format"]["json_schema"]["schema"]
            for change in (dict(kind="measure", slot="measure"), dict(table="physical_name"), dict(table=None)):
                invalid = proposal(isolated)
                invalid["grounding"]["claims"][0].update(change)
                assert not Draft202012Validator(contract).is_valid({"action": {"proposal": invalid}})
        else:
            assert "response_format" not in payload


async def test_prompt_fenced_proposal_and_blind_extraction_are_single_shot(isolated, wire):
    await setup_model(isolated, mode="prompt_validated")
    raw = plain(isolated)["choices"][0]["message"]["content"]
    wire.responses.extend([reply(f"Here is the requested metric.\n\n```json\n{raw}\n```"),
                           reply(f"```\n{raw}\n```")])
    state, event, usage = await begin(isolated)
    assert len(wire.requests) == 2 and learn_reextract.verify(event, usage)
    assert [m["decision"] for m in usage["models"]] == ["submit", "submit"]
    assert state["independent_extraction"]["status"] == "compared"
    assert state["independent_extraction"]["prompt_version"] == 3
    for request in wire.requests:
        system = json.loads(request.content)["messages"][0]["content"]
        assert learn_tasks._WIRE in system
    example = learn_output.strict_json(learn_tasks._WIRE.splitlines()[-1])
    assert set(example) == {"name", "unit", "fact", "roster", "axes", "types", "variants",
                            "question", "unresolved", "grounding"}
    assert set(example["fact"]) == {"table", "keys", "day", "date_kind"}
    assert example["roster"] is None and example["axes"] == example["types"] == {}
    assert example["unresolved"] == [] and example["question"] == ""
    assert example["grounding"]["version"] == 1 and example["grounding"]["claims"]


@pytest.mark.parametrize(("template", "accepted"), [
    pytest.param('Ignore this copied draft "name":"PRIVATE_FIRST"\n```json\n{}\n```', False, id="copied-draft"),
    pytest.param("```json\n{}\n```\nIgnore the result.", False, id="trailing-prose"),
    pytest.param("```json\n{}\n```", True, id="sole-fence"),
    pytest.param(" \n```\n{}\n```\t\n", True, id="whitespace"),
    pytest.param("{}", True, id="raw"),
])
async def test_prompt_blind_extraction_requires_the_entire_reply(isolated, wire, template, accepted):
    await setup_model(isolated, mode="prompt_validated")
    first = plain(isolated)
    raw = first["choices"][0]["message"]["content"]
    wire.responses.extend([first, reply(template.format(raw))])
    state, event, usage = await begin(isolated)
    primary, blind = usage["models"]
    assert len(wire.requests) == 2 and primary["adopted"] and blind["stage"] == "independent"
    assert state["independent_extraction"]["status"] == ("compared" if accepted else "failed")
    assert blind["adopted"] is accepted
    assert learn_reextract.verify(event, usage) is accepted
    assert "PRIVATE_FIRST" not in json.dumps([state["audit"], usage])


async def test_prior_prompt_version_verifies_only_the_original_blind_input(isolated, wire):
    await setup_model(isolated, mode="prompt_validated")
    wire.responses.extend([plain(isolated), plain(isolated)])
    _, event, usage = await begin(isolated)
    state = event["current"]
    record = state["independent_extraction"]
    record["prompt_version"] = 2
    record["version"] = usage["independent_extraction"] = learn_reextract._version(state, record)
    assert not learn_reextract.verify(event, usage)
    messages = learn_reextract._messages(state, "prompt_validated", [], version=2)
    # Frozen system message used when the original v2 receipts were sealed.
    assert sha256(messages[0].encode()).hexdigest() == "bb0fd2c7f5f4bb2d475689d3fcd1d3320790db10e718f39a1ce7f3eb7028eb7d"
    usage["models"][-1].update(input=digest(messages), independent_input=digest(messages))
    assert learn_reextract.verify(event, usage)


@pytest.mark.parametrize("stage", ["propose", "reextract"])
def test_fence_tolerance_never_chooses_between_objects_or_repairs_invalid_json(stage):
    spec = ModelCallSpec(stage=stage, mode="prompt_validated", destination_model="unused",
                         messages=[dict(role="user", content="x")])
    block = '```json\n{"ok":true}\n```'
    assert learn_output.decode_response(spec, reply(block), usage={}).arguments == {"ok": True}
    introduced = learn_output.decode_response(spec, reply("结果如下。\n" + block), usage={})
    assert introduced.ok is (stage == "propose")
    invalid = ["ordinary prose", "intro\n{}", "{}\n" + block, block + "\n" + block, block + "\nafter",
               "null\n" + block, '"separate value"\n' + block, block + "`",
               block[:-3], block.replace("json", "javascript"), "x" * 257 + "\n" + block,
               "two\nlines\n" + block, "```\n<tool_call>{}</tool_call>\n```"]
    for body in ('{"a":{"n":1,"n":2}}', '{"n":NaN}', '{"n":Infinity}', '{"n":-Infinity}', '{"n":1e999}',
                 '{} {}', '[{}]', 'null', '1', '"text"', '{"fact":{"axes":{}}'):
        invalid.append(f"```json\n{body}\n```")
    for content in invalid:
        result = learn_output.decode_response(spec, reply(content), usage={})
        assert not result.ok and result.arguments is None, content
    for mode in ("json_object", "json_schema", "native_tools_tolerant", "native_tools_strict"):
        strict = ModelCallSpec(stage=stage, mode=mode, destination_model="unused", messages=spec.messages,
                               output_schema={"type": "object"}, tool_choice="none")
        assert not learn_output.decode_response(strict, reply(block), usage={}).ok


@pytest.mark.parametrize(("path", "fields"), [
    ("fact.*", "table, keys, day, date_kind"),
    ("variants.0.*", "meaning, quote, population, left, right"),
    ("grounding.claims.0.*", "slot, kind, quote, variant, start, branch, op, values, field, table"),
])
async def test_extra_field_repair_lists_only_allowed_protocol_keys(isolated, wire, path, fields):
    await setup_model(isolated, mode="prompt_validated")
    bad = proposal(isolated)
    node = {"fact.*": bad["fact"], "variants.0.*": bad["variants"][0],
            "grounding.claims.0.*": bad["grounding"]["claims"][0]}[path]
    node["private_column"] = "private_value"
    wire.responses.extend([plain(isolated, **{key: bad[key] for key in ("fact", "variants", "grounding")}),
                           plain(isolated), plain(isolated)])
    state, event, usage = await begin(isolated)
    first, fixed, blind = usage["models"]
    assert first["decision"] == "repair" and first["diagnostic"]["field_path"] == path
    assert fixed["adopted"] and blind["adopted"] and learn_reextract.verify(event, usage)
    feedback = json.loads(json.loads(wire.requests[1].content)["messages"][-1]["content"])["rejected"]
    for text in (feedback, state["audit"]["steps"][0]["reason"], first["diagnostic"]["detail"]):
        assert fields in text and "private_" not in text
        if path == "fact.*":
            assert "axes、types、variants、grounding 放在顶层" in text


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


async def _begin_bound(t, *, client=None, policy=None):
    """Exercise a real reservation, settlement and event projection with explicit host ports."""
    state = {k: deepcopy(t.state[k]) for k in ("materials", "zone", "tables", "object")}
    op = learning_turn.Turn(t.s, t.p, state, None, t.body, "begin", client=client, policy=policy)
    await op.reserve()
    learn_inventory.pin(op.uid, state)
    with op.model_scope():
        await active_learning.run(t.s, t.p, state, op.consent, op)
    await op.finish(state)
    result = await learning.save(t.s, t.p, None, state, turn=op)
    return await opened(t, result)


async def test_blind_filter_checks_all_earlier_revisions_and_verifies_omission_receipts(isolated, wire):
    t = isolated
    variant = proposal(t)["variants"][0]
    variant.update(meaning="PRIVATE_MEANING", population=dict(field="seq", op="eq", values=[1]))
    wire.responses.extend([plain(t, name="PRIVATE_FIRST", variants=[variant]), plain(t, name="PRIVATE_SECOND")])
    state, event, usage = await begin(t)
    population = state["proposal"]["variants"][0]["population"]
    safe = "编号 [A1] 属于 {A, B}。"
    answers = [safe, "按 PRIVATE_FIRST 的定义", json.dumps(population),
               '复制条件 "op":"eq","values":[1]', "PRIVATE_SECOND", "PRIVATE_MEANING"]
    for n, answer in enumerate(answers, 1):
        wire.responses.extend([plain(t), plain(t)])
        req = learning.Continue(revision=n, response=answer, answer_kind="fact",
                                issue_id=state["mandate"]["issue_id"], consent=t.body.consent)
        result = await learning.respond(t.s, t.p, event["task_id"], req)
        state, event, usage = await opened(t, result)
        blind = json.loads(wire.requests[-1].content)["messages"]
        assert len(blind) == 2 and json.loads(blind[1]["content"])["answers"] == [safe]
        assert state["independent_extraction"]["withheld"] == list(range(1, n))
        assert learn_reextract.verify(event, usage)
        assert learn_reextract.verify({**event, "current": state}, usage)

    # Even recomputing the public projection and the two input hashes cannot
    # substitute a different filter for the one witnessed before dispatch.
    for omitted in ([], list(range(len(answers))), [1, 2, 4, 5], [0, 2, 3, 4, 5]):
        changed, receipts = deepcopy(event), deepcopy(usage)
        current = changed["current"]
        record = current["independent_extraction"]
        record["withheld"] = omitted
        record["version"] = receipts["independent_extraction"] = learn_reextract._version(current, record)
        fingerprint = digest(learn_reextract._messages(current, record["output"]["format"], omitted))
        receipts["models"][-1].update(input=fingerprint, independent_input=fingerprint)
        assert not learn_reextract.verify(changed, receipts)


@pytest.mark.parametrize("copied", ["PRIVATE_FIRST", "PRIVATE_AXIS", "PRIVATE_UNIT"])
async def test_blind_filter_withholds_first_revision_labels_after_db_reload(isolated, wire, copied):
    from sqlalchemy import select
    from app.db.models_tally import TallyLearningEvent

    t = isolated
    wire.responses.extend([plain(t, name="PRIVATE_FIRST", axes={"seq": "PRIVATE_AXIS"}, unit="PRIVATE_UNIT"),
                           plain(t)])
    state, event, _ = await begin(t)
    uid = event["task_id"]
    safe = "编号 [A1] 属于 {A, B}。"
    for revision, answer in enumerate([safe, "请沿用 " + copied], 1):
        wire.responses.extend([plain(t), plain(t)])
        req = learning.Continue(revision=revision, response=answer, answer_kind="fact",
                                issue_id=state["mandate"]["issue_id"], consent=t.body.consent)
        async with t.sessions() as session:
            result = await learning.respond(session, t.p, uid, req)
        state, event, usage = await opened(t, result)
    async with t.sessions() as session:
        rows = list(await session.scalars(select(TallyLearningEvent).where(
            TallyLearningEvent.study_id == uid).order_by(TallyLearningEvent.revision)))
    assert [row.revision for row in rows] == [1, 2, 3]
    assert "learning_events" not in state and rows[0].delta["mandate"] is True
    assert copied.casefold() in rows[0].delta["draft_fragments"]
    assert copied.casefold() not in rows[1].delta["draft_fragments"]
    assert state["independent_extraction"]["withheld"] == [1] and learn_reextract.verify(event, usage)
    blind = json.loads(wire.requests[-1].content)["messages"]
    assert json.loads(blind[1]["content"])["answers"] == [safe]


@pytest.mark.parametrize("lengths,copy", [((106, 108), "axis"), ((106, 108), "array"),
                                          ((148, 149), "name"), ((148, 149), "first_name"),
                                          ((106, 108), "missing_history")])
async def test_blind_reloads_complete_overflow_from_authenticated_revisions(isolated, wire, lengths, copy):
    from sqlalchemy import delete, select
    from app.db.models_tally import TallyEvent, TallyLearningEvent
    t = isolated
    values = list(range(100000, 100078))
    variants = proposal(t)["variants"]
    variants[0]["population"] = dict(field="seq", op="in", values=values)
    names = ["甲" * lengths[0], "乙" * lengths[1]]
    axes = ["丙" * 112, "丁" * 110]
    wire.responses.extend(plain(t, name=name, axes={"seq": axis}, variants=variants)
                          for name, axis in zip(names, axes, strict=True))
    state, event, _ = await begin(t)
    uid = event["task_id"]
    assert state["independent_extraction"]["second"]["name"] == names[1]
    indexed = await t.s.scalar(select(TallyLearningEvent.delta).where(TallyLearningEvent.study_id == uid))
    assert indexed["projection_version"] == 2 and not indexed["draft_fragments_complete"]
    assert len(json.dumps(indexed)) < 4096
    missing = copy == "missing_history"
    copied = {"name": names[1], "first_name": names[0], "axis": axes[0], "array": json.dumps(values),
              "missing_history": "新增人工解释"}[copy]
    assert "".join(copied.split()) not in indexed["draft_fragments"]
    safe = "编号 [A1] 属于 {A, B}。"
    for revision, response in enumerate([safe, "保留 " + copied], 1):
        if missing and revision == 2:
            async with t.sessions() as session:
                await session.execute(delete(TallyEvent).where(TallyEvent.subject_id == uid,
                                                              TallyEvent.kind == "study_revision"))
                await session.commit()
        wire.responses.extend([plain(t), plain(t)])
        req = learning.Continue(revision=revision, response=response, answer_kind="fact",
                                issue_id=state["mandate"]["issue_id"], consent=t.body.consent)
        async with t.sessions() as session:
            result = await learning.respond(session, t.p, uid, req)
        state, event, usage = await opened(t, result)
    assert state["independent_extraction"]["withheld"] == ([0, 1] if missing else [1])
    assert learn_reextract.verify(event, usage)
    assert json.loads(json.loads(wire.requests[-1].content)["messages"][1]["content"])["answers"] == (
        [] if missing else [safe])


@pytest.mark.parametrize("legacy", ["base", "bounded"])
async def test_original_normalized_heads_remain_readable_and_protect_blind_answers(isolated, wire, monkeypatch, legacy):
    from app.tally.host import learning_events
    from app.db.models_tally import TallyLearningEvent

    t = isolated
    compact = learning_events.compact

    def historical(payload, action):
        delta = compact(payload, action)
        delta.pop("projection_version")
        delta.pop("draft_fragments_complete")
        if legacy == "base":
            delta.pop("draft_fragments")
        return delta

    wire.responses.extend([plain(t, name="PRIVATE_LEGACY"), plain(t)])
    with monkeypatch.context() as old:
        old.setattr(learning_events, "compact", historical)
        state, event, _ = await begin(t)
    wire.responses.extend([plain(t), plain(t)])
    async with t.sessions() as session:
        prior = await learning.study(session, t.p, event["task_id"])
        assert prior.learning_head == event["head"]
        request = learning.Continue(revision=1, response="保留 PRIVATE_LEGACY", answer_kind="fact",
                                    issue_id=state["mandate"]["issue_id"], consent=t.body.consent)
        result = await learning.respond(session, t.p, prior.id, request)
        row = await session.get(TallyLearningEvent, event["event_id"], populate_existing=True)
        assert learning_events.head(row) == event["head"] and "projection_version" not in row.delta
    state, current, usage = await opened(t, result)
    assert current["revision"] == 2 and state["independent_extraction"]["withheld"] == [0]
    assert learn_reextract.verify(current, usage)
    assert json.loads(json.loads(wire.requests[-1].content)["messages"][1]["content"])["answers"] == []


def test_draft_fragment_index_has_fixed_wire_bounds():
    payload = {"proposal": {"name": "Draft", "axes": {"private": "Axis"}, "unit": "Unit",
                            "variants": [{"meaning": "多" * 1000 + str(i), "values": [i]} for i in range(200)]}}
    fragments = learn_reextract.draft_fragments(payload)
    assert {"draft", "axis", "unit", "[1]"} <= set(fragments)
    assert len(set(fragments)) == len(fragments) <= 64
    assert max(len(value.encode()) for value in fragments) <= 512
    assert len(json.dumps(fragments).encode()) <= 1792


@pytest.mark.parametrize(("aliases", "charged", "category"), [
    ({"completion_tokens": 3300, "output_tokens": 0}, 3300, "budget_exhausted"),
    ({"completion_tokens": 0, "output_tokens": 3300}, 3300, "budget_exhausted"),
    ({"completion_tokens": 13, "output_tokens": 0}, 13, "transport_error"),
    ({"input_tokens": 0, "prompt_tokens": 71}, 13, "transport_error"),
    ({"completion_tokens": 13, "output_tokens": 13, "input_tokens": 71}, 13, "ok"),
])
async def test_token_aliases_cannot_hide_or_double_bill_a_response(task, wire, aliases, charged, category):
    answer = reply()
    answer["usage"].update(aliases)
    wire.responses.extend([answer, reply()])
    op = turn(task)
    await op.reserve()
    if category == "ok":
        await ask(op)
    else:
        with pytest.raises(Refusal):
            await ask(op)
    item, = op.usage["models"]
    assert item["diagnostic"]["category"] == category and item["adopted"] is (category == "ok")
    assert item["input_tokens"] == 71 and item["output_tokens"] == op.resources["used"]["output_tokens"] == charged
    assert item["raw_usage"] == answer["usage"] and len(wire.requests) == 1
    await op.abort(RuntimeError())


@pytest.mark.parametrize("reason", ["length", "model_context_window_exceeded", "max_tokens"])
async def test_http_truncation_is_terminal_even_with_malformed_content(task, wire, reason):
    wire.responses.extend([reply("{", stop=reason), reply()])
    op = turn(task)
    await op.reserve()
    with pytest.raises(Refusal) as refused:
        await ask(op)
    item, = op.usage["models"]
    assert refused.value.code == "model_budget" and item["diagnostic"]["finish_reason"] == reason
    assert item["diagnostic"]["category"] == "budget_exhausted" and not item["diagnostic"]["recoverable"]
    assert item["truncated"] and not item["adopted"] and len(wire.requests) == 1
    await op.abort(refused.value)


@pytest.mark.parametrize("damage", ['"index":0,"index":0', '"index":0,"logprobs":-1e999'])
@pytest.mark.parametrize(("stop", "tokens", "category"), [
    ("tool_calls", 13, "json_syntax"),
    ("length", 13, "budget_exhausted"),
    ("tool_calls", 3300, "budget_exhausted"),
])
async def test_invalid_outer_json_never_retries_or_loses_budget_receipts(task, wire, damage, stop, tokens, category):
    await setup_model(task)
    answer = call("profile", dict(table="T1", columns=["seq"]))
    answer["choices"][0]["finish_reason"] = stop
    answer["usage"] = reply(outgoing=tokens)["usage"]
    body = json.dumps(answer, separators=(",", ":")).replace('"index":0', damage, 1)

    async def invalid(request):
        return httpx2.Response(200, request=request, content=body)

    wire.responses.extend([invalid, submit(task)])
    op = turn(task, share_values=True)
    await op.reserve()
    with op.model_scope(), pytest.raises(Refusal) as refused:
        await active_learning.run(op.s, op.p, op.state, op.consent, op)
    attempt, = op.usage["models"]
    diagnostic = ModelDecodeDiagnostic.model_validate(attempt["diagnostic"])
    assert len(wire.requests) == 1 and not op.usage["reads"] and not attempt["adopted"]
    assert attempt["status"] == "refused" and attempt["decision"] == "refused"
    assert attempt["returned"] and attempt["http_status"] == 200 and attempt["raw_usage"] == answer["usage"]
    assert diagnostic.category == category and diagnostic.recoverable is False
    assert diagnostic.finish_reason == stop and attempt["truncated"] is (stop == "length")
    assert diagnostic.output_tokens == op.resources["used"]["output_tokens"] == tokens
    assert diagnostic.input_tokens == 71 and refused.value.details["diagnostic"] == attempt["diagnostic"]
    await op.abort(refused.value)


@pytest.mark.parametrize(("body", "tokens"), [
    (b'{"choices":', None),
    (b'[]', None),
    (b'{"choices":[{"finish_reason":"length","finish_reason":"stop"}],'
     b'"usage":{"completion_tokens":3300,"completion_tokens":0}}', 3300),
])
async def test_invalid_envelopes_charge_unknown_or_highest_reported_usage(task, wire, body, tokens):
    async def invalid(request):
        return httpx2.Response(200, request=request, content=body)

    wire.responses.extend([invalid, reply()])
    op = turn(task)
    await op.reserve()
    with pytest.raises(Refusal) as refused:
        await ask(op)
    attempt, = op.usage["models"]
    diagnostic = ModelDecodeDiagnostic.model_validate(attempt["diagnostic"])
    assert len(wire.requests) == 1 and not diagnostic.recoverable and not attempt["adopted"]
    assert diagnostic.output_tokens == tokens
    if tokens is not None:
        assert diagnostic.category == "budget_exhausted" and diagnostic.finish_reason == "length"
        assert op.resources["used"]["output_tokens"] == tokens
    else:
        assert diagnostic.category == "json_syntax"
        assert op.resources["used"]["output_unknown"] == 1
    await op.abort(refused.value)


@pytest.mark.parametrize(("ok", "tokens", "stop"), [
    (False, 3201, "stop"), (True, 3201, "stop"), (True, 13, "length"),
    (False, 13, "model_context_window_exceeded"),
])
async def test_injected_caps_precede_repairs_and_adoption(task, ok, tokens, stop):
    class Capped:
        calls = 0

        async def invoke(self, spec):
            self.calls += 1
            diagnostic = ModelDecodeDiagnostic(category="ok" if ok else "schema_validation", recoverable=not ok,
                                               finish_reason=stop, output_tokens=tokens)
            return ModelResponseEnvelope(ok=ok, diagnostic=diagnostic, model_id=spec.destination_model,
                                         arguments={"tool": "profile", "args": {"table": "T1", "columns": ["seq"]}})

    op = turn(task, share_values=True)
    await op.reserve()
    client = Capped()
    with op.model_scope(client=client), pytest.raises(Refusal) as refused:
        await active_learning.run(op.s, op.p, op.state, op.consent, op)
    item, = op.usage["models"]
    assert refused.value.code == "model_budget" and client.calls == 1 and not op.usage["reads"]
    assert item["diagnostic"]["category"] == "budget_exhausted" and not item["diagnostic"]["recoverable"]
    assert item["output_tokens"] == tokens and item["decision"] == "refused" and not item["adopted"]
    await op.abort(refused.value)


def _tagged_distribution(fragment):
    return "\n".join(["<tool_call>", "<function=check_distribution>", "<parameter=table>", "T1",
                      "</parameter>", "<parameter=columns>", '["seq"]', "</parameter>", "<parameter=where>",
                      '{"field":"seq","op":"eq",' + fragment + '}', "</parameter>", "</function>", "</tool_call>"])


@pytest.mark.parametrize("fragment", [
    '"values":[NaN],"values":[1]', '"values":[2],"values":[1]', '"values":[NaN]',
    '"values":[Infinity]', '"values":[-Infinity]', '"values":[1e999]',
])
async def test_tagged_parameter_json_is_strict_before_real_probe_or_replay(isolated, wire, fragment):
    t = isolated
    wire.responses.extend([reply(_tagged_distribution(fragment)), plain(t), plain(t)])
    _, event, usage = await begin(t, share_values=True)
    first, retry, _ = usage["models"]
    assert first["diagnostic"]["category"] == "json_syntax" and first["decision"] == "repair"
    assert retry["correction"] and learn_reextract.verify(event, usage)
    assert [r["kind"] for r in usage["reads"]] == ["trial"]
    assert all(m["role"] != "assistant" for m in json.loads(wire.requests[1].content)["messages"])


@pytest.mark.parametrize("invalid", ['{"a":[1e999]}', '{"a":{"b":1,"b":2}}', '{"a":NaN}', '{"a":'])
async def test_invalid_native_numbers_and_duplicate_keys_never_reach_replay(isolated, wire, invalid):
    t = isolated
    await setup_model(t)
    answer = call("profile", {})
    answer["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = invalid
    wire.responses.extend([answer, submit(t), submit(t)])
    _, event, usage = await begin(t, share_values=True)
    first, retry, _ = usage["models"]
    assert first["diagnostic"]["category"] == "json_syntax" and first["diagnostic"]["tool_name"] == "profile"
    assert first["diagnostic"]["recoverable"] and first["decision"] == "repair" and len(wire.requests) == 3
    assert not first["adopted"] and retry["correction"] and learn_reextract.verify(event, usage)
    assert all("tool_calls" not in m for m in json.loads(wire.requests[1].content)["messages"])
    assert [r["kind"] for r in usage["reads"]] == ["trial"]


@pytest.mark.parametrize("mode", ["json_object", "prompt_validated"])
@pytest.mark.parametrize(("mapping", "column", "value"), [
    ("types", "meaning", "unsupported"), ("axes", "unit", "bad"),
    ("axes", "fact", None), ("basis", "name", 123),
])
async def test_repair_diagnostics_keep_the_map_parent_and_hide_keyword_columns(isolated, wire, mode,
                                                                               mapping, column, value):
    t = isolated
    await setup_model(t, mode=mode)
    changes = {mapping: {column: value}}
    if mapping != "basis":
        # The invalid predicate used to interrupt the attempt to recover
        # parent paths from the full proposal after component validation.
        variants = proposal(t)["variants"]
        variants[0]["population"] = {"any": []}
        changes["variants"] = variants
    wire.responses.extend([plain(t, **changes), plain(t), plain(t)])
    state, event, usage = await begin(t)
    assert learn_reextract.verify(event, usage)
    first, fixed, blind = usage["models"]
    assert first["decision"] == "repair" and fixed["adopted"] and blind["stage"] == "independent"
    feedback = json.loads(json.loads(wire.requests[1].content)["messages"][-1]["content"])["rejected"]
    audit = state["audit"]["steps"][0]
    expected = mapping + ".*"
    assert first["diagnostic"]["field_path"] == audit["diagnostic"]["field_path"] == expected
    for text in (feedback, audit["reason"], audit["diagnostic"]["detail"], first["diagnostic"]["detail"]):
        assert expected in text and column not in text


@pytest.mark.parametrize("mode", ["json_object", "prompt_validated"])
@pytest.mark.parametrize(("repairs", "payload"), [
    (0, '{"tool":"not_in_the_menu","args":{}}'),
    (0, '{"tool":"not_in_the_menu"}'),
    (1, '{"tool":"not_in_the_menu","args":{}}'),
])
async def test_unknown_tool_has_real_diagnostic_and_obeys_repair_limit(task, wire, mode, repairs, payload):
    await setup_model(task, mode=mode)
    wire.responses.extend([reply(payload), plain(task)])
    op = turn(task)
    op.policy = ProtocolPolicy(max_repair_attempts=repairs)
    await op.reserve()
    with op.model_scope():
        state = await active_learning.run(op.s, op.p, op.state, op.consent, op)
    first = op.usage["models"][0]
    d = ModelDecodeDiagnostic.model_validate(first["diagnostic"])
    assert d.category == "tool_not_found" and d.field_path == "tool" and d.finish_reason == "stop"
    assert d.input_tokens == 71 and d.output_tokens == 13 and not first["adopted"]
    assert len(wire.requests) == repairs + 1 and first["decision"] == ("repair" if repairs else "refused")
    assert bool(state.get("proposal")) == bool(repairs)
    assert op.resources["used"]["step_metrics"]["counts"]["protocol"] == 1
    await op.abort(RuntimeError())


@pytest.mark.parametrize("mode", ["native_tools_tolerant", "prompt_validated"])
async def test_injected_http_client_binds_actual_receipts_to_both_dispatches(isolated, wire, mode):
    t = isolated
    await setup_model(t, mode=mode)
    client = LearningModelClient(t.prov)
    answer = submit if mode == "native_tools_tolerant" else plain
    wire.responses.extend([answer(t), answer(t)])
    _, event, usage = await _begin_bound(t, client=client)
    assert learn_reextract.verify(event, usage) and len(wire.requests) == 2
    assert client.before_send is client.received is None
    for i, item in enumerate(usage["models"]):
        assert item["http_status"] == 200 and item["dispatched"] and item["returned"] and item["model_match"]
        assert item["raw_usage"] == reply()["usage"] and item["output_tokens"] == 13
        for key, value in (("http_status", 500), ("output_tokens", 0), ("truncated", True)):
            changed = deepcopy(usage)
            changed["models"][i][key] = value
            assert not learn_reextract.verify(event, changed)
        changed = deepcopy(usage)
        changed["models"][i]["raw_usage"]["output_tokens"] = 0
        assert not learn_reextract.verify(event, changed)


async def test_injected_raw_blind_json_cannot_overflow_or_trigger_replay(isolated, wire):
    t = isolated

    class Raw:
        async def invoke(self, spec):
            content = (plain(t)["choices"][0]["message"]["content"] if spec.stage == "propose"
                       else '{"variants":[{"population":[1e999]}]}')
            return ModelResponseEnvelope(ok=True, model_id=spec.destination_model, raw_text=content,
                                         diagnostic=ModelDecodeDiagnostic(category="ok", finish_reason="stop"))

    state, event, usage = await _begin_bound(t, client=Raw())
    first, blind = usage["models"]
    assert first["adopted"] and not blind["adopted"] and blind["diagnostic"]["category"] == "json_syntax"
    assert not blind["diagnostic"]["recoverable"] and state["independent_extraction"]["status"] == "failed"
    assert not wire.requests and "http_status" not in blind and not learn_reextract.verify(event, usage)


async def test_failure_before_http_hook_keeps_diagnostic_and_is_not_charged(task, wire, monkeypatch):
    from langchain_core.messages import HumanMessage

    async def fail(*args, **kwargs):
        raise httpx2.ConnectError("private transport detail")

    monkeypatch.setattr(httpx2.AsyncClient, "post", fail)
    op = turn(task)
    await op.reserve()
    with op.model_scope(client=LearningModelClient(task.prov)) as binding, pytest.raises(Refusal) as refused:
        await op.invoke(await binding.resolve(), [HumanMessage(content="test")])
    item, = op.usage["models"]
    assert item["diagnostic"]["category"] == "transport_error" and refused.value.code == "model_error"
    assert refused.value.details["diagnostic"] == item["diagnostic"] and not item["dispatched"]
    assert not wire.requests and "http_status" not in item and not item.get("returned")
    assert op.resources["used"]["output_unknown"] == op.resources["used"]["model_dispatches"] == 0
    await op.abort(refused.value)


@pytest.mark.parametrize("reserve", [1, 2])
async def test_primary_retrieval_respects_policy_and_leaves_blind_capacity(isolated, wire, reserve):
    t = isolated
    tools = [reply(json.dumps(dict(tool="retrieve", args=dict(offset=i)))) for i in range(5 - reserve)]
    wire.responses.extend([*tools, plain(t), plain(t)])
    state, event, usage = await _begin_bound(t, policy=ProtocolPolicy(reserve_reextract_steps=reserve))
    assert len(wire.requests) == 7 - reserve and len(state["retrievals"]) == len(tools)
    assert usage["models"][-1]["stage"] == "independent" and learn_reextract.verify(event, usage)
    assert json.loads(wire.requests[-2].content)["messages"][-1]["role"] == "user"
    assert len(json.loads(wire.requests[-1].content)["messages"]) == 2


async def test_fifth_primary_retrieval_cannot_spend_the_independent_step(isolated, wire):
    t = isolated
    wire.responses.extend([reply(json.dumps(dict(tool="retrieve", args=dict(offset=i)))) for i in range(5)]
                          + [plain(t), plain(t)])
    state, _, usage = await begin(t)
    assert len(wire.requests) == 5 and len(state["retrievals"]) == 4
    assert state["proposal_failed"] and "proposal" not in state and not usage["models"][-1]["adopted"]
    assert not usage["reads"] and "independent_extraction" not in state


def test_provider_editor_exposes_every_tagged_learning_mode():
    from app.api.settings import ProviderPatch

    source = (Path(__file__).resolve().parents[2] / "frontend/src/pages/SettingsPage.tsx").read_text()
    select = source.split('<Field label="业务学习输出协议"', 1)[1].split("</select>", 1)[0]
    modes = set(re.findall(r'<option value="([^"]+)"', select))
    assert modes == set(get_args(ProtocolMode))
    for mode in modes:
        assert ProviderPatch(tally_learning_format=mode).tally_learning_format == mode
    assert "form.kind !== 'anthropic'" in select and select.index("prompt_validated") > select.index("</>}")


async def test_gateway_reasoning_hint_options_and_single_dispatch_diagnostic(isolated, wire):
    from app.tally.host import agent as tally_agent

    t = isolated
    model = "deepseek-v4.1-flash-1214"
    await setup_model(t, model, "native_tools_tolerant")

    # 1. Unconfigured proxy rejecting `thinking`: strictly 1 HTTP call (no hidden reissue), clear diagnostic.
    async def reject_thinking(request):
        return httpx2.Response(
            400,
            request=request,
            json={
                "error": {
                    "message": "litellm.UnsupportedParamsError: dashscope does not support parameters: ['thinking'], for model=deepseek-v4.1-flash-1214.",
                    "type": "invalid_request_error",
                }
            },
        )

    wire.responses.append(reject_thinking)
    with pytest.raises(Refusal) as exc:
        await begin(t)
    assert exc.value.code == "model_format_rejected"
    assert exc.value.details["diagnostic"]["field_path"] == "thinking"
    assert len(wire.requests) == 1
    assert json.loads(wire.requests[0].content).get("thinking") == {"type": "disabled"}

    # 2. Explicit `reasoning_hint="enable_thinking"` binds into destination digest and passes blind verify.
    ok_call = completion(call("submit_proposal", minimal(t)), model)
    before_dest = tally_agent.destination(t.prov)
    t.prov.extra = {**(t.prov.extra or {}), "reasoning_hint": "enable_thinking"}
    await t.s.commit()
    await t.s.refresh(t.prov)
    after_dest = tally_agent.destination(t.prov)
    assert after_dest != before_dest
    # Stale consent destination is rejected before any outbound HTTP call.
    with pytest.raises(Refusal) as stale_exc:
        await begin(t)
    assert stale_exc.value.code == "consent"
    t.body.consent.destination = after_dest
    wire.requests.clear()
    wire.responses.extend([deepcopy(ok_call), deepcopy(ok_call)])
    state, event, usage = await begin(t)
    assert len(wire.requests) == 2
    for req in wire.requests:
        body = json.loads(req.content)
        assert body.get("enable_thinking") is False and "thinking" not in body
    assert learn_reextract.verify(event, usage) is True

    # 3. Explicit `reasoning_hint="none"` omits all thinking parameters.
    t.prov.extra = {**(t.prov.extra or {}), "reasoning_hint": "none"}
    await t.s.commit()
    await t.s.refresh(t.prov)
    t.body.consent.destination = tally_agent.destination(t.prov)
    wire.requests.clear()
    wire.responses.extend([deepcopy(ok_call), deepcopy(ok_call)])
    state2, event2, usage2 = await begin(t)
    assert len(wire.requests) == 2
    for req in wire.requests:
        body = json.loads(req.content)
        assert not (set(body) & {"thinking", "enable_thinking", "chat_template_kwargs", "reasoning_effort"})
    assert learn_reextract.verify(event2, usage2) is True


async def test_gateway_tool_400_and_invalid_reasoning_hint_fail_closed(isolated, wire):
    from app.providers import factory
    from app.tally.host import agent as tally_agent

    t = isolated
    model = "deepseek-v4.1-flash-1214"
    await setup_model(t, model, "native_tools_tolerant")

    # False-positive 400 messages must NEVER be misclassified as thinking-hint rejection.
    for msg in (
        "Unknown parameter tools",
        "Unsupported parameter response format",
        "context length exceeded for reasoning model",
    ):
        assert factory.rejects_reasoning_hint_response(
            400, {"error": {"message": msg}}, {"model", "thinking", "tools"}
        ) is False

    async def reject_tools(request):
        return httpx2.Response(
            400,
            request=request,
            json={"error": {"message": "tools parameter is not supported", "param": "tools"}},
        )

    wire.responses.append(reject_tools)
    with pytest.raises(Refusal) as exc:
        await begin(t)
    assert exc.value.code == "model_format_rejected"
    assert exc.value.details["diagnostic"]["field_path"] == "tools"
    assert len(wire.requests) == 1

    # Refresh consent destination BEFORE testing invalid hints (including int 0/1) so _reasoning_hint rejects them directly.
    for bad in ("bogus", 0, 1):
        await t.s.refresh(t.prov)
        t.prov.extra = {**(t.prov.extra or {}), "reasoning_hint": bad}
        await t.s.commit()
        await t.s.refresh(t.prov)
        t.body.consent.destination = tally_agent.destination(t.prov)
        with pytest.raises(Refusal) as bad_hint:
            await begin(t)
        assert bad_hint.value.code == "consent"
        with pytest.raises(ValueError):
            factory.learning_options("openai_compatible", model, "off", 0.0, reasoning_hint=bad)

    # Stale injected LearningModelClient created with "none" must be rejected after consent switches to "enable_thinking".
    await t.s.refresh(t.prov)
    t.prov.extra = {**(t.prov.extra or {}), "reasoning_hint": "none"}
    await t.s.commit()
    await t.s.refresh(t.prov)
    stale_client = LearningModelClient(t.prov)
    t.prov.extra = {**(t.prov.extra or {}), "reasoning_hint": "enable_thinking"}
    await t.s.commit()
    await t.s.refresh(t.prov)
    t.body.consent.destination = tally_agent.destination(t.prov)
    wire.requests.clear()
    with pytest.raises(Refusal) as mismatch:
        await _begin_bound(t, client=stale_client)
    assert mismatch.value.code == "consent"
    assert not wire.requests
