"""Native output through the real SDK, disposable sources and a transport that cannot go online."""
from copy import deepcopy
import json

import httpx2
from jsonschema import Draft202012Validator
import pytest

from app.data import engine
from app.tally.contracts import Refusal, digest
from app.tally.host import active_learning, agent, learn_output, learning_turn
from tests.test_tally_learning_runtime import task, turn
from tests.test_tally_r4_guard_models import reply, scope, wire


async def configure(task, mode):
    item, = await agent.choices(task.s)
    target = item["learning_output"]
    task.prov.extra = {learn_output.SETTING: dict(version=target["version"], target=target["target"], format=mode)}
    await task.s.commit()
    await task.s.refresh(task.prov)
    task.body.consent.destination = agent.destination(task.prov)


@pytest.fixture
async def operation(task):
    source = task.src.id
    op = None

    async def start(mode="json_schema", **kwargs):
        nonlocal op
        if mode:
            await configure(task, mode)
        op = turn(task, **kwargs)
        assert await op.reserve() is None
        return op

    yield start
    if op and op.record is not None:
        await op.abort(RuntimeError())
    await engine.engines.invalidate(source, broadcast=False)


def proposal(task, *, table="T1"):
    text = task.body.materials
    return dict(name="合计", unit="项", fact=dict(table="T1", keys=["seq"], day="day", date_kind="business_date"),
                roster=dict(table="T2", keys=["seq"], day="day", date_kind="business_date"),
                axes=[], types=[], question="", unresolved=[], basis=[], aside=[], issues=[],
                variants=[dict(meaning="按编号计数", quote=text, population=None,
                               left=dict(op="count", field=None, where=None), right=None)],
                grounding=dict(version=1, claims=[dict(kind="source", slot="fact", table=table, quote=text,
                                                       start=0, field=None, op=None, values=None, branch=None,
                                                       variant=None)]))


def native(**action):
    return reply(json.dumps(dict(action=action), ensure_ascii=False))


async def run(op):
    with scope(op):
        return await active_learning.run(op.s, op.p, op.state, op.consent, op)


async def test_one_native_submission_is_scoped_and_checked_before_trial(task, wire, operation):
    op = await operation()
    wire.responses.append(native(proposal=proposal(task)))
    result = await run(op)
    assert not result["progress"].get("can_submit")
    assert result["trial"]["feedback"]["results"][0]["value"] == "3"
    request, = wire.requests
    data = json.loads(request.content)
    assert str(request.url) == task.prov.base_url + "/chat/completions"
    spec = data["response_format"]["json_schema"]
    assert data["response_format"]["type"] == "json_schema" and spec["strict"] is True
    Draft202012Validator.check_schema(spec["schema"])
    assert task.body.materials not in json.dumps(spec, ensure_ascii=False)
    assert [list(row["properties"]) for row in spec["schema"]["properties"]["action"]["anyOf"]] == [
        ["proposal"], ["question", "issues"], ["retrieve"]]
    assert "2025-01-01" not in request.content.decode()
    model, = op.usage["models"]
    assert model["format_status"] == "schema_checked" and model["schema"] == digest(spec["schema"])
    assert model["decision"] == "submit" and model["adopted"] is True
    counts = op.resources["used"]
    assert counts["model_dispatches"] == counts["steps"] == 1
    assert counts["step_metrics"]["shares"]["automatic_trial"] == 1
    assert counts["step_metrics"]["shares"]["evidence"] == 0
    assert "合计" not in json.dumps(op.usage, ensure_ascii=False)


async def test_native_probe_real_receipts_and_repair_are_metered_separately(task, wire, operation):
    op = await operation(share_values=True)
    wire.responses.extend([native(profile=dict(table="T1", columns=["day"])),
                           native(proposal=proposal(task, table="T2")), native(proposal=proposal(task))])
    result = await run(op)
    assert result["probes"][0]["status"] == "observed" and not result["progress"].get("can_submit")
    assert len(wire.requests) == 3
    assert "2025-01-01" not in wire.requests[0].content.decode()
    assert "2025-01-01" in wire.requests[1].content.decode()
    assert [item["format_status"] for item in op.usage["models"]] == ["schema_checked"] * 3
    assert [item["decision"] for item in op.usage["models"]] == ["tool", "repair", "submit"]
    assert op.usage["models"][1]["repair_kind"] == "source_binding"
    assert [(r["model_step"], r["origin"]) for r in op.usage["reads"]] == [(1, "requested"), (3, "automatic")]
    used = op.resources["used"]
    metrics = used["step_metrics"]
    assert used["queries"] == 2 and used["output_tokens"] == 39
    assert metrics["denominator"] == 3 and metrics["unclassified"] == 0
    for key in ("evidence", "source_binding", "correction", "repair", "automatic_trial"):
        assert metrics["counts"][key] == 1 and metrics["shares"][key] == 1 / 3
    assert "2025-01-01" not in json.dumps(op.usage)


@pytest.mark.parametrize("bad,code", [
    ("{", "model_json_invalid"), ('{"action":{},"action":{}}', "model_json_invalid"),
    ('{"action":{"profile":{"table":"T1","columns":["day"]}}}', "model_protocol_invalid"),
    ('{"question":"ignored envelope"}', "model_protocol_invalid"),
])
async def test_invalid_native_reply_never_falls_back_or_dispatches_a_tool(task, wire, operation, bad, code):
    op = await operation()
    wire.responses.extend([reply(bad), native(proposal=proposal(task))])
    state = await run(op)
    assert state["proposal"]["name"] == "合计" and len(wire.requests) == 2
    first, retry = op.usage["models"]
    assert first["code"] == code and first["decision"] == "repair" and not first["adopted"]
    assert retry["correction"] and retry["adopted"]
    assert all(json.loads(r.content)["response_format"]["type"] == "json_schema" for r in wire.requests)
    assert [(r["kind"], r["model_step"]) for r in op.usage["reads"]] == [("trial", 2)]
    used = op.resources["used"]
    assert used["model_refused"] == 1 and used["model_dispatches"] == 2
    assert used["output_tokens"] == 26 and not used["output_unknown"]
    metrics = used["step_metrics"]
    assert metrics["counts"]["correction"] == 1
    assert metrics["shares"]["json_syntax" if code == "model_json_invalid" else "protocol"] == 0.5


async def test_rejected_output_parameter_is_not_retried_or_inferred_from_prose(task, wire, operation):
    op = await operation()

    async def reject(request):
        return httpx2.Response(400, request=request,
                               json={"error": {"param": "response_format", "message": "private diagnostic"}})

    wire.responses.extend([reject, native(proposal=proposal(task))])
    with pytest.raises(Refusal) as exc:
        await run(op)
    assert exc.value.code == "model_format_rejected" and len(wire.requests) == 1
    item, = op.usage["models"]
    assert item["format_status"] == "format_rejected" and item["http_status"] == 400
    assert "private" not in json.dumps(op.usage)
    assert op.resources["used"]["output_unknown"] == 1
    assert op.resources["remaining"]["output_tokens"] == op.caps["output_tokens"] - 3200


def plain(task, **changes):
    return reply(json.dumps({**proposal(task), "axes": {}, "types": {}, "basis": {}, **changes}))


@pytest.mark.parametrize(("mode", "status"), [
    (None, "undeclared"), ("prompt", "prompt_only"), ("json_object", "syntax_only"),
])
async def test_weak_and_legacy_modes_cannot_claim_schema_support(task, wire, operation, mode, status):
    previous = task.body.consent.destination
    op = await operation(mode)
    assert (previous == op.consent.destination) is (mode is None)
    assert op.resources["learning_output"]["status"] == status
    wire.responses.append(plain(task))
    result = await run(op)
    assert result["proposal"]["name"] == "合计" and not result["progress"].get("can_submit")
    request, = wire.requests
    payload = json.loads(request.content)
    step, = op.usage["models"]
    if mode == "json_object":
        assert payload["response_format"] == {"type": "json_object"}
        assert step["format_status"] == "object_checked"
    else:
        assert "response_format" not in payload and step["format"] == "prompt"
    assert "schema" not in step
    if mode is None:
        repair = learn_output.profile(task.prov, retry=True)
        assert repair["format"] == "json_object" and repair["status"] == "undeclared"


@pytest.mark.parametrize("change", ["model", "endpoint", "version", "kind", "format", "shape"])
async def test_stale_or_unsupported_declaration_fails_before_any_request(task, wire, change):
    await configure(task, "json_schema")
    spec = deepcopy(task.prov.extra[learn_output.SETTING])
    if change == "model":
        task.prov.default_model = "another"
    elif change == "endpoint":
        task.prov.base_url = "https://other.invalid"
    elif change == "kind":
        task.prov.kind = "anthropic"
        spec["target"] = learn_output.profile(task.prov)["target"]
    elif change == "version":
        spec["version"] = "previous"
    elif change == "format":
        spec["format"] = "unknown"
    else:
        spec = "json_schema"
    task.prov.extra = {learn_output.SETTING: spec}
    await task.s.commit()
    await task.s.refresh(task.prov)
    task.body.consent.destination = agent.destination(task.prov)
    choice, = await agent.choices(task.s)
    assert choice["learning_output"]["status"] == "unsupported"
    with pytest.raises(Refusal) as caught:
        await turn(task).reserve()
    assert caught.value.code == "model_format_unsupported" and not wire.requests
    assert not await learning_turn.actions(task.s, task.p)


@pytest.mark.parametrize("change", ["downgrade", "loosen", "tools", "route", "messages"])
async def test_serialized_schema_and_route_cannot_be_swapped(task, wire, operation, monkeypatch, change):
    op = await operation()
    send = httpx2.AsyncClient.send

    async def alter(client, request, *args, **kwargs):
        data = json.loads(request.content)
        if change == "downgrade":
            data["response_format"] = {"type": "json_object"}
        elif change == "loosen":
            data["response_format"]["json_schema"]["strict"] = False
        elif change == "tools":
            data["tools"] = [{"type": "function"}]
        elif change == "messages":
            data["messages"].append({"role": "user", "content": "outside the request"})
        else:
            request.url = httpx2.URL(task.prov.base_url + "/responses")
        request = httpx2.Request(request.method, request.url, headers=request.headers, json=data)
        return await send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "send", alter)
    with pytest.raises(Refusal) as caught:
        await run(op)
    assert caught.value.code == "consent" and not wire.requests
    metrics = op.resources["used"]["step_metrics"]
    assert metrics["denominator"] == 0 and metrics["not_sent"] == 1
    assert set(metrics["shares"].values()) == {None}


async def test_request_and_response_protocols_track_the_inquiry_stage(task, wire, operation):
    op = await operation(share_values=True)

    async def choose(request):
        data = json.loads(request.content)
        assert data["response_format"]["json_schema"]["name"] == "learning_inquiry"
        menu = json.loads(data["messages"][1]["content"])["menu"]
        choice = dict(action_id=menu["actions"][0]["action_id"], fingerprint=menu["fingerprint"])
        return httpx2.Response(200, json=reply(json.dumps(choice)), request=request)

    wire.responses.extend([native(proposal={**proposal(task), "roster": None}), choose,
                           native(proposal=proposal(task))])
    result = await run(op)
    assert result["proposal"]["roster"]["table"] == "T2" and not result["progress"].get("can_submit")
    assert len(wire.requests) == 3
    assert [m["stage"] for m in op.usage["models"]] == ["proposal", "inquiry", "amend"]
    assert [r["model_step"] for r in op.usage["reads"]] == [2, 3]
    assert op.resources["used"]["step_metrics"]["shares"]["evidence"] == 1 / 3
    assert op.resources["used"]["step_metrics"]["counts"]["correction"] == 0


async def test_legacy_repair_rates_use_actual_steps_and_ignore_diagnostic_words(task, wire, operation):
    op = await operation(None)
    bad_claim = proposal(task, table="T2")["grounding"]
    wire.responses.extend([reply("{"), reply('{"tool":"unknown","args":{}}'), plain(task, grounding=bad_claim),
                           plain(task, name="json_syntax source_binding protocol")])
    result = await run(op)
    assert result["proposal"]["name"] == "json_syntax source_binding protocol"
    assert len(wire.requests) == 4
    metrics = op.resources["used"]["step_metrics"]
    assert metrics["denominator"] == 4 and not metrics["unclassified"]
    assert metrics["shares"]["json_syntax"] == metrics["shares"]["protocol"] == 1 / 4
    assert metrics["shares"]["source_binding"] == 1 / 4
    assert metrics["shares"]["repair"] == metrics["shares"]["correction"] == 3 / 4
    assert [x["correction"] for x in op.usage["models"]] == [False, True, True, True]


async def test_repeat_failure_and_permission_denial_do_not_invent_observations(task, wire, operation):
    op = await operation(None)
    wire.responses.extend([reply('{"tool":"profile","args":{"table":"T1","columns":["day"]}}'),
                           reply("{"), reply("{"), plain(task)])
    result = await run(op)
    assert result["proposal_failed"] and not result["progress"].get("can_submit")
    assert len(wire.requests) == 3 and not op.usage["reads"]
    assert all(not x["adopted"] for x in op.usage["models"])
    used = op.resources["used"]
    metrics = used["step_metrics"]
    assert metrics["counts"]["json_syntax"] == 2 and metrics["counts"]["correction"] == 1
    assert metrics["counts"]["refused"] == 3 and used["denied"] == 1
    assert used["model_refused"] == 2 and op.usage["models"][-1]["repeated"]
    assert metrics["counts"]["evidence"] == used["queries"] == 0


def test_unobserved_or_legacy_receipts_leave_shares_unmeasured():
    used = learning_turn._usage([dict(kind="answer", interview=False, reads=[], models=[
        dict(status="received"), dict(status="unknown", dispatched=True),
        dict(status="refused", dispatched=False), dict(status="reserved", dispatched=None)])])
    metrics = used["step_metrics"]
    assert metrics["denominator"] == 1 and metrics["dispatch_unknown"] == 2
    assert metrics["not_sent"] == 1 and metrics["unclassified"] == 1
    assert set(metrics["shares"].values()) == {None}
    assert used["output_unknown"] == 3 and used["steps"] == 4


def test_transport_preserves_nested_conditions_and_rejects_duplicate_map_keys(task):
    contract = learn_output.schema("proposal", [])
    body = proposal(task)
    body["axes"] = [{"key": "seq", "value": "编号"}]
    body["types"] = [{"key": "seq", "value": "identity"}]
    atom = dict(field="seq", op="eq", values=[1])
    condition = {"all": [atom, {"not": {"any": [dict(field="seq", op="eq", values=[2])]}}]}
    body["variants"][0]["population"] = condition
    data = json.dumps(dict(action=dict(proposal=body)))
    result = learn_output.decode(data, contract, "proposal")
    assert result["axes"] == {"seq": "编号"} and result["types"] == {"seq": "identity"}
    assert result["variants"][0]["population"] == condition
    body["axes"].append({"key": "seq", "value": "冲突"})
    with pytest.raises(Refusal) as caught:
        learn_output.decode(json.dumps(dict(action=dict(proposal=body))), contract, "proposal")
    assert caught.value.code == "model_protocol_invalid"


async def test_reuse_and_material_lookup_do_not_count_as_fresh_evidence(task, wire, operation):
    op = await operation(share_values=True)
    wire.responses.extend([native(retrieve=dict(query="", offset=0, catalog=True)),
                           native(profile=dict(table="T1", columns=["day", "seq"])),
                           native(profile=dict(table="T1", columns=["seq", "day"])),
                           native(proposal=proposal(task))])
    result = await run(op)
    assert len(result["retrievals"]) == 1 and not result["progress"].get("can_submit")
    assert len(wire.requests) == 4
    assert [read["status"] for read in op.usage["reads"]] == ["received", "reused", "received"]
    metrics = op.resources["used"]["step_metrics"]
    assert metrics["shares"]["evidence"] == metrics["shares"]["reused"] == 1 / 4
    assert metrics["shares"]["automatic_trial"] == 1 / 4
    assert metrics["counts"]["correction"] == 0
    async with task.sessions() as session:
        saved, = await learning_turn.actions(session, task.p)
        assert saved["counts"]["step_metrics"] == metrics
        assert "2025-01-" not in json.dumps(saved)


@pytest.mark.parametrize("bad", ["reason", "multiple", "mixed"])
async def test_native_response_requires_one_unambiguous_result(task, wire, operation, bad):
    op = await operation()
    answer = native(proposal=proposal(task))
    message = answer["choices"][0]["message"]
    if bad == "reason":
        message["refusal"] = "private diagnostic"
    elif bad == "multiple":
        answer["choices"].append(deepcopy(answer["choices"][0]))
    else:
        message["tool_calls"] = [dict(id="unapproved", type="function", function=dict(name="x", arguments="{}"))]
    wire.responses.append(answer)
    with pytest.raises(Refusal) as exc:
        await run(op)
    assert exc.value.code == ("model_output_refused" if bad == "reason" else "model_protocol_invalid")
    assert len(wire.requests) == 1 and not op.usage["reads"]
    assert op.resources["used"]["step_metrics"]["counts"]["refused"] == 1
    assert "private diagnostic" not in json.dumps(op.usage)
