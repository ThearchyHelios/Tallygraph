"""Destination-bound, single-dispatch learning client and host receipt adapter."""
from __future__ import annotations

from copy import copy
import json
import math
import os
from types import MappingProxyType
from urllib.parse import urlsplit

import httpx2

from ..contracts import Refusal, digest, require
from ..v2_contracts.llm_protocol import (
    LearningModelClient as ClientPort, ModelCallSpec, ModelDecodeDiagnostic, ModelResponseEnvelope,
)
from . import learn_output

_DEFAULTS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}
_CONSENT = "模型实例或实际请求目的地与授权不符，请重新核对接入。"
_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
               "total_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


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
    except (ValueError, httpx2.InvalidURL) as exc:
        raise Refusal("consent", _CONSENT) from exc
    return str(url).rstrip("/")


def token_count(n):
    return n if type(n) is int and 0 <= n < 2**63 else None


def known_cost(price):
    return type(price) in (float, int) and 0 <= price < 2**63 and math.isfinite(price)


def _raw_usage(data):
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {k: token_count(usage[k]) for k in _USAGE_KEYS if usage.get(k) is not None}


def _rejected_receipt(error, anthropic):
    """Only read budget evidence from a rejected envelope, never assistant content."""
    usage = {}
    for key in _USAGE_KEYS:
        counts = [n for n in error.values("usage", key) if token_count(n) is not None]
        if counts:
            usage[key] = max(counts)
    stops = error.values("stop_reason") if anthropic else error.values("choices", ..., "finish_reason")
    reasons = [s for s in stops if isinstance(s, str)]
    stop = next((s for s in reasons if learn_output.truncated(s)), reasons[0] if reasons else None)
    return usage, stop


def _compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _wire_message(message):
    roles = {"system": "system", "human": "user", "ai": "assistant", "tool": "tool"}
    out = dict(role=roles[message.type], content=message.content)
    if message.type == "tool":
        out["tool_call_id"] = message.tool_call_id
    elif message.type == "ai":
        replay = message.additional_kwargs.get("reasoning_payload") or {}
        require(replay.keys() <= {"reasoning_content", "reasoning", "reasoning_details"}, "consent", _CONSENT)
        out.update(replay)
        if message.tool_calls:
            call, = message.tool_calls
            out["tool_calls"] = [dict(type="function", id=call["id"],
                                      function=dict(name=call["name"], arguments=_compact(call["args"])))]
    return out


def _schema_name(stage):
    return {"propose": "proposal", "select_evidence": "inquiry", "reextract": "independent",
            "revise_rules": "amend", "revise_fields": "amend"}.get(stage, stage)


def _reasoning_hint(row):
    hint = (getattr(row, "extra", None) or {}).get("reasoning_hint")
    require(hint is None or type(hint) is bool or hint in ("auto", "none", "enable_thinking"), "consent", _CONSENT)
    return hint


def _request(spec, kind, *, reasoning_hint=None):
    from app.providers.factory import learning_options

    options = learning_options(kind, spec.destination_model, spec.thinking, spec.temperature,
                               native_tools=spec.mode in learn_output.NATIVE, reasoning_hint=reasoning_hint)
    allowed = {"temperature", *spec.policy.allowed_extra_body_keys}
    if kind == "anthropic":
        allowed.add("output_config")
    require(options.keys() <= allowed, "consent", _CONSENT)
    messages = spec.messages
    payload = dict(model=spec.destination_model, messages=messages, **options)
    if kind == "anthropic":
        require(spec.mode == "prompt_validated", "model_format_unsupported", _CONSENT)
        payload["max_tokens"] = spec.max_tokens
        if messages[0]["role"] == "system":
            payload.update(system=messages[0]["content"], messages=messages[1:])
    else:
        payload["max_completion_tokens" if kind == "openai" else "max_tokens"] = spec.max_tokens
        if spec.mode in learn_output.NATIVE:
            payload.update(tools=spec.tools, tool_choice=spec.tool_choice, parallel_tool_calls=False)
        elif spec.mode == "json_schema":
            schema = dict(name="learning_" + _schema_name(spec.stage), strict=True, schema=spec.output_schema)
            payload["response_format"] = dict(type="json_schema", json_schema=schema)
        elif spec.mode == "json_object":
            payload["response_format"] = dict(type="json_object")
    return payload


def _failed(category, field, *, usage=None, finish_reason=None, detail=""):
    counts, _ = learn_output.usage_counts(usage or {})
    diagnostic = ModelDecodeDiagnostic(category=category, field_path=field, recoverable=False,
                                       detail=detail,
                                       finish_reason=finish_reason[:80] if finish_reason is not None else None, **counts)
    return ModelResponseEnvelope(ok=False, diagnostic=diagnostic)


class LearningModelClient:
    """A single provider, no SDK retries, ambient credentials, cookies or redirects.

    Optional callbacks checkpoint the exact outbound request and the raw usage
    for the host. Neither callback is obtained from the model or its messages.
    """

    def __init__(self, row, *, before_send=None, received=None):
        from app.providers.factory import learning_key

        self.base_url, self.model, self.kind = endpoint(row), row.default_model, row.kind
        self.reasoning_hint = _reasoning_hint(row)
        key = learning_key(row)
        self.keyless = key is None
        headers = {}
        if self.kind == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        if key:
            if self.kind == "anthropic" and (row.extra or {}).get("auth_style") != "bearer":
                headers["x-api-key"] = key
            else:
                headers["authorization"] = "Bearer " + key
        self.headers = MappingProxyType(headers)
        self.before_send, self.received = before_send, received

    def with_receipts(self, before_send, received):
        """Bind one turn without mutating a shared injected client."""
        client = copy(self)

        async def check(body, url, headers):
            if self.before_send:
                await self.before_send(body, url, headers.copy())
            await before_send(body, url, headers)

        def record(status, usage):
            received(status, usage)
            if self.received:
                self.received(status, usage.copy())

        client.before_send, client.received = check, record
        return client

    async def invoke(self, spec: ModelCallSpec) -> ModelResponseEnvelope:
        from agentlab_harness.dispatch import RejectedJSON

        require(spec.destination_model == self.model and spec.endpoint_url == self.base_url
                and spec.keyless == self.keyless, "consent", _CONSENT)
        anthropic = self.kind == "anthropic"
        url = self.base_url + ("/v1/messages" if anthropic else "/chat/completions")
        payload = _request(spec, self.kind, reasoning_hint=self.reasoning_hint)
        expected = digest(payload)
        dispatched = False

        async def check(request):
            nonlocal dispatched
            try:
                body = learn_output.strict_json(request.content)
                matches = digest(body) == expected
            except (TypeError, ValueError, RecursionError) as exc:
                raise Refusal("consent", _CONSENT) from exc
            auth = {"authorization", "x-api-key", "api-key", "cookie", "proxy-authorization",
                    "openai-organization", "openai-project"}
            require(not dispatched and matches and request.method == "POST" and str(request.url) == url
                    and request.headers.get("host") == request.url.netloc.decode("ascii")
                    and not (self.keyless and auth.intersection(request.headers))
                    and all(request.headers.get_list(k) == ([self.headers[k]] if k in self.headers else [])
                            for k in auth), "consent", _CONSENT)
            if self.before_send:
                await self.before_send(body, url, request.headers)
            dispatched = True

        try:
            async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=spec.timeout_s,
                                          event_hooks={"request": [check]}) as client:
                response = await client.post(url, headers=self.headers, json=payload)
        except (httpx2.HTTPError, OSError, TimeoutError):
            # Nothing after the dispatch checkpoint can prove non-delivery.
            return _failed("uncertain_dispatch" if dispatched else "transport_error", "request")
        stop = None
        try:
            data = learn_output.strict_json(response.content)
        except RejectedJSON as exc:
            data = None
            usage, stop = _rejected_receipt(exc, anthropic)
        except (ValueError, TypeError, RecursionError):
            data, usage = None, {}
        else:
            usage = _raw_usage(data) if isinstance(data, dict) else {}
        if self.received:
            self.received(response.status_code, usage)
        if not isinstance(data, dict):
            # The model can repair its arguments only inside a valid HTTP envelope.
            counts, _ = learn_output.usage_counts(usage)
            if learn_output.truncated(stop) or (counts["output_tokens"] or 0) > spec.max_tokens:
                return _failed("budget_exhausted", "max_tokens", usage=usage, finish_reason=stop)
            category = "json_syntax" if 200 <= response.status_code < 300 else "transport_error"
            return _failed(category, "response", usage=usage, finish_reason=stop)
        if not 200 <= response.status_code < 300:
            from app.providers.factory import rejects_reasoning_hint_response

            error = data.get("error")
            if isinstance(error, dict) and learn_output.truncated(error.get("code")):
                return _failed("budget_exhausted", "max_tokens", usage=usage)
            if rejects_reasoning_hint_response(response.status_code, data, set(payload)):
                return _failed("transport_error", "thinking", usage=usage,
                               detail="网关不支持思考控制参数，请在模型接入配置中将 reasoning_hint 设为 none 或 enable_thinking。")
            param = error.get("param") if isinstance(error, dict) else None
            rejected = ("tools", "tool_choice", "parallel_tool_calls") if spec.mode in learn_output.NATIVE else (
                "response_format",)
            return _failed("transport_error", param if param in rejected else "http", usage=usage)
        if anthropic:
            from .learn_reextract import response_text

            text = response_text(data, True)
            data = dict(model=data.get("model"), choices=[dict(finish_reason=data.get("stop_reason"),
                                                              message=dict(role="assistant", content=text))])
        return learn_output.decode_response(spec, data, usage=usage)


class Binding:
    """Prepare each host-approved menu and account for each model attempt separately."""

    def __init__(self, turn):
        self.turn = turn
        self.output = dict(turn.usage["learning_output"])
        self.mode = learn_output.protocol(self.output["format"])
        self.stage = "proposal"
        self.contract = self.native = None
        self.client: ClientPort | None = None
        self.kind = None
        self.reasoning_hint = None
        self.closed = False

    def prepare(self, stage, prompt, tools=(), *, revision=None):
        """Only the host can select a stage and enumerate its permitted actions."""
        from . import learn_tasks

        self.stage = stage
        require(revision is None or (stage == "amend" and self.mode in learn_output.NATIVE),
                "consent", _CONSENT)
        if self.mode in learn_output.NATIVE:
            from .learn_native import Menu
            self.native = Menu(self.turn, stage, tools)
            if revision:
                self.native.focus(*revision)
            if revision or stage in ("independent", "inquiry"):
                return prompt
            prompt += "\n" + (learn_tasks._TOLERANT if not self.native.require_keys else "无问题时 question 为空串。")
            return prompt + ("\n每步只调用一个当前函数，不写正文。首次完整候选用 submit_proposal。"
                             "revise_* 仅传该函数列出的字段，禁止重发完整候选。"
                             + learn_tasks._NATIVE_FIELDS)
        if self.output["format"] != "json_schema":
            if stage in ("proposal", "amend"):
                return prompt + ('\nOutput raw JSON only. No explanation, no code fences. '
                                 'For a proposal start with {"name": and end with }.')
            return prompt
        self.contract = learn_output.schema(stage, tools, table_tags=tuple(self.turn.state["tables"]))
        if stage in ("inquiry", "independent"):
            return prompt
        return prompt + (
            "\n本轮采用原生 JSON Schema，传输层以指定结构为准。仅返回 action 对象。"
            "有可试算的解释就提交 action.proposal，不要求用户确认。仅材料不足以建立任何候选时用 action.question 和 action.issues。"
            "工具用 action 下的对应工具名，其值为参数。axes、types、basis 字典按 key 和 value 的对象数组传输，"
            "无项填 []。未指定日期类型用 business_date。条件仍按原子或 all、any、not 的结构传输。"
            "下方工具目录仅说明用途和参数。若示例或目录的格式不同，最终以本轮 JSON Schema 为准。"
        ) + learn_tasks._SCHEMA_LINKS

    async def resolve(self) -> ClientPort:
        row = await self.turn.check()
        require(self.client is None and row and not self.closed, "consent", _CONSENT)
        self.name, self.base_url, self.kind = row.default_model, endpoint(row), row.kind
        self.reasoning_hint = _reasoning_hint(row)
        self.url = self.base_url + ("/v1/messages" if row.kind == "anthropic" else "/chat/completions")
        if self.turn.client is None:
            client = LearningModelClient(row, before_send=self.dispatch, received=self.receive)
            self.keyless = client.keyless
            self.client = client
        else:
            # A caller-supplied port owns its credentials and transport. The host
            # still binds its request to the same consent, menu and reservation.
            self.client = self.turn.client
            self.keyless = row.kind == "openai_compatible" and not row.api_key
            if isinstance(self.client, LearningModelClient):
                require(self.client.kind == row.kind and self.client.keyless == self.keyless
                        and self.client.reasoning_hint == self.reasoning_hint, "consent", _CONSENT)
                self.client = self.client.with_receipts(self.dispatch, self.receive)
        return self.client

    def expected_wire_options(self) -> dict:
        from app.providers.factory import learning_options

        thinking = "auto" if self.reasoning_hint in (False, "none") else "off"
        return learning_options(self.kind, self.name, thinking, 0.0,
                                native_tools=self.mode in learn_output.NATIVE,
                                reasoning_hint=self.reasoning_hint)

    def verify(self, client):
        require(not self.closed and self.turn.binding is self and client is not None and client is self.client
                and self.output == self.turn.usage["learning_output"]
                and self.name == self.turn.usage["model"] and digest(self.base_url) == self.turn.usage["base"]
                and self.mode == learn_output.protocol(self.output["format"]), "consent", _CONSENT)

    async def dispatch(self, payload, url, headers):
        from app.providers.factory import _REASONING_HINT_KEYS

        item = self.turn.usage["models"][-1]
        expected_opts = self.expected_wire_options()
        sent_hints = {k: payload[k] for k in _REASONING_HINT_KEYS if k in payload}
        expected_hints = {k: expected_opts[k] for k in _REASONING_HINT_KEYS if k in expected_opts}
        require(self.turn.busy and item["status"] == "reserved" and item["dispatched"] is False
                and url == self.url and sent_hints == expected_hints, "consent", _CONSENT)
        if self.stage == "independent":
            from .learn_reextract import check_dispatch
            check_dispatch(self.turn, item, payload, url, headers)
        item.update(endpoint=digest(url), dispatched=None)
        try:
            await self.turn.persist()
            await self.turn.check()
            self.verify(self.client)
        except BaseException:
            item["dispatched"] = False
            raise
        item["dispatched"] = True

    def receive(self, status, usage):
        self.turn.usage["models"][-1].update(http_status=status, raw_usage=usage, returned=True)

    def diagnose(self, category, field, detail):
        """Attach a host-side parsing error to the original response and its usage."""
        diagnostic = self.turn.usage["models"][-1]["diagnostic"]
        return ModelDecodeDiagnostic.model_validate({
            **diagnostic, "category": category, "recoverable": True, "field_path": field, "detail": detail,
        }).wire()

    def specification(self, messages, item):
        wire = [_wire_message(m) for m in messages]
        stage = {"proposal": "propose", "independent": "reextract",
                 "inquiry": "select_evidence", "amend": "revise_rules"}[self.stage]
        scope = "full_proposal"
        tools = []
        if self.mode in learn_output.NATIVE:
            require(self.native and self.native.stage == self.stage, "model_protocol_missing", "缺少本步函数菜单。")
            tools = self.native.prepare(item, wire)
            scope = self.native.repair_scope
            if self.native.task:
                stage = "revise_rules" if self.native.task == "rules" else "revise_fields"
        elif self.mode == "json_schema":
            require(self.contract, "model_protocol_missing", "缺少本轮输出协议。")
            item["schema"] = digest(self.contract)
        thinking = "auto" if self.reasoning_hint in (False, "none") else "off"
        item.update(format=self.output["format"], stage=self.stage, mode=self.mode, repair_scope=scope)
        spec = ModelCallSpec(stage=stage, destination_model=self.name, endpoint_url=self.base_url,
                             keyless=self.keyless, mode=self.mode, policy=self.turn.policy,
                             messages=wire, tools=tools, tool_choice="required" if tools else "none",
                             output_schema=self.contract, repair_scope=scope, thinking=thinking)
        if not tools:
            require(len(_compact(wire)) + len(_compact(self.contract)) <= 42000,
                    "agent_incomplete", "材料和输出协议超过上下文预算，请缩小本次材料范围。")
        return spec

    async def invoke(self, client, messages, item):
        self.verify(client)
        spec = self.specification(messages, item)
        tracked = isinstance(client, LearningModelClient)
        if not tracked:
            # An opaque port can report success but cannot attest to an HTTP
            # status. Charge its call conservatively and never invent a receipt.
            await self.dispatch(_request(spec, (await self.turn.check()).kind, reasoning_hint=self.reasoning_hint),
                                self.url, {})
        result = await client.invoke(spec)
        self.verify(client)
        require(isinstance(result, ModelResponseEnvelope), "consent", _CONSENT)
        diagnostic = result.diagnostic
        truncated = learn_output.truncated(diagnostic.finish_reason)
        item.update(diagnostic=diagnostic.wire(), input_tokens=diagnostic.input_tokens,
                    output_tokens=diagnostic.output_tokens, model_match=result.model_id == self.name,
                    truncated=truncated)
        if diagnostic.category == "uncertain_dispatch":
            raise Refusal("outcome_unknown", "模型请求状态未明，请先核对操作记录。", status=409,
                          diagnostic=diagnostic.wire())
        if item["dispatched"] is not True:
            # The HTTP client may fail before its request hook runs. Preserve
            # that diagnostic without fabricating a dispatch or attempting repair.
            if not result.ok and not diagnostic.recoverable:
                self.reject(result, item)
            raise Refusal("consent", _CONSENT, diagnostic=diagnostic.wire())
        item["returned"] = True
        if truncated or (diagnostic.output_tokens or 0) > spec.max_tokens:
            diagnostic = diagnostic.model_copy(update=dict(category="budget_exhausted", recoverable=False,
                                                             field_path="max_tokens", detail="模型回复超限或被截断。"))
            self.reject(result.model_copy(update=dict(ok=False, diagnostic=diagnostic)), item)
        require(item["model_match"] or (not result.ok and not result.model_id), "consent", _CONSENT)
        if not tracked and (result.ok or diagnostic.recoverable):
            # Parsed objects from injected clients must also be safe to serialize
            # in a replay, including when the client asks the host for a repair.
            try:
                _compact([result.arguments, result.reasoning_payload])
            except (ValueError, TypeError, RecursionError) as exc:
                diagnostic = diagnostic.model_copy(update=dict(category="json_syntax", field_path="arguments",
                                                                 recoverable=True, detail="仅允许有限 JSON 数值。"))
                invalid = result.model_copy(update=dict(ok=False, diagnostic=diagnostic, arguments=None,
                                                        reasoning_payload=None))
                self.reject(invalid, item, cause=exc)
        if not result.ok:
            self.reject(result, item)
        if self.native and not tracked:
            # Injected ports may supply already parsed arguments. Recheck
            # the exact scoped menu before merging a patch into the draft.
            menu = {t["function"]["name"]: t["function"]["parameters"] for t in spec.tools}
            require(result.tool_name in menu and result.tool_call_id, "consent", _CONSENT)
            if issue := learn_output.schema_problem(menu[result.tool_name], result.arguments):
                category, field, reason = issue
                diagnostic = diagnostic.model_copy(update=dict(category=category, recoverable=True,
                                                                 field_path=field, detail=reason,
                                                                 tool_name=result.tool_name))
                self.reject(result.model_copy(update=dict(ok=False, diagnostic=diagnostic)), item)
        try:
            if self.native:
                obj = self.native.adapt(result, item)
                text = _compact(obj)
            elif self.contract:
                raw = result.raw_text or _compact(result.arguments)
                text = _compact(learn_output.decode(raw, self.contract, self.stage))
                item["format_status"] = "schema_checked"
            else:
                text = result.raw_text or _compact(result.arguments)
                item["format_status"] = "object_checked" if self.mode == "json_object" else "prompt_checked"
        except (KeyError, ValueError, TypeError, Refusal) as exc:
            invalid_json = isinstance(exc, Refusal) and exc.code == "model_json_invalid"
            diagnostic = diagnostic.model_copy(update=dict(
                category="json_syntax" if invalid_json else "schema_validation", recoverable=True,
                field_path="arguments", detail="请返回有效 JSON 对象。" if invalid_json else "请核对映射键及参数结构。",
            ))
            self.reject(result.model_copy(update=dict(ok=False, diagnostic=diagnostic)), item, cause=exc)
        return self.message(result, text, item)

    def message(self, result, text, item):
        from langchain_core.messages import AIMessage

        extra = {"repeated": item.get("repeated", False)}
        if self.turn.policy.replay_reasoning_verbatim and result.reasoning_payload is not None:
            extra["reasoning_payload"] = result.reasoning_payload
        calls = []
        if (self.native and self.stage != "independent" and result.tool_name in item["menu"]
                and result.tool_call_id and result.arguments is not None):
            calls = [dict(id=result.tool_call_id, name=result.tool_name, args=result.arguments)]
        return AIMessage(content=text, additional_kwargs=extra, tool_calls=calls,
                         response_metadata={"usage": {"input_tokens": item["input_tokens"],
                                                       "output_tokens": item["output_tokens"]}})

    def reject(self, result, item, *, cause=None):
        from agentlab_harness.dispatch import Repair

        d = result.diagnostic
        item["diagnostic"] = d.wire()
        code = "model_json_invalid" if d.category == "json_syntax" else "model_protocol_invalid"
        item["format_status"] = code
        if d.recoverable:
            feedback = f"{d.category} {d.field_path or '$'} {d.detail}。请按本步协议修正该字段并重新提交。"
            response = self.message(result, "", item)
            if d.category == "json_syntax":
                response.response_metadata["invalid_json"] = digest(result.raw_text)
            raise Repair(feedback[:self.turn.policy.max_repair_feedback_chars], diagnostic=d.wire(),
                         response=response) from cause
        if d.field_path == "thinking":
            code, item["format_status"] = "model_format_rejected", "reasoning_hint_rejected"
        elif d.field_path in ("tools", "tool_choice", "parallel_tool_calls", "response_format"):
            code, item["format_status"] = "model_format_rejected", "format_rejected"
        elif d.field_path == "message.refusal":
            code, item["format_status"] = "model_output_refused", "refused"
        elif d.category == "budget_exhausted":
            code = "model_budget"
        elif d.field_path == "model":
            code = "consent"
        elif d.category == "transport_error":
            code, item["format_status"] = "model_error", "http_error"
        else:
            item["format_status"] = "invalid_envelope"
        raise Refusal(code, d.detail or "模型未返回可采用的完整结果。", diagnostic=d.wire()) from cause

    def close(self):
        self.closed = True
        self.client = None
