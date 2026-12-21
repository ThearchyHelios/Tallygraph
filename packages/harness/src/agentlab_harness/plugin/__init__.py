"""11. `plugin` — 可扩展自定义工具与生命周期 Hook 注册中心。

让外部项目能够像扩展插件一样向 AgentLab Harness 注册业务函数、外部 HTTP API 工具与生命周期中间件，
并天然复用 Harness 的权限门禁（`allow/ask/deny`）、事件总线与内容寻址证据台账：
- `ToolRegistry` / `@tool_registry.tool(...)` : 注册同步/异步 Python 函数或声明式 HTTP API 工具；
- `HookRegistry` / `@hook_registry.on(...)`   : 注册 `before_turn` / `after_turn` / `before_tool` / `after_tool` / `on_diagnostic` / `on_seal` / `on_solidify` 钩子。
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import inspect
import json
from typing import Any, Callable, Literal, get_type_hints

import httpx
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, create_model

from agentlab_harness.permission import PermissionDeniedError

HookEventName = Literal[
    "before_turn",
    "after_turn",
    "before_tool",
    "after_tool",
    "on_diagnostic",
    "on_permission",
    "on_seal",
    "on_solidify",
]

VALID_HOOK_EVENTS: frozenset[str] = frozenset(
    {
        "before_turn",
        "after_turn",
        "before_tool",
        "after_tool",
        "on_diagnostic",
        "on_permission",
        "on_seal",
        "on_solidify",
    }
)


@dataclass
class RegisteredTool:
    name: str
    description: str
    func: Callable[..., Any]
    category: str = "custom_tool"
    args_schema: type[BaseModel] | None = None
    source: Literal["custom", "http", "plugin"] = "custom"
    record_evidence: bool = False
    accepts_context: bool = False
    context_param: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def json_schema(self) -> dict[str, Any]:
        if self.args_schema is not None:
            return self.args_schema.model_json_schema()
        return {"type": "object", "properties": {}}

    def to_descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "source": self.source,
            "record_evidence": self.record_evidence,
            "parameters": self.json_schema(),
            "metadata": dict(self.metadata),
        }


def _infer_args_schema(
    fn: Callable[..., Any],
    tool_name: str,
) -> tuple[type[BaseModel], str | None]:
    """从 Python 函数签名自动构造 Pydantic 参数模型，自动剥离 `ctx` / `context` 上下文注入形参。"""
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:  # noqa: BLE001
        hints = {}

    fields: dict[str, Any] = {}
    ctx_param: str | None = None
    for pname, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if pname in ("ctx", "harness_ctx") and ctx_param is None:
            ctx_param = pname
            continue
        ann = hints.get(pname, Any)
        if param.default is inspect.Parameter.empty:
            fields[pname] = (ann, Field(...))
        else:
            fields[pname] = (ann, Field(default=param.default))

    model_name = "".join(part.capitalize() for part in tool_name.replace("-", "_").split("_")) + "Args"
    model = create_model(model_name, **fields)
    return model, ctx_param


class ToolRegistry:
    """支持全局与实例级隔离的自定义工具注册中心。"""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        func: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
        category: str = "custom_tool",
        args_schema: type[BaseModel] | None = None,
        record_evidence: bool = False,
        source: Literal["custom", "http", "plugin"] = "custom",
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        """注册 Python 同步/异步函数为受权限与总线管控的 Harness 工具（支持装饰器与直接调用）。"""

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            t_name = (name or fn.__name__).strip()
            if not t_name:
                raise ValueError("自定义工具名称不能为空")
            t_desc = (description or inspect.getdoc(fn) or f"Custom tool `{t_name}`").strip()
            inferred_schema, ctx_param = _infer_args_schema(fn, t_name)
            final_schema = args_schema or inferred_schema
            self._tools[t_name] = RegisteredTool(
                name=t_name,
                description=t_desc,
                func=fn,
                category=category,
                args_schema=final_schema,
                source=source,
                record_evidence=record_evidence,
                accepts_context=ctx_param is not None,
                context_param=ctx_param,
                metadata=dict(metadata or {}),
            )
            return fn

        if func is not None:
            return _decorator(func)
        return _decorator

    tool = register

    def register_http_tool(
        self,
        name: str,
        url: str,
        *,
        method: str = "GET",
        description: str = "",
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
        timeout_s: int = 15,
        category: str = "external_http",
        record_evidence: bool = False,
    ) -> RegisteredTool:
        """声明式注册外部 HTTP API 工具（默认走 SSRF 安全守卫与权限审批门禁）。"""
        clean_method = method.upper().strip()
        if clean_method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise ValueError(f"不支持的 HTTP 方法：{method}")

        class HttpToolArgs(BaseModel):
            params: dict[str, Any] | None = Field(default=None, description="可选 URL 查询参数")
            body: dict[str, Any] | None = Field(default=None, description="可选 JSON 请求体")
            path_params: dict[str, str] | None = Field(default=None, description="可选 URL 模板占位符替换，如 {id}")

        async def _call_http(
            params: dict[str, Any] | None = None,
            body: dict[str, Any] | None = None,
            path_params: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            from urllib.parse import quote, urlparse

            target_url = url
            if path_params:
                for k, v in path_params.items():
                    target_url = target_url.replace("{" + str(k) + "}", quote(str(v), safe=""))
            str_params = {str(k): str(v) for k, v in (params or {}).items()} if params else None

            if not allow_private:
                try:
                    from app.tools.net import safe_request

                    return await safe_request(
                        clean_method,
                        target_url,
                        headers=dict(headers or {}),
                        params=str_params,
                        json_body=body,
                        timeout=timeout_s,
                    )
                except ImportError:
                    pass

            pins: dict[str, str] = {}
            try:
                from app.tools.net import _pinned_transport, resolve_safe_url

                safe_url, pinned_ip = await resolve_safe_url(target_url, allow_intranet=allow_private)
                host = (urlparse(safe_url).hostname or "").split("%", 1)[0].strip().lower()
                if host and pinned_ip:
                    pins[host] = pinned_ip
                transport = _pinned_transport(pins)
            except ImportError:
                from agentlab_harness._io import pinned_transport_standalone, resolve_safe_url_standalone

                safe_url, pinned_ip = await asyncio.to_thread(
                    resolve_safe_url_standalone, target_url, allow_private=allow_private
                )
                host = (urlparse(safe_url).hostname or "").split("%", 1)[0].strip().lower()
                if host and pinned_ip:
                    pins[host] = pinned_ip
                transport = pinned_transport_standalone(pins)

            max_bytes = 64_000
            async with httpx.AsyncClient(
                timeout=timeout_s,
                transport=transport,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream(
                    clean_method,
                    safe_url,
                    headers=dict(headers or {}),
                    params=str_params,
                    json=body,
                ) as resp:
                    chunks: list[bytes] = []
                    total = 0
                    truncated = False
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        rem = max_bytes - total
                        if len(chunk) > rem:
                            if rem > 0:
                                chunks.append(chunk[:rem])
                            truncated = True
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                    if len(text) > 32_000:
                        text = text[:32_000]
                        truncated = True
                    return {
                        "status": resp.status_code,
                        "url": str(resp.url),
                        "headers": dict(resp.headers),
                        "body": text,
                        "truncated": truncated,
                    }

        self.register(
            _call_http,
            name=name,
            description=description or f"HTTP {clean_method} {url}",
            category=category,
            args_schema=HttpToolArgs,
            record_evidence=record_evidence,
            source="http",
            metadata={"method": clean_method, "url": url, "allow_private": allow_private},
        )
        return self._tools[name]

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> RegisteredTool | None:
        return self._tools.get(name)

    def list_tools(self) -> list[RegisteredTool]:
        return list(self._tools.values())

    def clear(self) -> None:
        self._tools.clear()

    def to_langchain_tools(self, ctx: Any) -> list[BaseTool]:
        """将注册表中的工具编译为受 Harness 权限与证据台账保护的 LangChain `StructuredTool`。"""
        compiled: list[BaseTool] = []
        for rt in self._tools.values():
            compiled.append(self._compile_one(rt, ctx))
        return compiled

    @staticmethod
    def _compile_one(rt: RegisteredTool, ctx: Any) -> BaseTool:
        async def _runner(**kwargs: Any) -> str:
            await ctx.permissions.check_or_ask(
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                category=rt.category,
                tool_name=rt.name,
                summary=f"调用自定义工具 `{rt.name}`",
                arguments=dict(kwargs),
                mode=ctx.mode,
                config=ctx.config,
                always_allowed=ctx.always_allowed,
                interactive_wait=ctx.interactive_permissions,
            )

            call_kwargs = dict(kwargs)
            if rt.accepts_context and rt.context_param:
                call_kwargs[rt.context_param] = ctx

            if inspect.iscoroutinefunction(rt.func):
                raw_out = await rt.func(**call_kwargs)
            else:
                maybe = await asyncio.to_thread(rt.func, **call_kwargs)
                raw_out = await maybe if inspect.isawaitable(maybe) else maybe

            if rt.record_evidence:
                from app.core.artifact_store import put_json

                alias = ctx.next_tool_alias()
                art_payload = {
                    "alias": alias,
                    "tool": rt.name,
                    "arguments": kwargs,
                    "output": raw_out,
                }
                art_id = await put_json(
                    art_payload,
                    kind="tool_output",
                    run_id=ctx.run_id,
                    node_id="agent1",
                    meta={"alias": alias, "tool": rt.name},
                )
                entry = {
                    "kind": "tool",
                    "alias": alias,
                    "tool": rt.name,
                    "node_id": "agent1",
                    "exec": len(ctx.evidence_catalog) + 1,
                    "artifact": art_id,
                }
                ctx.evidence_catalog[alias] = entry
                ctx.bus.publish(
                    "evidence.recorded",
                    session_id=ctx.session_id,
                    turn_id=ctx.turn_id,
                    run_id=ctx.run_id,
                    data={"alias": alias, "entry": entry},
                )

            if isinstance(raw_out, str):
                return raw_out
            return json.dumps(raw_out, ensure_ascii=False, default=str)

        return StructuredTool(
            name=rt.name,
            description=rt.description,
            args_schema=rt.args_schema,  # type: ignore[arg-type]
            coroutine=_runner,
        )


class HookRegistry:
    """生命周期中间件 Hook 注册中心（支持同步/异步回调与载荷变换）。"""

    def __init__(self) -> None:
        self._hooks: dict[str, list[Callable[..., Any]]] = defaultdict(list)

    def on(self, event: str, fn: Callable[..., Any] | None = None) -> Any:
        if event not in VALID_HOOK_EVENTS:
            raise ValueError(f"未知 Hook 事件 `{event}`，支持：{', '.join(sorted(VALID_HOOK_EVENTS))}")

        def _decorator(callback: Callable[..., Any]) -> Callable[..., Any]:
            if callback not in self._hooks[event]:
                self._hooks[event].append(callback)
            return callback

        if fn is not None:
            return _decorator(fn)
        return _decorator

    register = on

    def off(self, event: str, fn: Callable[..., Any]) -> None:
        items = self._hooks.get(event)
        if items and fn in items:
            items.remove(fn)

    def clear(self) -> None:
        self._hooks.clear()

    def list_hooks(self) -> dict[str, int]:
        return {k: len(v) for k, v in self._hooks.items() if v}

    async def emit(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        """依次执行对应事件的所有 Hook；若回调返回 dict，则合并更新 payload；PermissionDeniedError 原样向上抛出。"""
        current = dict(payload)
        callbacks = list(self._hooks.get(event, ()))
        for cb in callbacks:
            try:
                if inspect.iscoroutinefunction(cb):
                    res = await cb(current)
                else:
                    res = cb(current)
                    if inspect.isawaitable(res):
                        res = await res
                if isinstance(res, dict):
                    current.update(res)
            except PermissionDeniedError:
                raise
            except Exception:  # noqa: BLE001
                # 非权限类观察钩子报错不中断主链路
                continue
        return current


async def emit_hooks(
    event: str,
    payload: dict[str, Any],
    *,
    local_hooks: HookRegistry | None = None,
) -> dict[str, Any]:
    """先执行全局 Hook，再执行实例级 Hook。"""
    out = await hook_registry.emit(event, payload)
    if local_hooks is not None and local_hooks is not hook_registry:
        out = await local_hooks.emit(event, out)
    return out


#: 全局单例自定义工具与 Hook 注册中心
tool_registry = ToolRegistry()
hook_registry = HookRegistry()
