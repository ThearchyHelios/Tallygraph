"""A single host-approved model instance and its final SDK request.

Only the learning host installs this resolver. The model never receives the
consent object, and neither credentials nor request/response bodies enter the
operational receipts.
"""
from __future__ import annotations

import json
import math
import os
from urllib.parse import urlsplit

import httpx2


from ..contracts import Refusal, digest, require

_DEFAULTS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}
_CONSENT = "模型实例或实际请求目的地与授权不符，请重新核对接入。"


def endpoint(row):
    """Consent names the stored base, or the provider's built-in default only."""
    base = row.base_url or _DEFAULTS.get(row.kind)
    require(base and row.kind in {*_DEFAULTS, "openai_compatible"} and isinstance(row.extra or {}, dict)
            and not (row.extra or {}).get("headers"), "consent", _CONSENT)
    if not row.base_url:
        names = (("OPENAI_API_BASE", "OPENAI_BASE_URL") if row.kind == "openai" else
                 ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_URL"))
        require(all(not os.environ.get(k) or os.environ[k].rstrip("/") == base for k in names),
                "consent", _CONSENT)
    try:
        parsed = urlsplit(base)
        url = httpx2.URL(base)
        require(parsed.scheme in {"https", "http"} and parsed.hostname and parsed.hostname == url.host
                and parsed.port != 0 and parsed.username is None and not any(c in base for c in "\\?#%")
                and base.isascii() and all(32 < ord(c) < 127 for c in base)
                and "//" not in parsed.path and not {".", ".."}.intersection(parsed.path.split("/")),
                "consent", _CONSENT)
    except (ValueError, httpx2.InvalidURL):
        raise Refusal("consent", _CONSENT) from None
    return str(url).rstrip("/")


def token_count(n):
    return n if type(n) is int and 0 <= n < 2**63 else None


def known_cost(price):
    return type(price) in (float, int) and 0 <= price < 2**63 and math.isfinite(price)


def _raw_usage(data):
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {k: token_count(usage[k]) for k in (
        "prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
        "total_tokens", "cache_read_input_tokens", "cache_creation_input_tokens") if k in usage}


def account(item, message):
    """Keep reported usage even when a later scope, shape or budget check fails."""
    usage = getattr(message, "usage_metadata", None) or {}
    metadata = getattr(message, "response_metadata", None) or {}
    require(isinstance(usage, dict) and isinstance(metadata, dict),
            "model_usage", "模型用量回执无效。")
    details = usage.get("output_token_details")
    price = metadata.get("response_cost")
    if known_cost(price):
        item["cost"] = price
    item["reasoning"] = token_count(details.get("reasoning")) if isinstance(details, dict) else None
    for name in ("input_tokens", "output_tokens"):
        # SDKs may substitute zero for absent counters. Preserve unknowns.
        if "raw_usage" not in item:
            item[name] = token_count(usage.get(name))
        elif item.get(name) is not None and token_count(usage.get(name)) is not None:
            item[name] = max(item[name], usage[name])
    stop = metadata.get("finish_reason") or metadata.get("stop_reason") or metadata.get("status")
    item["truncated"] = stop in ("length", "max_tokens", "incomplete", "model_context_window_exceeded")
    require(not item.get("truncated"), "model_truncated", "模型回复被截断，不能作为完整结果使用。")
    require(stop in (None, "end_turn", "stop", "stop_sequence", "completed"),
            "model_incomplete", "模型未返回可采用的完整结果。")
    require(not any(n is None for n in item.get("raw_usage", {}).values())
            and all(usage.get(k) is None or token_count(usage[k]) is not None for k in ("input_tokens", "output_tokens")),
            "model_usage", "模型用量回执无效。")
    require((item.get("output_tokens") or 0) <= 3200, "model_budget", "模型返回用量超限。")


class Binding:
    """One resolver per turn, no shared client, response cache, proxy or redirects."""

    def __init__(self, turn):
        self.turn = turn
        self.model = self.client = self.item = self.blocked = None

    async def resolve(self, session, spec):
        from app.providers import factory

        turn = self.turn
        row = await turn.check()
        require(session is turn.s and row and spec.provider == row.id and spec.model == row.default_model
                and spec.max_retries == 0 and spec.max_tokens == 3200 and self.client is None
                and factory.model_resolver.get() == self.resolve,
                "consent", _CONSENT)
        self.name, self.base_url = row.default_model, endpoint(row)
        self.anthropic = row.kind == "anthropic"
        self.force_json = bool(row.kind == "openai_compatible"
                               and getattr(getattr(turn, "body", None), "retry_format", False))
        self.client = httpx2.AsyncClient(
            trust_env=False, follow_redirects=False,
            event_hooks={"request": [self.dispatch], "response": [self.receive]})
        self.transport = self.client._transport
        self.model = factory.build_chat_model(row, spec, binding=self)
        self.root = self.model._async_client if self.anthropic else self.model.root_async_client
        self.verify(self.model)
        return self.model, self.name

    def verify(self, model):
        from app.providers import factory

        require(model is self.model and self.model is not None and factory.model_resolver.get() == self.resolve,
                "consent", _CONSENT)
        root = self.root
        if self.anthropic:
            matched = (model._async_client is root and model.model == self.name
                       and root.messages._client is root and model.anthropic_api_url == self.base_url)
        else:
            matched = (model.root_async_client is root and model.async_client is root.chat.completions
                       and model.async_client._client is root and model.model_name == self.name
                       and model.openai_api_base == self.base_url and model.http_async_client is self.client)
        require(matched and root._client is self.client and str(root.base_url).rstrip("/") == self.base_url
                and model.cache is False and model.disable_streaming is True
                and model.max_retries == root.max_retries == 0 and model.max_tokens == 3200
                and not self.client.follow_redirects and not self.client.trust_env
                and self.client._transport is self.transport and not self.client._mounts
                and self.client.event_hooks == {"request": [self.dispatch], "response": [self.receive]},
                "consent", _CONSENT)

    async def dispatch(self, request):
        """HTTP client hook, after SDK URL joining and serialization, before transport."""
        from app.providers import factory

        try:
            item = self.item
            require(item is not None and item["dispatched"] is False and factory.single_dispatch.get(),
                    "consent", _CONSENT)
            payload = json.loads(request.content)
            paths = ["/v1/messages"] if self.anthropic else ["/chat/completions", "/responses"]
            require(request.method == "POST" and str(request.url) in [self.base_url + p for p in paths]
                    and request.headers.get("host") == request.url.netloc.decode("ascii")
                    and isinstance(payload, dict)
                    and (not self.force_json or payload.get("response_format") == {"type": "json_object"})
                    and payload.get("model") == self.name and not payload.get("stream") and payload.get("n", 1) == 1
                    and [payload[k] for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
                         if k in payload] == [3200], "consent", _CONSENT)
            # At this checkpoint an interruption cannot establish delivery.
            item.update(endpoint=digest(str(request.url)), dispatched=None)
            try:
                await self.turn.persist()
                await self.turn.check()
                self.verify(self.model)
            except BaseException:
                item["dispatched"] = False
                raise
            item["dispatched"] = True
        except Refusal as exc:
            # Some SDKs translate client hook errors into generic connection errors.
            self.blocked = exc
            raise

    async def receive(self, response):
        item = self.item
        item["http_status"] = response.status_code
        await response.aread()
        item["returned"] = True
        try:
            data = response.json()
        except (ValueError, UnicodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        raw = item["raw_usage"] = _raw_usage(data)
        item["input_tokens"] = raw.get("input_tokens", raw.get("prompt_tokens"))
        item["output_tokens"] = raw.get("output_tokens", raw.get("completion_tokens"))
        item["model_match"] = data["model"] == self.name if data.get("model") else None
        await self.turn.persist()

    async def invoke(self, model, messages, item):
        self.verify(model)
        self.item, self.blocked = item, None
        try:
            # Constrain syntax on an explicitly authorized repair, not business semantics.
            # A provider that declines JSON mode is never retried outside the original meter.
            options = {"response_format": {"type": "json_object"}} if self.force_json else {}
            if self.force_json:
                item["format"] = "json_object"
            response = await model.ainvoke(messages, **options)
            require(item["dispatched"] and item.get("returned") and item["model_match"], "consent", _CONSENT)
            self.verify(model)
            return response
        finally:
            self.item = None
            if self.blocked:
                raise self.blocked from None

    async def close(self):
        if self.client:
            await self.client.aclose()
