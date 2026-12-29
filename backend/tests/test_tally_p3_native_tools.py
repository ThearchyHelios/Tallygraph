"""Controlled SDK transport and unsigned learning actions. No live service."""
from copy import deepcopy
import json

import httpx2
from jsonschema import Draft202012Validator
import pytest

from app.tally.contracts import Refusal
from app.tally.host import agent, learn_output, learn_reextract, learning_turn
from tests.test_tally_learning_runtime import task
from tests.test_tally_p3_model_output import configure, native, proposal
from tests.test_tally_p4_reextract import begin, isolated
from tests.test_tally_r4_guard_models import reply, wire


def call(name, args, uid="c_1"):
    result = reply(stop="tool_calls")
    function = dict(name=name, arguments=json.dumps(args, ensure_ascii=False))
    result["choices"][0]["message"] = dict(role="assistant", content=None, tool_calls=[
        dict(type="function", id=uid, function=function)])
    return result


def submit(t, **fields):
    return call("submit_proposal", {**proposal(t), **fields}, uid="submit")


@pytest.fixture
async def configured(isolated):
    await configure(isolated, learn_output.TOOLS)
    return isolated


def menu(request):
    data = json.loads(request.content)
    assert data["tool_choice"] == "required" and data["parallel_tool_calls"] is False
    assert "response_format" not in data
    result = {}
    for tool in data["tools"]:
        function = tool["function"]
        assert tool["type"] == "function" and function["strict"] is True
        Draft202012Validator.check_schema(function["parameters"])
        result[function["name"]] = function["parameters"]
    return result


async def test_tools_are_explicit_scoped_and_blind(configured, wire):
    t = configured
    wire.responses.extend([submit(t, name="PRIVATE_PRIMARY"), submit(t)])
    state, event, usage = await begin(t)
    assert [list(menu(r)) for r in wire.requests] == [["submit_proposal"], ["submit_proposal"]]
    assert "PRIVATE_PRIMARY" not in wire.requests[-1].content.decode()
    assert len(json.loads(wire.requests[-1].content)["messages"]) == 2
    assert state["proposal"]["name"] == "PRIVATE_PRIMARY" and learn_reextract.verify(event, usage)
    assert usage["learning_output"]["format"] == learn_output.TOOLS
    assert all(m["format_status"] == "tool_checked" and m["function"] == "submit_proposal"
               for m in usage["models"])
    assert state["resources"]["used"]["output_tokens"] == 26
    assert "PRIVATE_PRIMARY" not in json.dumps(usage)
    for key in ("menu", "function", "native_call", "native_messages", "call_key", "repeated", "schema"):
        broken = deepcopy(usage)
        broken["models"][-1].pop(key)
        assert not learn_reextract.verify(event, broken)
        broken = deepcopy(usage)
        broken["models"][0][key] = "other"
        assert not learn_reextract.verify(event, broken)


async def test_same_probe_consumes_a_model_step_but_no_second_read(configured, wire):
    t = configured
    wire.responses.extend([call("profile", dict(table="T1", columns=["day", "seq"])),
                           call("profile", dict(table="T1", columns=["seq", "day"]), uid="c_2"),
                           submit(t), submit(t)])
    state, event, usage = await begin(t, share_values=True)
    assert learn_reextract.verify(event, usage)
    first, retry, final, independent = wire.requests
    assert set(menu(first)) == {"submit_proposal", "profile", "check_identity",
                                "check_distribution", "check_correspondence"}
    assert list(menu(independent)) == ["submit_proposal"]
    calls = json.loads(retry.content)["messages"]
    assert [m["role"] for m in calls] == ["system", "user", "assistant", "tool"]
    assert calls[2]["tool_calls"][0]["id"] == calls[3]["tool_call_id"] == "c_1"
    assert "summary" in json.loads(calls[3]["content"])["result"]
    assert "rejected" in json.loads(json.loads(final.content)["messages"][-1]["content"])
    assert [r["kind"] for r in usage["reads"]] == ["probe", "trial"]
    assert usage["models"][1]["repeated"] and not usage["models"][1]["adopted"]
    counts = state["resources"]["used"]
    assert counts["steps"] == counts["model_dispatches"] == 4
    assert counts["queries"] == 2 and counts["step_metrics"]["counts"]["evidence"] == 1


async def test_inquiry_can_only_select_a_host_issued_action(configured, wire):
    t = configured

    async def choose(request):
        assert list(menu(request)) == ["select_evidence"]
        options = json.loads(json.loads(request.content)["messages"][1]["content"])["menu"]
        action = dict(action_id=options["actions"][0]["action_id"], fingerprint=options["fingerprint"])
        return httpx2.Response(200, request=request, json=call("select_evidence", action))

    wire.responses.extend([submit(t, roster=None), choose, submit(t), submit(t)])
    state, event, usage = await begin(t, share_values=True)
    assert [m["stage"] for m in usage["models"]] == ["proposal", "inquiry", "amend", "independent"]
    assert state["proposal"]["roster"]["table"] == "T2" and learn_reextract.verify(event, usage)
    assert [list(menu(r)) for r in wire.requests[2:]] == [["submit_proposal"], ["submit_proposal"]]


async def test_repeated_invalid_submission_is_not_an_override(configured, wire):
    t = configured
    invalid = submit(t, grounding=proposal(t, table="T2")["grounding"])
    wire.responses.extend([deepcopy(invalid) for _ in range(6)] + [submit(t)])
    state, event, usage = await begin(t, share_values=True)
    assert len(wire.requests) == 6 and "proposal" not in state
    assert set(menu(wire.requests[-1])) == {"submit_proposal", "report_gap"}
    assert all(m["repeated"] and not m["adopted"] for m in usage["models"][1:])
    assert not usage["reads"] and not learn_reextract.verify(event, usage)
    assert state["resources"]["used"]["output_tokens"] == 78


@pytest.mark.parametrize("change", ["endpoint", "model", "provider_kind"])
async def test_native_declaration_is_never_portable(configured, wire, change):
    t = configured
    if change == "endpoint":
        t.prov.base_url = "https://other.invalid"
    elif change == "model":
        t.prov.default_model = "other"
    else:
        t.prov.kind = "anthropic"
    await t.s.commit()
    await t.s.refresh(t.prov)
    t.body.consent.destination = agent.destination(t.prov)
    with pytest.raises(Refusal) as caught:
        await begin(t)
    assert caught.value.code == "model_format_unsupported" and not wire.requests


async def test_refused_function_contract_never_causes_a_json_fallback(configured, wire):
    t = configured

    async def unsupported(request):
        return httpx2.Response(400, request=request, json={"error": {"param": "tools", "message": "private"}})

    wire.responses.extend([unsupported, submit(t)])
    with pytest.raises(Refusal) as caught:
        await begin(t)
    assert caught.value.code == "model_format_rejected" and len(wire.requests) == 1
    action, = await learning_turn.actions(t.s, t.p)
    assert action["counts"]["output_unknown"] == 1 and "private" not in json.dumps(action)


@pytest.mark.parametrize("change", ["prompt_json", "unknown", "forbidden", "mixed", "parallel", "extra",
                                    "malformed", "duplicates", "refusal", "stop"])
async def test_never_adopt_ambiguous_or_undeclared_calls(configured, wire, change):
    t = configured
    answer = submit(t)
    choice = answer["choices"][0]
    msg = choice["message"]
    fun = msg["tool_calls"][0]["function"]
    if change == "prompt_json":
        answer = native(proposal=proposal(t))
    elif change == "unknown":
        fun["name"] = "approve"
    elif change == "forbidden":
        answer = call("profile", dict(table="T1", columns=["seq"]))
    elif change == "mixed":
        msg["content"] = "untrusted"
    elif change == "parallel":
        msg["tool_calls"] *= 2
    elif change == "extra":
        fun["arguments"] = json.dumps({**proposal(t), "untrusted": True})
    elif change == "malformed":
        fun["arguments"] = "{"
    elif change == "duplicates":
        fun["arguments"] = '{"name":"x",' + fun["arguments"][1:]
    elif change == "refusal":
        msg["refusal"] = "private diagnostic"
    else:
        choice["finish_reason"] = "stop"
    wire.responses.extend([answer, submit(t), submit(t)])
    if change == "refusal":
        with pytest.raises(Refusal) as caught:
            await begin(t)
        assert caught.value.code == "model_output_refused" and len(wire.requests) == 1
        action, = await learning_turn.actions(t.s, t.p)
        assert not action["usage"]["reads"] and action["counts"]["model_adopted"] == 0
        assert "private diagnostic" not in json.dumps(action)
        return
    state, event, usage = await begin(t)
    first, retry, blind = usage["models"]
    assert first["status"] == "refused" and first["decision"] == "repair" and not first["adopted"]
    assert first["diagnostic"]["recoverable"] and retry["correction"] and retry["adopted"]
    assert blind["stage"] == "independent" and learn_reextract.verify(event, usage)
    assert [r["model_step"] for r in usage["reads"]] == [2]
    assert list(menu(wire.requests[0])) == list(menu(wire.requests[1])) == ["submit_proposal"]
    assert state["resources"]["used"]["model_dispatches"] == 3


@pytest.mark.parametrize("change", ["name", "route", "strict", "schema", "parallel", "choice", "history", "role"])
async def test_sdk_wire_cannot_substitute_the_menu_or_a_past_call(configured, wire, monkeypatch, change):
    t = configured
    send = httpx2.AsyncClient.send

    async def alter(client, request, *args, **kwargs):
        data = json.loads(request.content)
        if wire.requests:
            fun = data["tools"][0]["function"]
            if change == "name":
                fun["name"] = "other"
            elif change == "route":
                request.url = httpx2.URL(t.prov.base_url + "/responses")
            elif change == "strict":
                fun["strict"] = False
            elif change == "schema":
                fun["parameters"]["additionalProperties"] = True
            elif change == "parallel":
                data["parallel_tool_calls"] = True
            elif change == "choice":
                data["tool_choice"] = "auto"
            elif change == "history":
                data["messages"][2]["tool_calls"][0]["function"]["arguments"] = "{}"
            else:
                data["messages"][3]["tool_call_id"] = "other"
            request = httpx2.Request(request.method, request.url, headers=request.headers, json=data)
        return await send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "send", alter)
    wire.responses.extend([call("profile", dict(table="T1", columns=["seq"])), submit(t), submit(t)])
    with pytest.raises(Refusal) as caught:
        await begin(t, share_values=True)
    assert caught.value.code == "consent" and len(wire.requests) == 1
    action, = await learning_turn.actions(t.s, t.p)
    assert action["counts"]["queries"] == action["counts"]["model_dispatches"] == 1
    assert action["counts"]["step_metrics"]["not_sent"] == 1
