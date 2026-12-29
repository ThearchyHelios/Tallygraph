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
from . import learn_output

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
    require(stop in (None, "end_turn", "stop", "stop_sequence", "completed")
            or (stop == "tool_calls" and item.get("format") == learn_output.TOOLS),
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
        self.output = dict(turn.usage["learning_output"])
        self.stage = self.contract = self.expected = self.returned = None
        self.native = None
        self.keyless = False

    def prepare(self, stage, prompt, tools=(), *, revision=None):
        """Only the host can select a stage and enumerate its permitted actions."""
        self.stage = stage
        require(revision is None or (stage == "amend" and self.output["format"] == learn_output.TOOLS),
                "consent", _CONSENT)
        if self.output["format"] == learn_output.TOOLS:
            from .learn_native import Menu
            self.native = Menu(self.turn, stage, tools)
            if revision:
                self.native.focus(*revision)
                return prompt
            if stage in ("independent", "inquiry"):
                return prompt
            return prompt + ("\n以当前原生函数菜单为准。每步调用一项，不写正文，也不单独返回 JSON。"
                             "完整候选用 submit_proposal，映射用 key、value 对象数组，默认日期类型为 business_date。")
        if self.output["format"] != "json_schema":
            return prompt
        self.contract = learn_output.schema(stage, tools)
        if stage in ("inquiry", "independent"):
            return prompt
        return prompt + (
            "\n本轮采用原生 JSON Schema，传输层以指定结构为准。仅返回 action 对象。"
            "完整提议置于 action.proposal，材料缺口用 action.question 和 action.issues。"
            "工具用 action 下的对应工具名，其值为参数。axes、types、basis 字典按 key 和 value 的对象数组传输，"
            "无项填 []。未指定日期类型用 business_date。条件仍按原子或 all、any、not 的结构传输。"
            "下方工具目录仅说明用途和参数。若示例或目录的格式不同，最终以本轮 JSON Schema 为准。"
        )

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

        require(model is self.model and self.model is not None and factory.model_resolver.get() == self.resolve
                and self.output == self.turn.usage["learning_output"],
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
            if self.keyless:
                # A constructor placeholder is not an authorization to transmit a bearer header.
                # Reject unexpected credentials instead of falling back after an HTTP error.
                headers = request.headers
                require(headers.get_list("authorization") in ([], ["Bearer " + factory.SDK_KEY_PLACEHOLDER])
                        and not any(k in headers for k in ("cookie", "x-api-key", "api-key", "proxy-authorization",
                                                           "openai-organization", "openai-project")),
                        "consent", _CONSENT)
                headers.pop("authorization", None)
            try:
                payload = json.loads(request.content, object_pairs_hook=learn_output._unique,
                                     parse_constant=learn_output._invalid_constant)
            except (TypeError, ValueError, RecursionError):
                raise Refusal("consent", _CONSENT) from None
            paths = ["/v1/messages"] if self.anthropic else ["/chat/completions", "/responses"]
            require(request.method == "POST" and str(request.url) in [self.base_url + p for p in paths]
                    and request.headers.get("host") == request.url.netloc.decode("ascii")
                    and isinstance(payload, dict)
                    and (self.native is not None) == (self.output["format"] == learn_output.TOOLS)
                    and digest(payload.get("response_format")) == self.expected
                    and (payload.get("response_format") is None or str(request.url) == self.base_url + "/chat/completions")
                    and not {"functions", "function_call"}.intersection(payload)
                    and (self.native is not None
                         or not {"tools", "tool_choice", "parallel_tool_calls"}.intersection(payload))
                    and payload.get("model") == self.name and not payload.get("stream") and payload.get("n", 1) == 1
                    and [payload[k] for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
                         if k in payload] == [3200], "consent", _CONSENT)
            if self.native:
                require(self.output["format"] == learn_output.TOOLS and self.stage == self.native.stage
                        and str(request.url) == self.base_url + "/chat/completions"
                        and "cookie" not in request.headers, "consent", _CONSENT)
                self.native.check(payload, item)
            elif self.output["status"] in ("declared", "syntax_only"):
                messages = payload.get("messages")
                require(isinstance(messages, list) and messages
                        and all(type(m) is dict and m.keys() == {"role", "content"} for m in messages)
                        and digest([m["content"] for m in messages]) == item["input"],
                        "consent", _CONSENT)
            if self.stage == "independent":
                from .learn_reextract import check_dispatch
                check_dispatch(self.turn, item, payload, str(request.url), request.headers)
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
            data = (json.loads(response.content, object_pairs_hook=learn_output._unique,
                               parse_constant=learn_output._invalid_constant) if self.native else response.json())
        except (ValueError, UnicodeError, RecursionError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        raw = item["raw_usage"] = _raw_usage(data)
        item["input_tokens"] = raw.get("input_tokens", raw.get("prompt_tokens"))
        item["output_tokens"] = raw.get("output_tokens", raw.get("completion_tokens"))
        item["model_match"] = data["model"] == self.name if data.get("model") else None
        if self.output["status"] in ("declared", "syntax_only") or self.stage == "independent":
            choices = data.get("choices")
            choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
            message = choice.get("message") if isinstance(choice, dict) else None
            if response.status_code >= 300:
                error = data.get("error")
                param = error.get("param") if isinstance(error, dict) else None
                rejected = ("tools", "tool_choice", "parallel_tool_calls") if self.native else ("response_format",)
                item["format_status"] = ("format_rejected" if param in rejected else "http_error")
            elif self.native:
                self.returned = data
            elif self.stage == "independent" and (self.anthropic or str(response.request.url).endswith("/responses")):
                from .learn_reextract import response_text
                self.returned = response_text(data, self.anthropic)
                if self.returned is None:
                    item["format_status"] = "invalid_envelope"
            elif isinstance(message, dict) and message.get("refusal"):
                item["format_status"] = "refused"
            elif (isinstance(message, dict) and message.get("role") == "assistant"
                  and isinstance(message.get("content"), str) and not message.get("tool_calls")
                  and not message.get("function_call") and choice.get("finish_reason") == "stop"):
                self.returned = message["content"]
            else:
                item["format_status"] = "invalid_envelope"
        await self.turn.persist()

    async def invoke(self, model, messages, item):
        self.verify(model)
        self.item, self.blocked, self.returned = item, None, None
        try:
            mode = self.output["format"]
            item.update(format=mode, stage=self.stage)
            options = {}
            if mode == learn_output.TOOLS:
                require(self.native and self.native.stage == self.stage, "model_protocol_missing", "缺少本步函数菜单。")
                options = self.native.prepare(item, messages)
            elif mode == "json_schema":
                require(self.contract and self.stage, "model_protocol_missing", "缺少本轮输出协议。")
                spec = dict(name="learning_" + self.stage, strict=True, schema=self.contract)
                options["response_format"] = dict(type=mode, json_schema=spec)
                item["schema"] = digest(self.contract)
                size = len(json.dumps(options, ensure_ascii=False, separators=(",", ":")))
                require(size + sum(len(m.content) for m in messages) <= 42000,
                        "agent_incomplete", "材料和输出协议超过上下文预算，请缩小本次材料范围。")
            elif mode == "json_object":
                options["response_format"] = dict(type=mode)
            self.expected = digest(options.get("response_format"))
            response = await model.ainvoke(messages, **options)
            require(item["dispatched"] and item.get("returned") and item["model_match"], "consent", _CONSENT)
            self.verify(model)
            return response
        except Exception:
            if item.get("format_status") == "format_rejected":
                raise Refusal("model_format_rejected", "接入拒绝所声明的输出协议，未改用其他格式。") from None
            raise
        finally:
            self.item = None
            if self.blocked:
                raise self.blocked from None

    def decode(self, message, item):
        if self.native:
            try:
                return self.native.decode(self.returned, message, item)
            except Refusal as exc:
                item["format_status"] = exc.code
                raise
            finally:
                self.returned = None
        if self.stage != "independent" and self.output["status"] not in ("declared", "syntax_only"):
            return message
        if item.get("format_status") == "refused":
            raise Refusal("model_output_refused", "模型拒绝提供结构化结果。")
        content = message.content
        if self.stage == "independent":
            from .learn_reextract import response_content
            content = response_content(content)
        if self.returned is None or self.returned != content:
            raise Refusal("model_protocol_invalid", "接入未返回单一结构化回复。")
        try:
            result = learn_output.decode(self.returned, self.contract, self.stage)
        except Refusal as exc:
            item["format_status"] = exc.code
            raise
        finally:
            self.returned = None
        item["format_status"] = {"json_schema": "schema_checked", "json_object": "object_checked",
                                 "prompt": "prompt_checked"}[self.output["format"]]
        return message.model_copy(update={"content": json.dumps(result, ensure_ascii=False, separators=(",", ":"))})

    async def close(self):
        self.returned = None
        if self.client:
            await self.client.aclose()
