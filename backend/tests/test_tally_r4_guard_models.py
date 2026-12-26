"""Disposable providers, real SDK serialization, no network or external service."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json

import httpx2
from langchain_core.messages import HumanMessage
import pytest

from app.db.base import new_id
from app.db.models import Provider
from app.providers import factory
from app.tally.contracts import Refusal, digest
from app.tally.host import agent, learning_turn
from agentlab_harness.agent.structured import invocation_meter
from tests.test_tally_learning_runtime import task, turn


@pytest.fixture
def wire(monkeypatch):
    class Stub:
        def __init__(self):
            self.requests = []
            self.responses = []

        async def handle(self, request):
            self.requests.append(request)
            answer = self.responses.pop(0)
            if isinstance(answer, Exception):
                raise answer
            if callable(answer):
                return await answer(request)
            return httpx2.Response(200, json=answer, request=request)

    stub = Stub()
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", stub.handle)
    return stub


def reply(text='{"ok":true}', model="unused", stop="stop", outgoing=13):
    return {"id": "local", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": stop}],
            "usage": {"prompt_tokens": 71, "completion_tokens": outgoing, "total_tokens": 71 + outgoing}}


@contextmanager
def scope(op):
    token = invocation_meter.set(op.invoke)
    try:
        with op.model_scope():
            yield
    finally:
        invocation_meter.reset(token)


async def get_model(op):
    spec = factory.ModelSpec(provider=op.consent.provider, model=op.usage["model"], max_tokens=3200,
                             thinking="off", temperature=0, max_retries=0, timeout=100)
    model, _ = await factory.get_chat_model(op.s, spec)
    return model


async def ask(op):
    async def validate(obj):
        return obj

    with scope(op):
        return await agent.ask(op.s, op.p, op.consent, "controlled", {"test": "synthetic"}, validate, steps=2)


async def test_exact_id_ignores_earlier_name_collision_and_global_cache(task, wire, monkeypatch):
    import langchain_core.language_models.chat_models as core

    class UnusableCache:
        async def alookup(self, *args):
            pytest.fail("learning read an unscoped response cache")

        async def aupdate(self, *args):
            pytest.fail("learning populated an unscoped response cache")

    monkeypatch.setattr(core, "get_llm_cache", lambda: UnusableCache())
    other = Provider(id=new_id(), name=task.prov.id, kind="openai_compatible", default_model="unused",
                     base_url="https://unapproved.invalid", created_at=task.prov.created_at.replace(year=2010))
    task.s.add(other)
    await task.s.commit()
    op = turn(task)
    await op.reserve()
    wire.responses.extend([reply("invalid"), reply()])
    result, audit = await ask(op)
    assert result == {"ok": True} and audit["provider"] == task.prov.id
    assert [x["action"] for x in audit["steps"]] == ["repair", "submit"]
    assert len(wire.requests) == 2
    for request in wire.requests:
        assert str(request.url) == task.prov.base_url + "/chat/completions"
        assert json.loads(request.content)["model"] == task.prov.default_model
    first, second = op.usage["models"]
    assert not first["adopted"] and first["decision"] == "repair" and second["adopted"]
    assert first["endpoint"] == digest(str(wire.requests[0].url))
    counts = op.resources["used"]
    assert counts["model_adopted"] == 1 and counts["model_dispatches"] == counts["model_returns"] == 2
    assert counts["output_tokens"] == 26 and counts["input_tokens"] == 142
    assert not factory.model_resolver.get() and not factory.single_dispatch.get()
    state = await op.finish({**op.state, "progress": {"status": "review"}})
    assert state["resources"]["used"]["model_adopted"] == 1
    assert op.binding.client.is_closed


@pytest.mark.parametrize("kind", ["anthropic", "openai"])
async def test_authorized_default_is_explicit_and_sdk_bound(task, wire, monkeypatch, kind):
    monkeypatch.setattr(factory, "_resolve_key", lambda _: "local-placeholder")
    task.prov.kind, task.prov.base_url = kind, None
    await task.s.commit()
    task.body.consent.destination = agent.destination(task.prov)
    op = turn(task)
    await op.reserve()
    if kind == "anthropic":
        wire.responses.append(dict(id="local", type="message", model="unused", role="assistant",
                                   content=[dict(type="text", text='{"ok":true}')], stop_reason="end_turn",
                                   usage=dict(input_tokens=71, output_tokens=13)))
        expected = "https://api.anthropic.com/v1/messages"
    else:
        wire.responses.append(reply())
        expected = "https://api.openai.com/v1/chat/completions"
    result, _ = await ask(op)
    assert result == {"ok": True}
    request, = wire.requests
    assert str(request.url) == expected
    assert op.resources["used"]["output_tokens"] == 13
    assert "local-placeholder" not in json.dumps(op.usage)
    await op.abort(ValueError())


@pytest.mark.parametrize("key", ["OPENAI_BASE_URL", "OPENAI_API_BASE", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_URL"])
async def test_unapproved_implicit_route_is_rejected(task, wire, monkeypatch, key):
    task.prov.kind = "anthropic" if key.startswith("ANTHROPIC") else "openai"
    task.prov.base_url = None
    await task.s.commit()
    task.body.consent.destination = agent.destination(task.prov)
    monkeypatch.setenv(key, "http://other.invalid")
    with pytest.raises(Refusal) as exc:
        await turn(task).reserve()
    assert exc.value.code == "consent" and not wire.requests


@pytest.mark.parametrize("url", ["https://local.test@other.invalid", "https://local.test?alt=other.invalid",
                                 "https://local.test#target", "https://local.test/../other",
                                 "https://local.test\\@other.invalid", "ftp://local.test", None])
async def test_ambiguous_endpoint_is_never_used(task, wire, url):
    task.prov.base_url = url
    await task.s.commit()
    task.body.consent.destination = agent.destination(task.prov)
    with pytest.raises(Refusal):
        await turn(task).reserve()
    assert not wire.requests


@pytest.mark.parametrize("change", ["model", "base", "wrapper", "client", "sdk", "cache", "hook", "max_retries",
                                    "transport"])
async def test_rejects_substituted_instance_even_after_construction(task, wire, change):
    op = turn(task)
    await op.reserve()
    with scope(op):
        model = await get_model(op)
        if change == "model":
            model.model_name = "other"
        elif change == "base":
            model.root_async_client.base_url = "https://other.invalid"
        elif change == "wrapper":
            model = model.model_copy()
        elif change == "client":
            model.async_client = object()
        elif change == "sdk":
            model.root_async_client._client = object()
        elif change == "cache":
            model.cache = True
        elif change == "hook":
            op.binding.client.event_hooks["request"].clear()
        elif change == "transport":
            model.http_async_client = object()
        else:
            model.root_async_client.max_retries = 1
        with pytest.raises(Refusal) as exc:
            await op.invoke(model, [HumanMessage(content="synthetic")])
        assert exc.value.code == "consent" and not wire.requests
        assert op.resources["used"]["model_dispatches"] == op.resources["used"]["output_unknown"] == 0
    await op.abort(exc.value)


@pytest.mark.parametrize("change", ["url", "model", "host", "disabled"])
async def test_guard_checks_serialized_request_before_transport(task, wire, monkeypatch, change):
    op = turn(task)
    await op.reserve()
    original = httpx2.AsyncClient.send

    async def corrupt(client, request, *args, **kwargs):
        if change == "url":
            request.url = httpx2.URL("https://other.invalid/other")
        elif change == "model":
            request = httpx2.Request(request.method, request.url, headers=request.headers,
                                     json={**json.loads(request.content), "model": "other"})
        elif change == "host":
            request.headers["host"] = "other.invalid"
        else:
            async with task.sessions() as other:
                row = await other.get(Provider, task.prov.id)
                row.enabled = False
                await other.commit()
        return await original(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "send", corrupt)
    with pytest.raises(Refusal) as exc:
        await ask(op)
    assert not wire.requests and exc.value.code == "consent"
    assert op.usage["models"][0]["status"] == "refused"
    await op.abort(exc.value)


@pytest.mark.parametrize("status", [307, 400, 429, 500])
async def test_redirect_or_error_cannot_reissue(task, wire, status):
    async def fail(request):
        return httpx2.Response(status, request=request, headers={"Location": "https://other.invalid"},
                               json={"error": {"message": "unsupported thinking parameter"}})

    wire.responses.extend([fail, reply()])
    op = turn(task)
    await op.reserve()
    with pytest.raises(Refusal) as exc:
        await ask(op)
    assert len(wire.requests) == 1
    assert op.resources["used"]["model_dispatches"] == 1 and op.resources["used"]["output_unknown"] == 1
    assert op.usage["models"][0]["http_status"] == status
    await op.abort(exc.value)


@pytest.mark.parametrize("case", ["truncated", "overspend", "wrong", "missing", "negative"])
async def test_usage_retained_even_when_response_cannot_be_adopted(task, wire, case):
    data = reply(stop="length" if case == "truncated" else "stop", model="foreign" if case == "wrong" else "unused",
                 outgoing={"overspend": 3300, "negative": -1}.get(case, 13))
    if case == "missing":
        data.pop("usage")
    op = turn(task)
    await op.reserve()
    wire.responses.append(data)
    if case == "missing":
        await ask(op)
    else:
        with pytest.raises(Refusal):
            await ask(op)
    receipt, = op.usage["models"]
    assert receipt["adopted"] is (case == "missing")
    assert receipt["returned"] and receipt["dispatched"]
    if case in {"negative", "missing"}:
        assert op.resources["used"]["output_unknown"] == 1
        assert op.resources["remaining"]["output_tokens"] == op.caps["output_tokens"] - 3200
    else:
        assert receipt["output_tokens"] == data["usage"]["completion_tokens"]
    assert "synthetic" not in json.dumps(op.usage)
    await op.abort(ValueError())


async def test_cancelled_transport_remains_charged_on_explicit_retry(task, wire):
    waiting = asyncio.Event()

    async def hang(request):
        waiting.set()
        await asyncio.Future()

    op = turn(task, request_id="first")
    await op.reserve()
    wire.responses.append(hang)
    running = asyncio.create_task(ask(op))
    await asyncio.wait_for(waiting.wait(), 3)
    async with task.sessions() as s:
        active, = await learning_turn.actions(s, task.p)
        assert active["usage"]["models"][0]["dispatched"] is None
        assert active["counts"]["model_unknown"] == active["counts"]["output_unknown"] == 1
    running.cancel()
    with pytest.raises(asyncio.CancelledError) as exc:
        await running
    await op.abort(exc.value)
    await task.s.refresh(task.row)
    await task.s.refresh(task.prov)
    retry = turn(task, request_id="retry", acknowledge_action=op.action_id)
    await retry.reserve()
    used = retry.resources["used"]
    assert used["model_unknown"] == used["output_unknown"] == used["retries"] == len(wire.requests) == 1
    assert retry.usage["attempt"] == 2 and retry.resources["remaining"]["output_tokens"] == retry.caps["output_tokens"] - 3200
    await retry.abort(TimeoutError())


async def test_revocation_after_dispatch_preserves_raw_cost_without_adopting(task, wire):
    op = turn(task)
    await op.reserve()

    async def change(request):
        async with task.sessions() as s:
            provider = await s.get(Provider, task.prov.id)
            provider.base_url = "https://other.invalid"
            await s.commit()
        return httpx2.Response(200, json=reply(), request=request)

    wire.responses.append(change)
    with pytest.raises(Refusal) as caught:
        await ask(op)
    assert caught.value.code == "consent"
    await op.abort(caught.value)
    entry, = await learning_turn.actions(task.s, task.p)
    receipt, = entry["usage"]["models"]
    assert entry["status"] == "failed" and receipt["raw_usage"]["completion_tokens"] == 13
    assert receipt["complete"] and not receipt["adopted"]
    assert entry["counts"]["model_dispatches"] == entry["counts"]["model_returns"] == 1
    assert entry["counts"]["model_adopted"] == entry["counts"]["model_unknown"] == 0


def test_legacy_usage_cannot_create_budget_or_claim_missing_costs():
    history = [dict(kind="answer", interview=False, reads=[dict(kind="trial", status="refused")],
                    models=[dict(status="received", input_tokens=-10, output_tokens=-80, cost=-1),
                            dict(status="received", input_tokens=False, output_tokens=True)])]
    used = learning_turn._usage(history)
    assert used["input_tokens"] == used["output_tokens"] == 0
    assert used["input_unknown"] == used["output_unknown"] == used["cost_unknown"] == 2
    assert used["read_unknown"] == 1


async def test_nonempty_messages_never_reach_unbound_instance(task):
    op = turn(task)
    await op.reserve()

    class Unbound:
        async def ainvoke(self, messages):
            pytest.fail("an unapproved model received a prompt")

    with pytest.raises(Refusal) as exc:
        await op.invoke(Unbound(), [HumanMessage(content="private")])
    assert exc.value.code == "consent" and op.resources["used"]["model_dispatches"] == 0
    await op.abort(exc.value)


async def test_data_free_meter_cannot_reach_sdk_transport(task, wire):
    from langchain_openai import ChatOpenAI

    op = turn(task)
    await op.reserve()
    external = ChatOpenAI(api_key="local-placeholder", base_url="https://outside.invalid", model="unused")
    local = factory.build_chat_model(task.prov, factory.ModelSpec())
    with pytest.raises(Refusal):
        await op.invoke(external, [])
    with pytest.raises(ValueError):
        await op.invoke(local, [])
    assert not wire.requests
    await op.abort(RuntimeError())


async def test_cannot_resolve_another_model_in_the_same_loop(task, wire):
    approved = turn(task, request_id="one")
    await approved.reserve()
    wire.responses.append(reply())
    with scope(approved):
        model = await get_model(approved)
        with pytest.raises(Refusal):
            await get_model(approved)
        assert (await approved.invoke(model, [HumanMessage(content="ok")])).content
    assert not factory.model_resolver.get()
    assert len(wire.requests) == 1
    await approved.abort(ValueError())


async def test_concurrent_hosts_cannot_swap_instances_or_accounting(task, wire):
    one = turn(task)
    await one.reserve()
    async with task.sessions() as s:
        two = learning_turn.Turn(s, task.p, deepcopy(task.state), None, task.body, "begin")
        await two.reserve()
        barrier = asyncio.Barrier(2)
        models = {}
        wire.responses.extend([reply(), reply()])

        async def run(op, other):
            with scope(op):
                models[op] = await get_model(op)
                await barrier.wait()
                with pytest.raises(Refusal) as caught:
                    await op.invoke(models[other], [HumanMessage(content="private")])
                assert caught.value.code == "consent"
                await op.invoke(models[op], [HumanMessage(content=op.uid)])
                assert op.resources["used"]["model_dispatches"] == 1
                assert op.resources["used"]["output_tokens"] == 13

        await asyncio.gather(run(one, two), run(two, one))
        assert one.binding.client is not two.binding.client
        assert {json.loads(r.content)["messages"][0]["content"] for r in wire.requests} == {one.uid, two.uid}
        await one.abort(ValueError())
        await two.abort(ValueError())
