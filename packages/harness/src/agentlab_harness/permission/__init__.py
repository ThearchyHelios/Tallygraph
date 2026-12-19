"""3. `permission` — 统一 `allow / ask / deny` 权限策略与跨端审批门禁（对标 OpenCode `permission/`）。

支持两类运行期门禁模式：
- 交互式流等待（TUI / Web SSE / 长连接 SDK）：发出 `permission.asked` 事件，协程挂起等待 `reply()`（`once | always | reject`）；
- 无头非阻塞（CI / 单次 HTTP 调用）：可配置 `unattended="reject"`（安全阻断并告知模型）或 `unattended="pause"`（持久化挂起请求）。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatch
import re
import uuid
from typing import Any, Literal

from agentlab_harness.bus import HarnessBus, harness_bus
from agentlab_harness.config import HarnessConfig, PermissionAction

PermissionDecision = Literal["once", "always", "reject"]

_SQL_WRITE_VERB_RE = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|MERGE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|ATTACH|DETACH|VACUUM)\b",
    re.IGNORECASE,
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def classify_sql_effect(sql: str) -> Literal["read", "write"]:
    stripped = re.sub(r"/\*.*?\*/", " ", str(sql or ""), flags=re.DOTALL)
    stripped = re.sub(r"--[^\n]*", " ", stripped).strip()
    if _SQL_WRITE_VERB_RE.match(stripped):
        return "write"
    return "read"


class PermissionDeniedError(RuntimeError):
    def __init__(self, category: str, tool_name: str, reason: str) -> None:
        super().__init__(reason)
        self.category = category
        self.tool_name = tool_name
        self.reason = reason


@dataclass
class PermissionRequest:
    id: str
    session_id: str
    turn_id: str | None
    category: str
    tool_name: str
    summary: str
    arguments: dict[str, Any] = field(default_factory=dict)
    status: Literal["pending", "approved_once", "approved_always", "rejected"] = "pending"
    created_at: str = field(default_factory=_utc_iso)
    resolved_at: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PermissionBroker:
    """跨端权限评估与交互式门禁协调器（支持精确键、通配符模式、跨会话隔离与有界历史缓存）。"""

    _MAX_HISTORY = 500

    def __init__(self, bus: HarnessBus | None = None) -> None:
        self._bus = bus or harness_bus
        self._pending: OrderedDict[str, PermissionRequest] = OrderedDict()
        self._waiters: dict[str, asyncio.Future[tuple[PermissionDecision, str]]] = {}

    def _prune_resolved(self) -> None:
        """避免长驻守护进程下已决议的权限请求无限累积。"""
        if len(self._pending) <= self._MAX_HISTORY:
            return
        for rid in list(self._pending.keys()):
            if len(self._pending) <= self._MAX_HISTORY:
                break
            req = self._pending[rid]
            if req.status != "pending" and rid not in self._waiters:
                self._pending.pop(rid, None)

    def evaluate(
        self,
        *,
        category: str,
        tool_name: str,
        mode: str,
        config: HarnessConfig,
        always_allowed: set[str] | None = None,
    ) -> PermissionAction:
        # `governed` 受管出具模式下禁止任何外部写数据库操作直接免审放行
        if mode == "governed" and category == "datasource_write":
            configured = config.policy_for(category, default="deny")
            return "deny" if configured == "deny" else "ask"

        key = f"{category}:{tool_name}"
        # 显式 deny 策略具有最高优先级，禁止被 always_allowed（含通配符）绕过
        perms = config.permissions or {}
        resolved_cfg: PermissionAction | None = None
        for exact in (f"tool:{tool_name}", key, category):
            val = perms.get(exact)
            if val in ("allow", "ask", "deny"):
                resolved_cfg = val  # type: ignore[assignment]
                break
        if resolved_cfg is None:
            for pat, val in perms.items():
                if val in ("allow", "ask", "deny") and "*" in pat:
                    if fnmatch(key, pat) or fnmatch(f"tool:{tool_name}", pat) or fnmatch(category, pat):
                        resolved_cfg = val  # type: ignore[assignment]
                        break
        if resolved_cfg == "deny":
            return "deny"

        if always_allowed and (
            key in always_allowed
            or category in always_allowed
            or f"tool:{tool_name}" in always_allowed
            or any(fnmatch(key, pat) or fnmatch(tool_name, pat) for pat in always_allowed if "*" in pat)
        ):
            return "allow"

        if resolved_cfg is not None:
            return resolved_cfg
        return config.policy_for(category, default="ask")

    def list_pending(self, session_id: str | None = None) -> list[dict[str, Any]]:
        items = [
            req.to_dict()
            for req in self._pending.values()
            if req.status == "pending" and (session_id is None or req.session_id == session_id)
        ]
        return sorted(items, key=lambda r: r["created_at"])

    def list_all(self, session_id: str | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
        items = [
            req.to_dict()
            for req in self._pending.values()
            if session_id is None or req.session_id == session_id
        ]
        items.sort(key=lambda r: r["created_at"], reverse=True)
        return items[:limit]

    async def check_or_ask(
        self,
        *,
        session_id: str,
        turn_id: str | None,
        category: str,
        tool_name: str,
        summary: str,
        arguments: dict[str, Any],
        mode: str,
        config: HarnessConfig,
        always_allowed: set[str],
        interactive_wait: bool = False,
        timeout_s: float = 180.0,
    ) -> None:
        policy = self.evaluate(
            category=category,
            tool_name=tool_name,
            mode=mode,
            config=config,
            always_allowed=always_allowed,
        )
        if policy == "allow":
            return
        if policy == "deny":
            raise PermissionDeniedError(
                category,
                tool_name,
                f"权限策略已禁止操作 `{tool_name}`（类别 `{category}` = deny）。",
            )

        # policy == "ask"
        req = PermissionRequest(
            id=f"perm_{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            turn_id=turn_id,
            category=category,
            tool_name=tool_name,
            summary=summary,
            arguments=arguments,
        )
        self._pending[req.id] = req
        self._prune_resolved()
        self._bus.publish(
            "permission.asked",
            session_id=session_id,
            turn_id=turn_id,
            data={"request": req.to_dict()},
        )
        await self._emit_permission_hook("asked", req)

        if not interactive_wait:
            req.status = "rejected"
            req.resolved_at = _utc_iso()
            req.note = "当前为非交互无头调用，需要人工确认的操作默认安全拦截"
            self._bus.publish(
                "permission.replied",
                session_id=session_id,
                turn_id=turn_id,
                data={"request": req.to_dict(), "decision": "reject"},
            )
            await self._emit_permission_hook("replied", req, decision="reject")
            raise PermissionDeniedError(
                category,
                tool_name,
                f"操作 `{tool_name}`（{summary}）需要人工审批（`{category}` = ask）。"
                f"请在交互会话中授权，或在配置中显式允许。",
            )

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[PermissionDecision, str]] = loop.create_future()
        self._waiters[req.id] = fut
        try:
            decision, note = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            req.status = "rejected"
            req.resolved_at = _utc_iso()
            req.note = "等待人工确认超时"
            self._bus.publish(
                "permission.replied",
                session_id=session_id,
                turn_id=turn_id,
                data={"request": req.to_dict(), "decision": "reject"},
            )
            raise PermissionDeniedError(category, tool_name, f"操作 `{tool_name}` 审批等待超时。") from exc
        finally:
            self._waiters.pop(req.id, None)

        if decision == "always":
            always_allowed.add(f"{category}:{tool_name}")
            await self._emit_permission_hook("replied", req, decision=decision, note=note)
            return
        if decision == "once":
            await self._emit_permission_hook("replied", req, decision=decision, note=note)
            return
        await self._emit_permission_hook("replied", req, decision=decision, note=note)
        raise PermissionDeniedError(
            category,
            tool_name,
            f"用户拒绝了操作 `{tool_name}`" + (f"（理由：{note}）" if note else "。"),
        )

    async def _emit_permission_hook(
        self,
        phase: str,
        req: PermissionRequest,
        *,
        decision: str | None = None,
        note: str = "",
    ) -> None:
        try:
            from agentlab_harness.plugin import emit_hooks

            await emit_hooks(
                "on_permission",
                {
                    "phase": phase,
                    "session_id": req.session_id,
                    "turn_id": req.turn_id,
                    "request": req.to_dict(),
                    "decision": decision,
                    "note": note,
                },
            )
        except Exception:  # noqa: BLE001
            pass

    def reply(
        self,
        request_id: str,
        decision: PermissionDecision,
        *,
        note: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        req = self._pending.get(request_id)
        if req is None or (session_id is not None and req.session_id != session_id):
            raise KeyError(f"权限请求 `{request_id}` 不存在")
        if decision == "once":
            req.status = "approved_once"
        elif decision == "always":
            req.status = "approved_always"
        else:
            req.status = "rejected"
        req.resolved_at = _utc_iso()
        req.note = note

        fut = self._waiters.get(request_id)
        if fut is not None and not fut.done():
            fut.get_loop().call_soon_threadsafe(fut.set_result, (decision, note))

        self._bus.publish(
            "permission.replied",
            session_id=req.session_id,
            turn_id=req.turn_id,
            data={"request": req.to_dict(), "decision": decision, "note": note},
        )
        self._prune_resolved()
        return req.to_dict()


#: 全局权限协调器
permission_broker = PermissionBroker()
