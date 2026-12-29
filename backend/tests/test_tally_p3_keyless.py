"""No network or account. Inspect only an offline transport's authentication mode."""
import json
import socket
from types import SimpleNamespace

import httpx2
import pytest

from app.providers import factory
from app.tally.contracts import Refusal
from app.tally.host import learn_output, learn_reextract
from tests.test_tally_learning_runtime import task  # noqa: F401
from tests.test_tally_p3_native_tools import configured, menu, submit
from tests.test_tally_p4_reextract import begin, isolated  # noqa: F401
from tests.test_tally_r4_guard_models import wire  # noqa: F401


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("test transport cannot connect")

    monkeypatch.setattr(socket.socket, "connect", no_network)


@pytest.mark.parametrize("keyed", [False, True])
async def test_native_authorization_matches_explicit_configuration(configured, wire, monkeypatch, keyed):
    # Confine this synthetic marker to memory. Never inspect actual headers outside the test transport.
    from secrets import token_hex
    marker = token_hex(18)
    monkeypatch.setenv("OPENAI_API_KEY", token_hex(18))
    if keyed:
        monkeypatch.setattr(factory, "_resolve_key", lambda _: marker)
    observed = []

    async def transport(request):
        menu(request)
        auth = request.headers.get_list("authorization")
        observed.append((bool(auth), auth == ["Bearer " + marker], "cookie" in request.headers))
        return httpx2.Response(200, json=submit(configured), request=request)

    wire.responses.extend([transport, transport])
    _, event, usage = await begin(configured)
    assert observed == [(keyed, keyed, False)] * 2
    assert len(wire.requests) == 2
    assert all(m["format"] == learn_output.TOOLS and m["http_status"] == 200 for m in usage["models"])
    assert learn_reextract.verify(event, usage)
    assert marker not in json.dumps(usage)


async def test_http_401_never_switches_authentication_or_retries(configured, wire):
    seen = []

    async def reject(request):
        menu(request)
        seen.append("authorization" in request.headers)
        return httpx2.Response(401, json={}, request=request)

    wire.responses.append(reject)
    state, event, usage = await begin(configured)
    assert seen == [False] and len(wire.requests) == 1
    step, = usage["models"]
    assert step["dispatched"] and step["returned"] and not step["adopted"]
    assert (step["http_status"], step["format_status"], step["status"]) == (401, "http_error", "refused")
    assert step["input_tokens"] is step["output_tokens"] is None
    assert state["proposal_failed"] and not state.get("proposal")
    assert not usage["reads"] and not learn_reextract.verify(event, usage)
    assert state["resources"]["used"]["output_unknown"] == 1


@pytest.mark.parametrize("field", ["authorization", "x-api-key", "proxy-authorization", "cookie",
                                   "openai-project", "openai-organization"])
async def test_keyless_rejects_unexpected_sdk_identity_before_transport(configured, wire, monkeypatch, field):
    send = httpx2.AsyncClient.send

    async def changed(client, request, *args, **kwargs):
        request.headers[field] = "unexpected"
        return await send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "send", changed)
    with pytest.raises(Refusal) as refused:
        await begin(configured)
    assert refused.value.code == "consent"
    assert not wire.requests


def test_unreadable_saved_key_does_not_enable_anonymous_mode(monkeypatch):
    provider = SimpleNamespace(kind="openai_compatible", default_model="offline", extra={},
                               api_key=True, base_url="https://offline.invalid")
    binding = SimpleNamespace(keyless=False, base_url=provider.base_url)
    monkeypatch.setattr(factory, "_resolve_key", lambda _: None)
    with pytest.raises(factory.ProviderNotConfigured) as rejected:
        factory.build_chat_model(provider, factory.ModelSpec(), binding=binding)
    assert rejected.value.code == "unavailable_api_key" and not binding.keyless
