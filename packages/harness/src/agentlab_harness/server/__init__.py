"""9a. `server` — Headless Harness Daemon API（REST + SSE）与 MCP 协议扩展（对标 OpenCode `server/`）。

暴露统一的 `/api/harness` 端点供 CLI、TUI、Python/TS SDK 与 Web 工作台同构调用：
- `GET  /api/harness/status`                         : 运行时能力、模式、子 Agent、工作区配置与待决审批清单
- `POST /api/harness/workspace/init | sync | export` : 工作区 `agentlab.json` 与 `.agentlab/` 双向同步
- `POST /api/harness/sessions`                       : 新建会话（`explore | governed | architect`）
- `GET  /api/harness/sessions` / `GET /{id}`         : 列出与查看会话完整轨迹及证据台账
- `PATCH /api/harness/sessions/{id}`                 : 切换模式、更新权限或模型
- `POST /api/harness/sessions/{id}/fork`             : 分叉会话（继承全部已封存证据）
- `POST /api/harness/sessions/{id}/turns`            : 发起一轮执行（支持同步返回或 `stream=true` 实时 SSE 事件流）
- `GET  /api/harness/sessions/{id}/events`           : 订阅会话历史回放与实时 SSE 事件流
- `GET  /api/harness/sessions/{id}/evidence`         : 查看证据台账或下钻单个编号（`Q1` / `A1` / `M1`）快照明细
- `POST /api/harness/sessions/{id}/permissions/{rid}`: 审批回复（`once | always | reject`）
- `POST /api/harness/sessions/{id}/subagents/{name}` : 触发 `@blind-recompute` / `@adversary` / `@cataloger`
- `POST /api/harness/sessions/{id}/solidify`         : 一键固化为带口径卡与三档出具契约的 DAG 工作流
- `GET  /api/harness/sessions/{id}/verify`           : SHA-256 事件清单与内容寻址工件防篡改核验
- `GET  /api/harness/sessions/{id}/bundle.html`      : 导出离线零依赖浏览器自核验报告
- `GET  /api/harness/sessions/{id}/proof.json`       : 导出密码学 JSON 证据包
- `POST /api/harness/diagnostics/sql` & `/draft`     : 独立认知 LSP 诊断接口（供外部 Agent 静态查 SQL / 核验正文引用）
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from agentlab_harness import __version__
from agentlab_harness.agent import AGENT_PROFILES, SUBAGENT_PROFILES
from agentlab_harness.bus import harness_bus
from agentlab_harness.config import (
    HarnessMode,
    export_workspace_from_db,
    init_workspace,
    load_config,
    sync_workspace_to_db,
)
from agentlab_harness.decision import (
    DecisionExecutionRequest,
    DecisionOutcomeRequest,
    DecisionRequest,
    DecisionTriggerSpec,
    PolicyReplayRequest,
    get_active_decision_engine,
)
from agentlab_harness.diagnostics import (
    diagnose_response,
    diagnose_sql,
    prove_caliber_equivalence,
)
from agentlab_harness.permission import PermissionDecision, PermissionDeniedError, permission_broker
from agentlab_harness.runtime import get_active_webhook_manager
from agentlab_harness.session import get_active_session_manager, session_manager
from agentlab_harness.snapshot import (
    build_cryptographic_proof,
    build_offline_html_bundle,
    verify_run_integrity,
)
from agentlab_harness.tool import (
    HarnessToolContext,
    execute_and_record_query,
    list_tool_descriptors,
)

router = APIRouter(prefix="/api/harness", tags=["harness"])


def _sm() -> Any:
    return get_active_session_manager()


def _bus() -> Any:
    return _sm().bus


def _perms() -> Any:
    return _sm().permissions


def _webhooks() -> Any:
    return get_active_webhook_manager()


def _decisions() -> Any:
    return get_active_decision_engine()


def _assert_decision_owner(rec: dict[str, Any]) -> None:
    owner, is_restr, _ = _current_owner()
    if is_restr and (not owner or rec.get("owner") != owner):
        raise HTTPException(status_code=403, detail="没有权限访问其他账号或密钥的决策记录")


async def _find_assigned_decision_task_id(decision_id: str) -> str | None:
    """若当前普通审批人（user 角色）对本笔决策存在已派发待办，返回该 task_id；否则返回 None。"""
    from app.api import deps
    from app.db.base import SessionLocal
    from app.db.models import Task, TaskAssignment

    principal = deps.current_principal()
    async with SessionLocal() as db:
        tasks = list(
            (
                await db.execute(
                    select(Task).where(Task.correlation_key.like(f"decision:{decision_id}:%")).order_by(Task.created_at.desc())
                )
            ).scalars()
        )
        for t in tasks:
            assigns = list(
                (await db.execute(select(TaskAssignment).where(TaskAssignment.task_id == t.id))).scalars()
            )
            for a in assigns:
                if getattr(a, "status", "pending") == "withdrawn":
                    continue
                if a.principal_kind == "anyone" and principal.at_least("builder"):
                    return t.id
                if a.principal_kind == "user" and principal.username and a.principal == principal.username:
                    return t.id
                if a.principal_kind == "group" and a.principal in (principal.groups or ()):
                    return t.id
    return None


async def _allowed_source_ids(db: Any) -> set[str] | None:
    """受限访问密钥/普通用户返回已授权数据源 ID 集合；未受限搭建者/管理员返回 None（不限）。"""
    from app.api import deps
    from app.data.semantic_metrics import authorized_metric_source_ids

    _, is_restr, _ = _current_owner()
    if not is_restr:
        return None
    return await authorized_metric_source_ids(db, deps.current_principal())


_PERM_RANK = {"deny": 0, "ask": 1, "allow": 2}


def _current_owner() -> tuple[str | None, bool, bool]:
    """返回 `(owner_username, is_restricted, is_true_admin)`；无主平台依赖时回退为本地管理员模式。"""
    try:
        from app.api import deps
    except ImportError:
        return None, False, True

    p = deps.current_principal()
    owner = p.username or getattr(p, "user_id", None) or None
    is_restr = bool(deps.restricted())
    is_admin = (p.mode == "off") or (p.at_least("admin") and p.via != "key")
    return owner, is_restr, is_admin


def _assert_session_owner(rec: dict[str, Any]) -> None:
    owner, is_restr, _ = _current_owner()
    if is_restr and (not owner or rec.get("owner") != owner):
        raise HTTPException(status_code=403, detail="没有权限访问其他账号或密钥的 Harness 会话")


async def _sanitize_http_session_overrides(
    *,
    model: dict[str, Any] | None,
    permissions: dict[str, str] | None,
    workspace_dir: str | None = None,
    base_permissions: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, str] | None, str | None]:
    """拦截通过 HTTP 会话接口注入 api_key_env、自定义 SSRF base_url、越权抬升权限或任意 workspace_dir。"""
    _, is_restr, is_admin = _current_owner()
    if workspace_dir and not is_admin:
        raise HTTPException(status_code=403, detail="仅管理员可在本地通过接口指定工作区目录")

    clean_model: dict[str, Any] | None = None
    if isinstance(model, dict):
        if model.get("api_key_env"):
            raise HTTPException(status_code=403, detail="不允许通过 HTTP 会话接口读取服务端环境变量 api_key_env")
        if any(model.get(k) for k in ("base_url", "api_key", "headers")) and not is_admin:
            raise HTTPException(status_code=403, detail="仅管理员可自定义外部模型连接地址或凭据")
        if model.get("base_url"):
            from app.api import deps
            from app.tools.net import UnsafeUrlError, assert_safe_url

            if deps.current_principal().mode != "off":
                try:
                    await assert_safe_url(str(model["base_url"]), allow_intranet=False)
                except (UnsafeUrlError, ValueError) as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
        allowed_keys = ("provider", "kind", "model", "temperature", "max_tokens", "base_url", "api_key", "headers")
        clean_model = {k: model[k] for k in allowed_keys if k in model and model[k] is not None}

    clean_perms: dict[str, str] | None = None
    if isinstance(permissions, dict):
        from fnmatch import fnmatch

        baseline = base_permissions if base_permissions is not None else load_config()[0].permissions
        clean_perms = {}
        for k, v in permissions.items():
            if v not in ("allow", "ask", "deny"):
                continue
            base_v = baseline.get(k)
            if base_v is None:
                matched_vals = [
                    bv for pat, bv in baseline.items()
                    if "*" in pat and bv in ("allow", "ask", "deny") and (fnmatch(k, pat) or fnmatch(pat, k))
                ]
                if "deny" in matched_vals:
                    base_v = "deny"
                elif matched_vals:
                    base_v = matched_vals[0]
                else:
                    base_v = "ask"
            if base_v == "deny" and v != "deny":
                raise HTTPException(status_code=403, detail=f"工作区策略已禁止 `{k}`（deny），无法通过会话接口放宽")
            if is_restr and _PERM_RANK[v] > _PERM_RANK.get(base_v, 1):
                raise HTTPException(status_code=403, detail=f"受限账号或访问密钥不允许放宽权限策略 `{k}`")
            clean_perms[k] = v

    return clean_model, clean_perms, (workspace_dir if is_admin else None)


async def _ensure_run_readable(run_id: str, *, forbid_raw_proof_for_restricted: bool = False) -> None:
    from app.api import deps

    principal = deps.current_principal()
    if not await deps.can_read_run(principal, run_id):
        raise HTTPException(status_code=403, detail="没有权限访问该运行记录")
    if forbid_raw_proof_for_restricted and deps.restricted():
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号不支持导出未脱敏原始工件证明包")


class CreateSessionBody(BaseModel):
    title: str | None = None
    mode: HarnessMode | None = None
    model: dict[str, Any] | None = None
    permissions: dict[str, str] | None = None
    workspace_dir: str | None = None


class UpdateSessionBody(BaseModel):
    title: str | None = None
    mode: HarnessMode | None = None
    model: dict[str, Any] | None = None
    permissions: dict[str, str] | None = None


class ForkSessionBody(BaseModel):
    title: str | None = None


class RunTurnBody(BaseModel):
    prompt: str = Field(min_length=1)
    mode: HarnessMode | None = None
    stream: bool = False
    interactive_permissions: bool = False


class PermissionReplyBody(BaseModel):
    decision: PermissionDecision
    note: str = ""


class TriggerSubagentBody(BaseModel):
    task: str | None = None


class SolidifyBody(BaseModel):
    name: str | None = None
    description: str = ""
    report_template: str | None = None


class WorkspaceActionBody(BaseModel):
    directory: str | None = None
    name: str | None = None
    overwrite: bool = False


class SqlDiagnosticBody(BaseModel):
    datasource: str
    sql: str


class DraftDiagnosticBody(BaseModel):
    draft: str
    session_id: str | None = None
    mode: HarnessMode = "governed"


class OntologyDiscoverBody(BaseModel):
    datasource: str | None = None
    source_ids: list[str] | None = None
    note: str = ""
    use_llm: bool = True
    dry_run: bool = False


class CreateDecisionJobBody(BaseModel):
    kind: Literal["evaluate", "replay", "trigger_fire"] = "evaluate"
    request: dict[str, Any] = Field(default_factory=dict)
    replay: dict[str, Any] = Field(default_factory=dict)
    event_type: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)


#: 持有与 SSE 连接解耦的后台任务强引用，防止连接断开时任务被提前取消或 GC 回收
_DETACHED_TASKS: set[asyncio.Task[Any]] = set()


def _track_detached_task(task: asyncio.Task[Any]) -> asyncio.Task[Any]:
    _DETACHED_TASKS.add(task)
    task.add_done_callback(_DETACHED_TASKS.discard)
    return task


class OntologyReviewBody(BaseModel):
    subject_kind: str = "entity"
    subject_key: str
    target_kind: str
    item_id: str
    status: str
    reason: str = ""


class RunAttributionBody(BaseModel):
    metric_key: str = Field(min_length=1)
    target_period: str | None = None
    base_period: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    time_grain: str | None = None
    max_object_hops: int | None = Field(default=None, ge=0, le=3)
    force_drill: bool = False
    mode: HarnessMode | None = None


class CompactSessionBody(BaseModel):
    keep_recent: int = Field(default=4, ge=1, le=50)


class ImportSessionBody(BaseModel):
    format: str = "agentlab.harness.session.v1"
    session: dict[str, Any]
    artifacts: dict[str, Any] = Field(default_factory=dict)
    preserve_id: bool = False


class SessionQueryBody(BaseModel):
    datasource: str = Field(min_length=1)
    sql: str = Field(min_length=1)
    direct_metric_key: str | None = None


class InvokeToolBody(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)
    interactive_permissions: bool = False


class CreateDatasourceBody(BaseModel):
    name: str = Field(min_length=1)
    kind: str = "sqlite"
    database: str = ""
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: str | None = None
    description: str = ""
    readonly: bool = True
    mask_columns: list[str] = Field(default_factory=list)
    introspect: bool = True


class ProveCaliberBody(BaseModel):
    sql: str = Field(min_length=1)
    datasource: str | None = None
    metric_key: str | None = None


class LintWorkflowBody(BaseModel):
    level: str = "governed"


class RunWorkflowBody(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    run_class: str = "formal"


class RegisterWebhookBody(BaseModel):
    url: str = Field(min_length=1)
    events: list[str] = Field(default_factory=lambda: ["turn.completed", "session.sealed", "anomaly.detected"])
    secret: str | None = None
    enabled: bool = True
    allow_private: bool = False
    description: str = ""


class EvaluateDecisionBody(DecisionRequest):
    stream: bool = False


class SimulateDecisionBody(BaseModel):
    assumptions_override: dict[str, Any] = Field(default_factory=dict)
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    hard_constraints: list[str] | None = None
    simulation_config: dict[str, Any] = Field(default_factory=dict)
    facts_override: dict[str, Any] = Field(default_factory=dict)


class FireDecisionEventBody(BaseModel):
    event_type: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


@router.get("/status")
async def get_harness_status() -> dict[str, Any]:
    cfg, ws_root, cfg_path = load_config()
    sm = _sm()
    owner, is_restr, _ = _current_owner()
    tools = await list_tool_descriptors(extra_tools=sm.extra_tools)
    sessions = sm.list_sessions(limit=200, owner=owner if is_restr else None)
    allowed_sids = {str(s["id"]) for s in sessions} if is_restr else None
    pending_perms = _perms().list_pending()
    if allowed_sids is not None:
        pending_perms = [p for p in pending_perms if str(p.get("session_id") or "") in allowed_sids]
    reservations = _decisions().contention.list_reservations(active_only=True, owner=owner if is_restr else None)
    active_djobs = _decisions().jobs.active_count(owner=owner if is_restr else None)
    return {
        "version": __version__,
        "workspace_root": str(ws_root),
        "config_path": str(cfg_path) if cfg_path else None,
        "config": cfg.model_dump(),
        "modes": [p.to_dict() for p in AGENT_PROFILES.values()],
        "subagents": [p.to_dict() for p in SUBAGENT_PROFILES.values()],
        "pending_permissions": pending_perms,
        "sessions_count": len(sessions),
        "tools_count": len(tools),
        "webhooks_count": 0 if is_restr else len(_webhooks().list_webhooks()),
        "decision_methods_count": len(_decisions().registry.list_methods()),
        "active_reservations_count": len(reservations),
        "active_decision_jobs_count": active_djobs,
        "protocols": {
            "rest": "/api/harness",
            "openai_compat": "/api/v1/chat/completions",
            "mcp_http": "/api/mcp",
            "mcp_stdio": "agentlab mcp-stdio",
            "a2a": "/api/a2a",
            "a2a_card": "/.well-known/agent.json",
        },
    }


@router.get("/capabilities")
async def get_harness_capabilities() -> dict[str, Any]:
    """机器可读的完整能力自省清单，供外部系统、SDK 与编排器自动发现。"""
    sm = _sm()
    tools = await list_tool_descriptors(extra_tools=sm.extra_tools)
    return {
        "name": "agentlab-full-harness",
        "version": __version__,
        "modes": [p.to_dict() for p in AGENT_PROFILES.values()],
        "subagents": [p.to_dict() for p in SUBAGENT_PROFILES.values()],
        "tools": tools,
        "decision_methods": _decisions().registry.list_methods(),
        "protocols": {
            "harness_rest": {"prefix": "/api/harness", "streaming": "sse"},
            "openai_compat": {
                "models": "/api/v1/models",
                "chat_completions": "/api/v1/chat/completions",
                "streaming": "sse",
            },
            "mcp": {"streamable_http": "/api/mcp", "stdio": "agentlab mcp-stdio"},
            "a2a": {"rpc": "/api/a2a", "agent_card": "/.well-known/agent.json"},
        },
        "auth": {
            "bearer_access_key": "Authorization: Bearer agl_...",
            "scopes": ["harness.read", "harness.run", "protocols.use"],
        },
        "webhooks": {
            "signature_header": "X-AgentLab-Signature",
            "algorithm": "hmac-sha256",
            "events": [
                "session.created",
                "session.forked",
                "session.compacted",
                "session.deleted",
                "session.sealed",
                "session.solidified",
                "turn.started",
                "turn.delta",
                "turn.completed",
                "turn.failed",
                "turn.cancelled",
                "tool.called",
                "tool.completed",
                "tool.failed",
                "evidence.recorded",
                "diagnostics.published",
                "permission.asked",
                "permission.replied",
                "anomaly.detected",
                "ontology.discovered",
                "ontology.reviewed",
                "decision.stage.entered",
                "decision.solver.completed",
                "decision.evaluated",
                "decision.triggered",
                "decision.approval_requested",
                "decision.contention_detected",
                "decision.executed",
                "decision.drifted",
            ],
        },
    }


@router.post("/workspace/init")
async def api_workspace_init(body: WorkspaceActionBody) -> dict[str, Any]:
    if body.directory:
        raise HTTPException(status_code=403, detail="HTTP 接口仅支持操作当前工作区目录，不允许指定任意服务端路径")
    return init_workspace(None, name=body.name, overwrite=body.overwrite)


@router.post("/workspace/sync")
async def api_workspace_sync(body: WorkspaceActionBody) -> dict[str, Any]:
    from app.db.base import SessionLocal

    if body.directory:
        raise HTTPException(status_code=403, detail="HTTP 接口仅支持同步当前工作区目录，不允许指定任意服务端路径")
    async with SessionLocal() as db:
        return await sync_workspace_to_db(db, start_dir=None)


@router.post("/workspace/export")
async def api_workspace_export(body: WorkspaceActionBody) -> dict[str, Any]:
    from app.db.base import SessionLocal

    if body.directory:
        raise HTTPException(status_code=403, detail="HTTP 接口仅支持导出至当前工作区目录，不允许指定任意服务端路径")
    async with SessionLocal() as db:
        return await export_workspace_from_db(db, start_dir=None)


@router.get("/sessions")
async def api_list_sessions(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr and not owner:
        return {"sessions": []}
    return {"sessions": _sm().list_sessions(limit=limit, owner=owner if is_restr else None)}


@router.post("/sessions")
async def api_create_session(body: CreateSessionBody) -> dict[str, Any]:
    owner, _, _ = _current_owner()
    clean_model, clean_perms, clean_ws = await _sanitize_http_session_overrides(
        model=body.model,
        permissions=body.permissions,
        workspace_dir=body.workspace_dir,
    )
    return _sm().create_session(
        title=body.title,
        mode=body.mode,
        model=clean_model,
        permissions=clean_perms,
        workspace_dir=clean_ws,
        owner=owner,
    )


@router.post("/sessions/import")
async def api_import_session(body: ImportSessionBody) -> dict[str, Any]:
    owner, is_restr, is_admin = _current_owner()
    sess_payload = dict(body.session)
    sess_payload.pop("always_allowed", None)
    if owner:
        sess_payload["owner"] = owner
    if is_restr:
        sess_payload.pop("config", None)
        sess_payload.pop("workspace_root", None)
    elif not is_admin:
        cfg_obj = sess_payload.get("config")
        if isinstance(cfg_obj, dict):
            clean_m, clean_p, _ = await _sanitize_http_session_overrides(
                model=cfg_obj.get("model") if isinstance(cfg_obj.get("model"), dict) else None,
                permissions=cfg_obj.get("permissions") if isinstance(cfg_obj.get("permissions"), dict) else None,
                workspace_dir=str(sess_payload.get("workspace_root") or "") or None,
            )
            cfg_copy = dict(cfg_obj)
            if clean_m is not None:
                cfg_copy["model"] = clean_m
            if clean_p is not None:
                cfg_copy["permissions"] = clean_p
            sess_payload["config"] = cfg_copy
        sess_payload.pop("workspace_root", None)

    eff_preserve = False if is_restr else body.preserve_id
    if eff_preserve and not is_admin and sess_payload.get("id"):
        try:
            existing_rec = _sm().get_session(str(sess_payload["id"]))
            if existing_rec.get("owner") and existing_rec.get("owner") != owner:
                raise HTTPException(status_code=403, detail="没有权限覆盖其他账号的已有会话 ID")
        except KeyError:
            pass
    try:
        return await _sm().import_session(
            {"format": body.format, "session": sess_payload, "artifacts": body.artifacts},
            preserve_id=eff_preserve,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/sessions/{session_id}")
async def api_get_session(session_id: str) -> dict[str, Any]:
    try:
        rec = _sm().get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_session_owner(rec)
    rec["pending_permissions"] = _perms().list_pending(session_id)
    return rec


@router.patch("/sessions/{session_id}")
async def api_update_session(session_id: str, body: UpdateSessionBody) -> dict[str, Any]:
    try:
        existing = _sm().get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_session_owner(existing)
    base_perms = (existing.get("config") or {}).get("permissions") or load_config()[0].permissions
    clean_model, clean_perms, _ = await _sanitize_http_session_overrides(
        model=body.model,
        permissions=body.permissions,
        base_permissions=base_perms,
    )
    return _sm().update_session(
        session_id,
        mode=body.mode,
        title=body.title,
        model=clean_model,
        permissions=clean_perms,
    )


@router.delete("/sessions/{session_id}")
async def api_delete_session(session_id: str) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().delete_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/fork")
async def api_fork_session(session_id: str, body: ForkSessionBody) -> dict[str, Any]:
    owner, _, _ = _current_owner()
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().fork_session(session_id, title=body.title, owner=owner)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/cancel")
async def api_cancel_session_turn(session_id: str) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().cancel_turn(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/compact")
async def api_compact_session(session_id: str, body: CompactSessionBody) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().compact_session(session_id, keep_recent=body.keep_recent)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/export")
async def api_export_session(session_id: str) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().export_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/query")
async def api_session_grounded_query(session_id: str, body: SessionQueryBody) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return await _sm().run_grounded_query(
            session_id,
            datasource=body.datasource,
            sql=body.sql,
            direct_metric_key=body.direct_metric_key,
        )
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (KeyError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (ValueError, ValidationError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/tools/{tool_name}")
async def api_invoke_session_tool(
    session_id: str,
    tool_name: str,
    body: InvokeToolBody,
) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return await _sm().invoke_tool(
            session_id,
            tool_name,
            body.arguments,
            interactive_permissions=body.interactive_permissions,
        )
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (KeyError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (ValueError, ValidationError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _note_key_run(run_id: Any) -> None:
    """将 Harness 创建或封存的运行 ID 同步回写到访问密钥请求日志（独立无 app 模式下静默忽略）。"""
    if not run_id:
        return
    try:
        from app.auth import keys

        keys.note_run(run_id)
    except Exception:  # noqa: BLE001
        pass


@router.post("/sessions/{session_id}/turns")
async def api_run_turn(session_id: str, body: RunTurnBody) -> Response:
    from app.api import deps

    sm = _sm()
    bus = _bus()
    try:
        rec = sm.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_session_owner(rec)

    principal = deps.current_principal()
    actor = principal.username or None

    if not body.stream:
        turn = await sm.run_turn(
            session_id,
            body.prompt,
            mode_override=body.mode,
            interactive_permissions=body.interactive_permissions,
            started_by=actor,
        )
        _note_key_run(turn.get("run_id") if isinstance(turn, dict) else None)
        return JSONResponse(turn)

    # SSE 流式执行：实时推送 tool.called / evidence.recorded / diagnostics.published / permission.asked / turn.completed
    last_hist = bus.history(session_id)
    start_seq = last_hist[-1].seq if last_hist else 0

    async def _sse_stream() -> AsyncIterator[str]:
        cursor = start_seq
        task = asyncio.create_task(
            sm.run_turn(
                session_id,
                body.prompt,
                mode_override=body.mode,
                interactive_permissions=body.interactive_permissions,
                started_by=actor,
            )
        )
        # 客户端断开 SSE 仅释放订阅监听，不强杀后台仍在执行的会话轮次；显式取消请走 POST /sessions/{id}/cancel
        _track_detached_task(task)
        try:
            with bus.open_subscription(session_id, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        yield f"event: {item.type}\ndata: {json.dumps(item.to_dict(), ensure_ascii=False)}\n\n"
                while True:
                    if task.done():
                        for ev in bus.history(session_id, after_seq=cursor):
                            cursor = max(cursor, ev.seq)
                            yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                        if not task.cancelled() and (exc := task.exception()):
                            err_payload = {"type": "turn.failed", "session_id": session_id, "data": {"error": str(exc)}}
                            yield f"event: turn.failed\ndata: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=0.25)
                        if ev.seq <= cursor:
                            continue
                        cursor = ev.seq
                        yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                        if ev.type in ("turn.completed", "turn.failed", "turn.cancelled"):
                            try:
                                await task
                            except BaseException:  # noqa: BLE001
                                pass
                            break
                    except asyncio.TimeoutError:
                        continue
        except (asyncio.CancelledError, GeneratorExit):
            return

    return StreamingResponse(
        _sse_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/sessions/{session_id}/events")
async def api_session_events(
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
    follow: bool = Query(default=False),
) -> Response:
    sm = _sm()
    bus = _bus()
    try:
        rec = sm.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_session_owner(rec)

    if not follow:
        events = [e.to_dict() for e in bus.history(session_id, after_seq=after_seq)]
        return JSONResponse({"session_id": session_id, "events": events})

    async def _follow_sse() -> AsyncIterator[str]:
        async for ev in bus.subscribe(session_id, after_seq=after_seq, replay=True):
            yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _follow_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/sessions/{session_id}/evidence")
async def api_list_evidence(session_id: str) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().inspect_evidence(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/evidence/{alias}")
async def api_get_evidence_item(session_id: str, alias: str) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _sm().inspect_evidence(session_id, alias)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/permissions/{request_id}")
async def api_reply_permission(
    session_id: str,
    request_id: str,
    body: PermissionReplyBody,
) -> dict[str, Any]:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return _perms().reply(request_id, body.decision, note=body.note, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/subagents/{subagent_name}", response_model=None)
async def api_trigger_subagent(
    session_id: str,
    subagent_name: str,
    body: TriggerSubagentBody,
    background: bool = Query(default=False, description="后台解耦运行子代理并立即返回 202 任务单"),
) -> Any:
    try:
        _assert_session_owner(_sm().get_session(session_id))
        if background:
            from app.core.bg_jobs import PlatformJobContext, platform_jobs

            owner, _, _ = _current_owner()
            sm = _sm()

            async def _run_sub(ctx: PlatformJobContext) -> dict[str, Any]:
                ctx.progress(f"正在后台运行专职核查代理 @{subagent_name}…", progress_pct=30)
                res = await sm.trigger_subagent(session_id, subagent_name, task=body.task)
                return {**(res if isinstance(res, dict) else {"result": res}), "_phase": f"子代理 @{subagent_name} 执行完成"}

            job = platform_jobs.submit(
                kind="harness_subagent",
                title=f"Harness 核查子代理 · @{subagent_name}",
                worker=_run_sub,
                owner=owner,
                dedupe_key=f"harness_subagent:{session_id}:{subagent_name}",
                href="/harness",
                initial_phase=f"已提交 @{subagent_name} 后台核查队列…",
                meta={"session_id": session_id, "subagent": subagent_name},
            )
            return JSONResponse(status_code=202, content=job)
        res = await _sm().trigger_subagent(session_id, subagent_name, task=body.task)
        _note_key_run(res.get("run_id") if isinstance(res, dict) else None)
        return res
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/attribute", response_model=None)
async def api_run_session_attribution(
    session_id: str,
    body: RunAttributionBody,
    background: bool = Query(default=False, description="后台解耦运行四步归因并立即返回 202 任务单"),
) -> Any:
    from app.api import deps

    principal = deps.current_principal()
    actor = principal.username or None
    try:
        _assert_session_owner(_sm().get_session(session_id))
        if background:
            from app.core.bg_jobs import PlatformJobContext, platform_jobs

            owner, _, _ = _current_owner()
            sm = _sm()

            async def _run_sess_attr(ctx: PlatformJobContext) -> dict[str, Any]:
                ctx.progress(f"正在后台执行指标「{body.metric_key}」四步异动归因…", progress_pct=30)
                res = await sm.run_attribution(
                    session_id,
                    metric_key=body.metric_key,
                    target_period=body.target_period,
                    base_period=body.base_period,
                    date_from=body.date_from,
                    date_to=body.date_to,
                    time_grain=body.time_grain,
                    max_object_hops=body.max_object_hops,
                    force_drill=body.force_drill,
                    mode_override=body.mode,
                    started_by=actor,
                )
                return {**(res if isinstance(res, dict) else {"result": res}), "_phase": f"指标「{body.metric_key}」四步归因已完成"}

            job = platform_jobs.submit(
                kind="harness_attribute",
                title=f"Harness 四步归因 · {body.metric_key}",
                worker=_run_sess_attr,
                owner=owner or actor,
                dedupe_key=f"harness_attribute:{session_id}:{body.metric_key}",
                href="/harness",
                initial_phase="已提交后台归因任务队列…",
                meta={"session_id": session_id, "metric_key": body.metric_key},
            )
            return JSONResponse(status_code=202, content=job)
        res = await _sm().run_attribution(
            session_id,
            metric_key=body.metric_key,
            target_period=body.target_period,
            base_period=body.base_period,
            date_from=body.date_from,
            date_to=body.date_to,
            time_grain=body.time_grain,
            max_object_hops=body.max_object_hops,
            force_drill=body.force_drill,
            mode_override=body.mode,
            started_by=actor,
        )
        _note_key_run(res.get("run_id") if isinstance(res, dict) else None)
        return res
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/ontology")
async def api_harness_get_ontology(
    include_proposed: bool = Query(default=True),
) -> dict[str, Any]:
    from app.db.base import SessionLocal
    from app.ledger.ontology import build_published_ontology_graph

    _, is_restr, _ = _current_owner()
    async with SessionLocal() as db:
        graph = await build_published_ontology_graph(
            db,
            include_proposed=False if is_restr else include_proposed,
            restricted=is_restr,
        )
    rels = graph.get("entity_relations") or []
    evts = graph.get("event_bindings") or []
    mlinks = graph.get("semantic_metric_links") or []
    acts = graph.get("action_bindings") or []
    rules = graph.get("constraint_rules") or []
    return {
        **graph,
        "pending_summary": {
            "relations": sum(1 for r in rels if r.get("status") == "proposed"),
            "event_bindings": sum(1 for e in evts if e.get("status") == "proposed"),
            "metric_links": sum(1 for l in mlinks if l.get("status") == "proposed"),
            "action_bindings": sum(1 for a in acts if a.get("status") == "proposed"),
            "constraint_rules": sum(1 for c in rules if c.get("status") == "proposed"),
        },
    }


@router.post("/ontology/discover", response_model=None)
async def api_harness_discover_ontology(
    body: OntologyDiscoverBody,
    background: bool = Query(default=False, description="后台解耦执行本体发现并立即返回 202 任务单"),
) -> Any:
    from app.api import deps
    from app.data import entity_discovery
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    if deps.restricted():
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权扫描或写入全局业务本体")
    principal = deps.current_principal()
    actor = principal.username or "harness_discovery"
    async with SessionLocal() as db:
        sids = list(body.source_ids or [])
        if body.datasource:
            ds = (
                await db.execute(
                    select(DataSource).where(
                        (DataSource.name == body.datasource) | (DataSource.id == body.datasource)
                    )
                )
            ).scalar_one_or_none()
            if ds is None:
                raise HTTPException(status_code=404, detail=f"数据源 `{body.datasource}` 不存在")
            sids.append(ds.id)
        if background:
            from app.core.bg_jobs import PlatformJobContext, platform_jobs

            async def _run_h_onto(ctx: PlatformJobContext) -> dict[str, Any]:
                ctx.progress("正在后台扫描数据源结构与候选本体关系…", progress_pct=30)
                async with SessionLocal() as bg_db:
                    res = await entity_discovery.discover_ontology_candidates(
                        bg_db,
                        source_ids=sids or None,
                        note=body.note,
                        use_llm=body.use_llm,
                        auto_apply_proposed=not body.dry_run,
                        actor=actor,
                    )
                    await bg_db.commit()
                return {**(res if isinstance(res, dict) else {"result": res}), "_phase": "Harness 业务本体自动发现已完成"}

            job = platform_jobs.submit(
                kind="harness_ontology_discover",
                title="业务本体跨源拓扑自动发现",
                worker=_run_h_onto,
                owner=principal.username or actor,
                dedupe_key="ontology_topology",
                href="/data/ontology",
                initial_phase="已提交后台本体自动发现队列…",
                meta={"source_ids": sids, "dry_run": body.dry_run},
            )
            return JSONResponse(status_code=202, content=job)
        return await entity_discovery.discover_ontology_candidates(
            db,
            source_ids=sids or None,
            note=body.note,
            use_llm=body.use_llm,
            auto_apply_proposed=not body.dry_run,
            actor=actor,
        )


@router.post("/ontology/review")
async def api_harness_review_ontology(body: OntologyReviewBody) -> dict[str, Any]:
    from app.api import deps
    from app.data.entities import (
        EntityConflict,
        EntityInvalid,
        EntityNotFound,
        entity_to_dict,
        get_entity,
        get_entity_by_key,
        review_entity_item,
    )
    from app.data.semantic_metrics import (
        MetricConflict,
        MetricInvalid,
        MetricNotFound,
        metric_to_dict,
        review_metric_link,
    )
    from app.db.base import SessionLocal

    principal = deps.current_principal()
    if deps.restricted():
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权审批全局业务本体")
    actor = principal.username or "harness_reviewer"
    async with SessionLocal() as db:
        try:
            if body.subject_kind == "metric" or body.target_kind == "link":
                mrow = await review_metric_link(
                    db,
                    body.subject_key,
                    link_id=body.item_id,
                    status=body.status,
                    reason=body.reason,
                    actor=actor,
                )
                await db.commit()
                return {"ok": True, "subject_kind": "metric", "metric": metric_to_dict(mrow)}
            ent = await get_entity_by_key(db, body.subject_key) or await get_entity(db, body.subject_key)
            if ent is None:
                raise HTTPException(status_code=404, detail=f"标准业务实体 `{body.subject_key}` 不存在")
            erow = await review_entity_item(
                db,
                ent.id,
                target_kind=body.target_kind,
                item_id=body.item_id,
                status=body.status,
                reason=body.reason,
                actor=actor,
            )
            await db.commit()
            return {"ok": True, "subject_kind": "entity", "entity": entity_to_dict(erow)}
        except (EntityNotFound, MetricNotFound) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (EntityInvalid, MetricInvalid) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (EntityConflict, MetricConflict) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/solidify")
async def api_solidify_session(session_id: str, body: SolidifyBody) -> dict[str, Any]:
    _, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权固化并保存全局工作流")
    try:
        _assert_session_owner(_sm().get_session(session_id))
        return await _sm().solidify(
            session_id,
            name=body.name,
            description=body.description,
            report_template=body.report_template,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/verify")
async def api_verify_session(session_id: str) -> dict[str, Any]:
    try:
        rec = _sm().get_session(session_id)
        _assert_session_owner(rec)
        if rec.get("latest_run_id"):
            await _ensure_run_readable(str(rec["latest_run_id"]))
        return await _sm().verify_session(session_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/bundle.html")
async def api_export_session_bundle(session_id: str) -> Response:
    try:
        rec = _sm().get_session(session_id)
        _assert_session_owner(rec)
        if rec.get("latest_run_id"):
            await _ensure_run_readable(str(rec["latest_run_id"]))
        html_page = await _sm().export_bundle_html(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        html_page,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="harness-{session_id}-bundle.html"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/sessions/{session_id}/proof.json")
async def api_export_session_proof(session_id: str) -> Response:
    try:
        rec = _sm().get_session(session_id)
        _assert_session_owner(rec)
        if rec.get("latest_run_id"):
            await _ensure_run_readable(str(rec["latest_run_id"]), forbid_raw_proof_for_restricted=True)
        proof = await _sm().export_proof_json(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(
        proof,
        headers={
            "Content-Disposition": f'attachment; filename="agentlab-proof-{session_id}.json"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/runs/{run_id}/verify")
async def api_verify_run(run_id: str) -> dict[str, Any]:
    await _ensure_run_readable(run_id)
    try:
        return await verify_run_integrity(run_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/runs/{run_id}/proof.json")
async def api_export_run_proof(run_id: str) -> Response:
    await _ensure_run_readable(run_id, forbid_raw_proof_for_restricted=True)
    try:
        proof = await build_cryptographic_proof(run_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(
        proof,
        headers={
            "Content-Disposition": f'attachment; filename="agentlab-proof-{run_id[:12]}.json"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/runs/{run_id}/bundle.html")
async def api_export_run_bundle(run_id: str) -> Response:
    await _ensure_run_readable(run_id)
    try:
        html_page = await build_offline_html_bundle(run_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        html_page,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="harness-run-{run_id[:12]}-bundle.html"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/tools")
async def api_list_tools() -> dict[str, Any]:
    tools = await list_tool_descriptors(extra_tools=_sm().extra_tools)
    return {"count": len(tools), "tools": tools}


@router.get("/permissions")
async def api_list_permissions(
    session_id: str | None = Query(default=None),
    status: str = Query(default="pending"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    sm = _sm()
    if session_id and is_restr:
        try:
            _assert_session_owner(sm.get_session(session_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    perms = _perms()
    items = perms.list_all(session_id, limit=limit) if status == "all" else perms.list_pending(session_id)
    if is_restr and not session_id:
        allowed_sids = {str(s["id"]) for s in sm.list_sessions(limit=500, owner=owner)}
        items = [it for it in items if str(it.get("session_id") or "") in allowed_sids]
    return {"count": len(items), "permissions": items}


@router.get("/datasources")
async def api_list_datasources() -> dict[str, Any]:
    from app.data import catalog as data_catalog
    from app.data.engine import masked_columns as get_masked_columns
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    async with SessionLocal() as db:
        allowed = await _allowed_source_ids(db)
        rows = list((await db.execute(select(DataSource).order_by(DataSource.name))).scalars())
        items = []
        for ds in rows:
            if allowed is not None and ds.id not in allowed:
                continue
            tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
            cat_map = await data_catalog.read_catalog(db, ds.id)
            items.append(
                {
                    "id": ds.id,
                    "name": ds.name,
                    "kind": ds.kind,
                    "readonly": bool(ds.readonly),
                    "enabled": bool(ds.enabled),
                    "description": ds.description or "",
                    "tables_count": len(tables),
                    "tables": [] if allowed is not None else sorted(tables.keys())[:50],
                    "catalog_tables_count": len(cat_map),
                    "masked_columns": get_masked_columns(ds.options),
                }
            )
    return {"count": len(items), "datasources": items}


@router.post("/datasources")
async def api_create_datasource(
    body: CreateDatasourceBody,
    background_introspect: bool = Query(default=False, description="后台异步执行表结构探查，避免大库建源阻塞"),
) -> dict[str, Any]:
    from app.api.datasources import _locked_changes, _locked_refusal, _refuse_reserved
    from app.core.crypto import encrypt
    from app.data.introspect import introspect as introspect_datasource
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    _refuse_reserved(body.kind, body.database)
    async with SessionLocal() as db:
        existing = (await db.execute(select(DataSource).where(DataSource.name == body.name))).scalar_one_or_none()
        if existing is not None and (existing.options or {}).get("upload"):
            changed = _locked_changes(existing, body.model_dump())
            if changed:
                raise HTTPException(status_code=409, detail=_locked_refusal(changed))
        opts = {"mask_columns": list(body.mask_columns)} if body.mask_columns else {}
        if existing is None:
            row = DataSource(
                name=body.name,
                kind=body.kind,
                host=body.host,
                port=body.port,
                database=body.database,
                username=body.username,
                password=encrypt(body.password) if body.password else None,
                description=body.description,
                readonly=body.readonly,
                options=opts,
            )
            db.add(row)
            await db.flush()
        else:
            row = existing
            row.kind = body.kind
            row.host = body.host
            row.port = body.port
            row.database = body.database
            row.username = body.username
            if body.password is not None:
                row.password = encrypt(body.password)
            if body.description:
                row.description = body.description
            row.readonly = body.readonly
            if body.mask_columns:
                row.options = opts
        introspect_job_id: str | None = None
        if body.introspect and not background_introspect:
            try:
                row.schema_cache = await introspect_datasource(row)
            except Exception:  # noqa: BLE001
                pass
        await db.commit()
        await db.refresh(row)
        if body.introspect and background_introspect:
            from app.core.bg_jobs import PlatformJobContext, platform_jobs

            owner, _, _ = _current_owner()
            ds_id, ds_name = row.id, row.name

            async def _bg_introspect(ctx: PlatformJobContext) -> dict[str, Any]:
                ctx.progress(f"正在后台探查数据源「{ds_name}」表结构…", progress_pct=35)
                async with SessionLocal() as bg_db:
                    bg_row = await bg_db.get(DataSource, ds_id)
                    if bg_row is None:
                        raise RuntimeError("数据源不存在")
                    bg_row.schema_cache = await introspect_datasource(bg_row)
                    await bg_db.commit()
                    t_cnt = len(((bg_row.schema_cache or {}).get("tables") or {}))
                return {"source_id": ds_id, "tables_count": t_cnt, "_phase": f"表结构探查完成（共 {t_cnt} 张表）"}

            ijob = platform_jobs.submit(
                kind="datasource_introspect",
                title=f"数据源表结构探查 · {ds_name}",
                worker=_bg_introspect,
                owner=owner,
                dedupe_key=f"datasource_introspect:{ds_id}",
                href=f"/data/catalog/{ds_id}",
                initial_phase="已提交后台表结构探查任务…",
                meta={"source_id": ds_id},
            )
            introspect_job_id = str(ijob["job_id"])
        tables = ((row.schema_cache or {}).get("tables") or {}) if isinstance(row.schema_cache, dict) else {}
        return {
            "id": row.id,
            "name": row.name,
            "kind": row.kind,
            "readonly": bool(row.readonly),
            "tables_count": len(tables),
            "tables": sorted(tables.keys()),
            **({"introspect_job_id": introspect_job_id} if introspect_job_id else {}),
        }


@router.get("/calibers")
async def api_list_calibers() -> dict[str, Any]:
    from app.api import deps
    from app.data.semantic_metrics import list_metrics, metric_to_dict
    from app.db.base import SessionLocal
    from app.db.models import Workflow

    _, is_restr, _ = _current_owner()
    principal = deps.current_principal()
    async with SessionLocal() as db:
        allowed = await _allowed_source_ids(db)
        metrics = await list_metrics(db)
        if allowed is not None:
            metrics = [m for m in metrics if m.source_id in allowed]
        wfs = list(
            (
                await db.execute(
                    select(Workflow).where(Workflow.published_version.is_not(None)).order_by(Workflow.updated_at.desc())
                )
            ).scalars()
        )
        caliber_wfs = []
        for wf in wfs:
            if not any(isinstance(n, dict) and n.get("type") == "metrics" for n in ((wf.graph or {}).get("nodes") or [])):
                continue
            if is_restr and not await deps.can_read_workflow(principal, wf.id):
                continue
            caliber_wfs.append(
                {
                    "id": wf.id,
                    "name": wf.name,
                    "published_version": wf.published_version,
                    "description": wf.description or "",
                }
            )
    serialized_metrics = []
    for m in metrics:
        md = metric_to_dict(m)
        if is_restr:
            for secret_k in ("table_name", "sql_expression", "sql_template", "filter_sql"):
                md.pop(secret_k, None)
        serialized_metrics.append(md)
    return {
        "metrics": serialized_metrics,
        "caliber_workflows": caliber_wfs,
    }


@router.post("/calibers/prove")
async def api_prove_caliber(body: ProveCaliberBody) -> dict[str, Any]:
    from app.data.semantic_metrics import compile_metric_sql, get_metric
    from app.data.sql_semantics import explain_sql_diff
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    _, is_restr, _ = _current_owner()
    async with SessionLocal() as db:
        allowed = await _allowed_source_ids(db)
        ds = (
            (
                await db.execute(
                    select(DataSource).where(
                        (DataSource.name == body.datasource) | (DataSource.id == body.datasource)
                    )
                )
            ).scalar_one_or_none()
            if body.datasource
            else None
        )
        if ds is not None and allowed is not None and ds.id not in allowed:
            raise HTTPException(status_code=403, detail="当前账号无权校验未授权数据源的口径")
        if body.metric_key:
            try:
                m = await get_metric(db, body.metric_key)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if allowed is not None and m.source_id not in allowed:
                raise HTTPException(status_code=403, detail="当前账号无权访问该语义指标所属数据源")
            if ds is None and m.source_id:
                ds = await db.get(DataSource, m.source_id)
            eff_ds = ds or DataSource(id="tmp", name="tmp", kind="sqlite")
            target_sql, _ = compile_metric_sql(m, source=eff_ds)
            dialect = ds.kind if ds else "sqlite"
            diff = await asyncio.to_thread(
                explain_sql_diff,
                body.sql,
                str(target_sql),
                dialect=dialect,
                schema=ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None,
                labels=("候选 SQL", f"受管口径 {m.key}"),
            )
            return {
                "status": "equivalent_proven" if diff.equivalent else "divergent",
                "metric_key": m.key,
                "metric_name": m.name,
                "dialect": dialect,
                "equivalent": bool(diff.equivalent),
                "target_sql": None if is_restr else str(target_sql),
                "diffs": [{"aspect": it.aspect, "text": it.text} for it in (diff.items or [])],
            }
        proof = await prove_caliber_equivalence(
            db,
            source_id=ds.id if ds else None,
            source_kind=ds.kind if ds else "sqlite",
            schema_cache=ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None,
            sql=body.sql,
        )
        return proof.to_dict()


@router.get("/calibers/export")
async def api_export_calibers(
    fmt: str = Query(default="osi", alias="format"),
) -> Response:
    from app.data.semantic_interchange import export_semantic_interchange
    from app.db.base import SessionLocal

    _, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权导出全局语义口径全量清单")
    norm_fmt = "metricflow_yaml" if fmt in ("metricflow", "metricflow_yaml", "yaml") else "osi"
    async with SessionLocal() as db:
        exported = await export_semantic_interchange(db, fmt=norm_fmt)
    if norm_fmt == "metricflow_yaml":
        yaml_text = str(exported.get("yaml") if isinstance(exported, dict) else exported)
        return Response(yaml_text, media_type="text/yaml; charset=utf-8")
    return JSONResponse(exported)


@router.get("/workflows")
async def api_list_workflows(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    from app.api import deps
    from app.core.artifact_store import graph_hash
    from app.db.base import SessionLocal
    from app.db.models import Workflow

    _, is_restr, _ = _current_owner()
    principal = deps.current_principal()
    async with SessionLocal() as db:
        wfs = list((await db.execute(select(Workflow).order_by(Workflow.updated_at.desc()).limit(limit))).scalars())
    items = []
    for wf in wfs:
        if is_restr and not await deps.can_read_workflow(principal, wf.id):
            continue
        graph = wf.graph if isinstance(wf.graph, dict) else {}
        items.append(
            {
                "id": wf.id,
                "name": wf.name,
                "description": wf.description or "",
                "published_version": wf.published_version,
                "nodes_count": len(graph.get("nodes") or []),
                "graph_hash": graph_hash(graph) if graph else None,
                "tags": list(wf.tags or []),
                "updated_at": wf.updated_at.isoformat() if wf.updated_at else None,
            }
        )
    return {"count": len(items), "workflows": items}


@router.post("/workflows/{workflow_id}/lint")
async def api_lint_workflow(workflow_id: str, body: LintWorkflowBody) -> dict[str, Any]:
    from app.api import deps
    from app.data import sqlcheck
    from app.db.base import SessionLocal
    from app.db.models import Workflow
    from app.engine import governance
    from app.engine.schema import GraphSpec
    from app.providers.factory import list_providers

    _, is_restr, _ = _current_owner()
    principal = deps.current_principal()
    if is_restr and not await deps.can_read_workflow(principal, workflow_id):
        raise HTTPException(status_code=403, detail="没有权限检查未授权的工作流")
    async with SessionLocal() as db:
        wf = await db.get(Workflow, workflow_id)
        if wf is None:
            raise HTTPException(status_code=404, detail=f"工作流 `{workflow_id}` 不存在")
        spec = GraphSpec.model_validate(wf.graph or {"nodes": [], "edges": []})
        src_names = sqlcheck.graph_sources(spec)
        checkers = await sqlcheck.load_checkers_by_name(db, src_names) if src_names else {}
        providers = await list_providers(db)
        res = governance.lint_for_publish(spec, level=body.level, checkers=checkers, providers=providers)
    return {
        "workflow_id": workflow_id,
        "level": body.level,
        "ok": bool(res.ok),
        "issues": [
            {
                "level": getattr(it, "level", "error"),
                "node_id": getattr(it, "node_id", None),
                "message": getattr(it, "message", str(it)),
            }
            for it in (getattr(res, "issues", []) or [])
        ],
    }


@router.post("/workflows/{workflow_id}/run")
async def api_run_workflow(workflow_id: str, body: RunWorkflowBody) -> dict[str, Any]:
    from app.api import deps
    from app.db.base import SessionLocal
    from app.db.models import Workflow
    from app.engine.launch import LaunchRefused, launch_run

    _, is_restr, _ = _current_owner()
    principal = deps.current_principal()
    if is_restr:
        if not await deps.can_read_workflow(principal, workflow_id):
            raise HTTPException(status_code=403, detail="没有权限触发未授权的工作流")
        if body.run_class == "formal":
            raise HTTPException(status_code=403, detail="受限访问密钥不支持直接以正式（formal）级别触发工作流，请通过已发布应用入口或 exploratory 模式触发")
    async with SessionLocal() as db:
        wf = await db.get(Workflow, workflow_id)
        if wf is None:
            raise HTTPException(status_code=404, detail=f"工作流 `{workflow_id}` 不存在")
        try:
            run = await launch_run(
                db,
                workflow_id=wf.id,
                run_class="formal" if body.run_class == "formal" else "exploratory",
                input_payload=dict(body.inputs or {}),
                actor=principal.username or "harness_api",
                origin_kind="harness",
                origin={"via": "harness_api"},
            )
        except LaunchRefused as exc:
            raise HTTPException(status_code=422, detail=exc.message) from exc
    _note_key_run(run.id)
    return {
        "workflow_id": wf.id,
        "run_id": run.id,
        "status": run.status,
        "run_class": run.run_class,
    }


@router.get("/webhooks")
async def api_list_webhooks() -> dict[str, Any]:
    _, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权查看全局出站 Webhook")
    items = _webhooks().list_webhooks()
    return {"count": len(items), "webhooks": items}


@router.post("/webhooks")
async def api_register_webhook(body: RegisterWebhookBody) -> dict[str, Any]:
    _, is_restr, is_admin = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权注册全局出站 Webhook")
    if body.allow_private and not is_admin:
        raise HTTPException(status_code=403, detail="仅管理员可允许出站 Webhook 指向内网或回环地址")
    try:
        return _webhooks().register(
            body.url,
            events=body.events,
            secret=body.secret,
            enabled=body.enabled,
            allow_private=body.allow_private,
            description=body.description,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/webhooks/{webhook_id}")
async def api_delete_webhook(webhook_id: str) -> dict[str, Any]:
    _, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权删除全局出站 Webhook")
    try:
        return _webhooks().unregister(webhook_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/webhooks/{webhook_id}/deliveries")
async def api_list_webhook_deliveries(
    webhook_id: str,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    _, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥或普通使用者账号无权查看全局 Webhook 投递日志")
    try:
        _ = _webhooks().get_webhook(webhook_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    rows = _webhooks().list_deliveries(webhook_id, limit=limit)
    return {"webhook_id": webhook_id, "count": len(rows), "deliveries": rows}


@router.post("/diagnostics/sql")
async def api_diagnose_sql(body: SqlDiagnosticBody) -> dict[str, Any]:
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    async with SessionLocal() as db:
        allowed = await _allowed_source_ids(db)
        ds = (
            await db.execute(
                select(DataSource).where(
                    (DataSource.name == body.datasource) | (DataSource.id == body.datasource)
                )
            )
        ).scalar_one_or_none()
        if ds is None:
            raise HTTPException(status_code=404, detail=f"数据源 `{body.datasource}` 不存在")
        if allowed is not None and ds.id not in allowed:
            raise HTTPException(status_code=403, detail=f"没有权限对未授权数据源 `{ds.name}` 执行 SQL 诊断")
        rep = await diagnose_sql(db, alias="LINT", source=ds, sql=body.sql)
    return rep.to_dict()


@router.post("/diagnostics/draft")
async def api_diagnose_draft(body: DraftDiagnosticBody) -> dict[str, Any]:
    evidence_catalog: dict[str, dict[str, Any]] = {}
    masked: dict[str, Any] = {}
    if body.session_id:
        try:
            rec = _sm().get_session(body.session_id)
            _assert_session_owner(rec)
            evidence_catalog = rec.get("evidence_catalog") or {}
            masked = rec.get("masked_columns") or {}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    rep = diagnose_response(
        raw_text=body.draft,
        evidence_catalog=evidence_catalog,
        mode=body.mode,
        masked_columns=masked,
    )
    return {
        **rep.to_dict(),
        "repair_prompt": rep.repair_prompt,
    }


# ---------------------------------------------------------------------------
# Enterprise Decision Intelligence Endpoints (`/api/harness/decision*`)
# ---------------------------------------------------------------------------


@router.get("/decision-methods")
async def api_list_decision_methods(domain: str | None = Query(default=None)) -> dict[str, Any]:
    methods = _decisions().registry.list_methods(domain=domain)
    return {"count": len(methods), "methods": methods}


@router.post("/decisions")
async def api_evaluate_decision(body: EvaluateDecisionBody) -> Response:
    owner, is_restr, _ = _current_owner()
    dec = _decisions()
    req_data = body.model_dump(exclude={"stream"})
    # 强制采用服务端墙钟作为决策评估截点，禁止客户端伪造远期 as_of_timestamp 绕过 TTL
    req_data["as_of_timestamp"] = None
    if owner and (is_restr or not req_data.get("actor")):
        req_data["actor"] = owner
    if req_data.get("session_id") and is_restr:
        try:
            _assert_session_owner(_sm().get_session(str(req_data["session_id"])))
        except KeyError:
            req_data["session_id"] = None
    req = DecisionRequest.model_validate(req_data)

    if not body.stream:
        out = await dec.evaluate(req, persist=True, seal=True, owner=owner)
        _note_key_run(out.run_id)
        return JSONResponse(out.model_dump())

    # SSE 流式推送决策 7 阶段 Gate 进度与最终结果
    stream_sid = req.session_id or f"decision_stream_{uuid.uuid4().hex[:10]}"
    req.session_id = stream_sid
    bus = dec.bus
    last_hist = bus.history(stream_sid)
    start_seq = last_hist[-1].seq if last_hist else 0

    async def _decision_sse() -> AsyncIterator[str]:
        cursor = start_seq
        task = asyncio.create_task(dec.evaluate(req, persist=True, seal=True, owner=owner))
        # 后台解耦执行：页面刷新或 SSE 断连不再 cancel 正在进行的评估与封存任务
        _track_detached_task(task)
        try:
            with bus.open_subscription(stream_sid, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        yield f"event: {item.type}\ndata: {json.dumps(item.to_dict(), ensure_ascii=False)}\n\n"
                while True:
                    if task.done():
                        for ev in bus.history(stream_sid, after_seq=cursor):
                            cursor = max(cursor, ev.seq)
                            yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                        if not task.cancelled():
                            if exc := task.exception():
                                yield f"event: decision.failed\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
                            else:
                                result = task.result()
                                yield f"event: decision.result\ndata: {json.dumps(result.model_dump(), ensure_ascii=False)}\n\n"
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=0.15)
                        if ev.seq <= cursor:
                            continue
                        cursor = ev.seq
                        yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        continue
        except (asyncio.CancelledError, GeneratorExit):
            return

    return StreamingResponse(
        _decision_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class GroundFactsBody(BaseModel):
    context_refs: list[str] = Field(default_factory=list)
    fact_bindings: dict[str, str] = Field(default_factory=dict)


class DecisionDraftBody(BaseModel):
    mode: str = "problem"  # problem | data | turn
    problem: str = ""
    datasource: str | None = None
    table: str | None = None
    metric_keys: list[str] = Field(default_factory=list)
    entity_keys: list[str] = Field(default_factory=list)
    turn_id: str | None = None
    mc_trials: int = Field(default=100_000, ge=100, le=500_000)
    use_llm: bool = True
    blueprint_id: str | None = None
    force_draft: bool = False


class CreateDecisionBlueprintBody(BaseModel):
    name: str
    key: str = ""
    industry: str = "企业自定义"
    description: str = ""
    decision_domain: str = "general.scenario_decision"
    method_id: str = "universal-scenario-decision@1.0.0"
    approver_role: str = "业务负责人与财务分析联合审批"
    default_autonomy: str = "L2"
    bound_metrics: list[str] = Field(default_factory=list)
    bound_entities: list[str] = Field(default_factory=list)
    fact_definitions: list[dict[str, Any]] = Field(default_factory=list)
    policy_definitions: list[dict[str, Any]] = Field(default_factory=list)
    options_spec: list[dict[str, Any]] = Field(default_factory=list)
    metric_formulas: dict[str, str] = Field(default_factory=dict)
    ui_metrics_spec: list[dict[str, Any]] = Field(default_factory=list)
    objectives: list[dict[str, Any]] = Field(default_factory=list)
    hard_constraints: list[str] = Field(default_factory=list)
    stress_distributions: list[dict[str, Any]] = Field(default_factory=list)


class SolidifyBlueprintBody(BaseModel):
    name: str | None = None
    industry: str = "企业固化蓝图"
    description: str = ""


@router.get("/decision-blueprints")
async def api_list_decision_blueprints(
    status: str | None = Query(default=None),
    industry: str | None = Query(default=None),
) -> dict[str, Any]:
    rows = _decisions().blueprints.list(status=status, industry=industry)
    return {"count": len(rows), "blueprints": rows}


@router.post("/decision-blueprints")
async def api_create_decision_blueprint(body: CreateDecisionBlueprintBody) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥无权创建全局受管决策蓝图")
    try:
        return _decisions().blueprints.create(body.model_dump(), actor=owner or "operator")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/decision-blueprints/{blueprint_id}")
async def api_delete_decision_blueprint(blueprint_id: str) -> dict[str, Any]:
    _, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥无权删除受管决策蓝图")
    try:
        deleted = _decisions().blueprints.delete(blueprint_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"未找到决策蓝图 `{blueprint_id}`")
    return {"ok": True, "blueprint_id": blueprint_id}


@router.post("/decisions/{decision_id}/solidify-blueprint")
async def api_solidify_decision_blueprint(decision_id: str, body: SolidifyBlueprintBody) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥无权将决策固化为受管企业蓝图")
    try:
        rec = _decisions().logs.get(decision_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_decision_owner(rec)
    try:
        bp = _decisions().blueprints.solidify_from_log(
            rec,
            name=body.name,
            industry=body.industry,
            description=body.description,
            actor=owner or "operator",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "blueprint": bp}


@router.post("/decisions/draft")
async def api_draft_decision(body: DecisionDraftBody) -> dict[str, Any]:
    """从自然语言业务问题、数据源表、受管口径、受管蓝图或问数轮次起草结构化可执行决策模型（支持 Gate 1 定界与十万级向量化仿真）。"""
    from agentlab_harness.decision.composer import draft_decision_from_problem_or_data

    return await draft_decision_from_problem_or_data(
        mode=body.mode,
        problem=body.problem,
        datasource=body.datasource,
        table=body.table,
        metric_keys=body.metric_keys,
        entity_keys=body.entity_keys,
        turn_id=body.turn_id,
        mc_trials=body.mc_trials,
        use_llm=body.use_llm,
        blueprint_id=body.blueprint_id,
        force_draft=body.force_draft,
        blueprint_store=_decisions().blueprints,
    )


@router.get("/decisions/grounding-catalog")
async def api_decision_grounding_catalog(
    turn_id: str | None = Query(default=None, description="可选：问数轮次 ID，用于回显该轮真实查询摘要并给出推荐预选"),
) -> dict[str, Any]:
    """返回当前用户已授权的可视化决策事实绑定目录（受管口径指标、标准业务实体、数据源表、受管口径工作流及可选问数上下文）。"""
    _, is_restr, _ = _current_owner()
    metrics_out: list[dict[str, Any]] = []
    entities_out: list[dict[str, Any]] = []
    datasources_out: list[dict[str, Any]] = []
    calibers_out: list[dict[str, Any]] = []
    turn_context_out: dict[str, Any] | None = None
    try:
        from app.api import deps
        from app.data import catalog as data_catalog
        from app.data.entities import list_entities
        from app.data.semantic_metrics import list_metrics
        from app.db.base import SessionLocal
        from app.db.models import DataSource, Workflow

        principal = deps.current_principal()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_source_ids(db)
            from agentlab_harness.decision.semantics import classify_metric_decisionability

            m_rows = await list_metrics(db, status="enabled")
            for m in m_rows:
                if allowed_sids is not None and m.source_id not in allowed_sids:
                    continue
                cls = classify_metric_decisionability(
                    key=m.key,
                    name=m.name,
                    description=m.description or "",
                    table_name=getattr(m, "table_name", "") or "",
                    unit=m.unit or "",
                )
                metrics_out.append(
                    {
                        "key": m.key,
                        "name": m.name,
                        "unit": m.unit or "",
                        "description": m.description or "",
                        "source_id": m.source_id,
                        "uri": f"metric://{m.key}",
                        "decision_role": cls["decision_role"],
                        "decision_role_label": cls["decision_role_label"],
                        "actionable": cls["actionable"],
                        "dimension": cls["dimension"],
                    }
                )
            metrics_out.sort(key=lambda x: (0 if x.get("actionable", True) else 1, x["name"]))

            e_rows = await list_entities(db)
            for ent in e_rows:
                if allowed_sids is not None:
                    ent_sids = {
                        b.get("source_id")
                        for b in (ent.bindings or [])
                        if isinstance(b, dict) and b.get("source_id")
                    }
                    if ent_sids and not (ent_sids & allowed_sids):
                        continue
                hard_cnt = len(
                    [c for c in (ent.constraint_rules or []) if isinstance(c, dict) and c.get("status") in ("confirmed", "verified")]
                )
                act_cnt = len(
                    [a for a in (ent.action_bindings or []) if isinstance(a, dict) and a.get("status") in ("confirmed", "verified")]
                )
                entities_out.append(
                    {
                        "key": ent.key,
                        "label": ent.label,
                        "description": ent.description or "",
                        "constraint_count": hard_cnt,
                        "action_count": act_cnt,
                        "uri": f"entity://{ent.key}",
                    }
                )

            ds_stmt = select(DataSource).where(DataSource.enabled.is_(True)).order_by(DataSource.name)
            if allowed_sids is not None:
                ds_rows = list(
                    (await db.execute(ds_stmt.where(DataSource.id.in_(sorted(allowed_sids))))).scalars()
                ) if allowed_sids else []
            else:
                ds_rows = list((await db.execute(ds_stmt)).scalars())
            for ds in ds_rows[:30]:
                schema_tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
                cat_map = await data_catalog.read_catalog(db, ds.id)
                tables_list = []
                for tname, tinfo in list(schema_tables.items())[:40]:
                    cols = [
                        str(c.get("name") or "")
                        for c in (tinfo.get("columns") or [])[:30]
                        if isinstance(c, dict) and c.get("name")
                    ]
                    tables_list.append(
                        {
                            "name": tname,
                            "has_catalog": tname in cat_map,
                            "columns": [] if is_restr else cols,
                        }
                    )
                datasources_out.append(
                    {
                        "id": ds.id,
                        "name": ds.name,
                        "kind": ds.kind,
                        "description": ds.description or "",
                        "tables": tables_list,
                    }
                )

            wf_rows = list(
                (
                    await db.execute(
                        select(Workflow)
                        .where(Workflow.published_version.is_not(None))
                        .order_by(Workflow.updated_at.desc())
                        .limit(30)
                    )
                ).scalars()
            )
            for wf in wf_rows:
                nodes = ((wf.graph or {}).get("nodes") or []) if isinstance(wf.graph, dict) else []
                if not any(isinstance(n, dict) and n.get("type") == "metrics" for n in nodes):
                    continue
                if is_restr and not await deps.can_read_workflow(principal, wf.id):
                    continue
                calibers_out.append(
                    {
                        "workflow_id": wf.id,
                        "name": wf.name,
                        "published_version": wf.published_version,
                        "uri": f"caliber://{wf.id}",
                    }
                )

            if turn_id:
                try:
                    from agentlab_harness.decision.composer import inspect_turn_decision_context

                    turn_context_out = await inspect_turn_decision_context(
                        db,
                        turn_id,
                        allowed_sids=allowed_sids,
                    )
                except Exception:  # noqa: BLE001
                    turn_context_out = None
    except ImportError:
        pass

    return {
        "metrics": metrics_out,
        "entities": entities_out,
        "datasources": datasources_out,
        "caliber_workflows": calibers_out,
        "blueprints": _decisions().blueprints.list(status="published"),
        "turn_context": turn_context_out,
    }


@router.post("/decisions/ground-facts")
async def api_ground_decision_facts(body: GroundFactsBody) -> dict[str, Any]:
    """实时解析 `metric://`、`sql://`、`caliber://` 与 `entity://` 引用，返回带 SHA-256 证据链的事实、数据目录防错诊断与本体约束/动作预览。"""
    from agentlab_harness.decision.grounding import fact_grounding_resolver

    res = await fact_grounding_resolver.ground(
        context_refs=body.context_refs,
        fact_bindings=body.fact_bindings,
    )
    return res.model_dump()


@router.post("/decisions/replay")
async def api_replay_decision_policy(body: PolicyReplayRequest) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    report = await _decisions().replay_policy(body, owner=owner if is_restr else None)
    return report.model_dump()


@router.get("/decisions/{decision_id}")
async def api_get_decision(decision_id: str) -> dict[str, Any]:
    from app.api import deps

    try:
        rec = _decisions().logs.get(decision_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    principal = deps.current_principal()
    owner, is_restr, _ = _current_owner()
    if is_restr and (not owner or rec.get("owner") != owner):
        if principal.via != "key":
            assigned_task_id = await _find_assigned_decision_task_id(decision_id)
            if assigned_task_id:
                return {**rec, "assigned_task_id": assigned_task_id}
        raise HTTPException(status_code=403, detail="没有权限访问其他账号或密钥的决策记录")
    return rec


@router.post("/decisions/{decision_id}/simulate", response_model=None)
async def api_simulate_decision(
    decision_id: str,
    body: SimulateDecisionBody,
    background: bool = Query(default=False, description="后台解耦执行有界仿真并立即返回 202 任务单"),
) -> Any:
    try:
        rec = _decisions().logs.get(decision_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_decision_owner(rec)
    if background:
        from app.core.bg_jobs import PlatformJobContext, platform_jobs

        owner, _, _ = _current_owner()
        dec = _decisions()

        async def _run_sim(ctx: PlatformJobContext) -> dict[str, Any]:
            ctx.progress("正在后台执行反事实参数推演与有界 Monte Carlo 压测…", progress_pct=35)
            out = await dec.simulate(
                decision_id,
                assumptions_override=body.assumptions_override,
                policy_overrides=body.policy_overrides,
                hard_constraints=body.hard_constraints,
                simulation_config=body.simulation_config,
                facts_override=body.facts_override,
            )
            return {**out.model_dump(), "_phase": "反事实参数仿真推演已完成"}

        job = platform_jobs.submit(
            kind="harness_decision_simulate",
            title=f"企业决策反事实仿真 · {decision_id}",
            worker=_run_sim,
            owner=owner,
            dedupe_key=f"decision_simulate:{decision_id}",
            href=f"/decisions/{decision_id}",
            initial_phase="已提交后台反事实仿真队列…",
            meta={"decision_id": decision_id},
        )
        return JSONResponse(status_code=202, content=job)
    out = await _decisions().simulate(
        decision_id,
        assumptions_override=body.assumptions_override,
        policy_overrides=body.policy_overrides,
        hard_constraints=body.hard_constraints,
        simulation_config=body.simulation_config,
        facts_override=body.facts_override,
    )
    return out.model_dump()


@router.post("/decisions/{decision_id}/execute")
async def api_execute_decision(decision_id: str, body: DecisionExecutionRequest) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    try:
        rec = _decisions().logs.get(decision_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_decision_owner(rec)

    payload = body.model_dump()
    # HTTP 接口强制采用服务端当前墙钟做 TTL 核验，禁止外部伪造 as_of_timestamp 绕过保质期门禁
    payload["as_of_timestamp"] = None
    if owner and (not payload.get("actor") or payload["actor"] == "operator"):
        payload["actor"] = owner
    # 受限访问密钥禁止直接写回 prod/test 环境，且不得在 L2 上跳过人工签字（shadow 演练除外）
    if is_restr and not payload.get("shadow"):
        if payload.get("environment") in ("prod", "test"):
            raise HTTPException(status_code=403, detail="受限访问密钥不支持直接执行 prod/test 写回，请使用 simulated 演练或走审批待办")
        if payload.get("approved") and (rec.get("autonomy_level") == "L2"):
            raise HTTPException(status_code=403, detail="受限访问密钥不支持直接批准 L2 决策写回，请仅发起审批待办或启用 shadow 演练")
    try:
        res = await _decisions().execute(decision_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return res.model_dump()


@router.post("/decisions/{decision_id}/rollback")
async def api_rollback_decision(decision_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """按逆序执行已生效决策的补偿动作（rollback_capability）并释放资源预占。"""
    from agentlab_harness.decision.schema import DecisionRollbackRequest

    owner, is_restr, _ = _current_owner()
    try:
        rec = _decisions().logs.get(decision_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_decision_owner(rec)
    payload = dict(body or {})
    if owner and not payload.get("actor"):
        payload["actor"] = owner
    if is_restr and payload.get("environment") in ("prod", "test"):
        raise HTTPException(status_code=403, detail="受限访问密钥不支持直接执行 prod/test 补偿回滚")
    try:
        res = await _decisions().rollback(decision_id, DecisionRollbackRequest.model_validate(payload))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return res.model_dump()


@router.get("/decision-logs")
async def api_list_decision_logs(
    method_id: str | None = Query(default=None),
    decision_domain: str | None = Query(default=None),
    status: str | None = Query(default=None),
    include_shadow: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr and not owner:
        return {"count": 0, "logs": []}
    rows = _decisions().logs.list_logs(
        owner=owner if is_restr else None,
        method_id=method_id,
        decision_domain=decision_domain,
        status=status,
        include_shadow=include_shadow,
        limit=limit,
    )
    return {"count": len(rows), "logs": rows}


@router.get("/decision-logs/calibration")
async def api_decision_calibration(method_id: str | None = Query(default=None)) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr and not owner:
        return {"total_decisions": 0, "total_executed": 0, "total_overridden": 0, "override_rate": 0.0, "total_drifted": 0, "override_breakdown": {}, "proposals": []}
    res = _decisions().logs.generate_calibration_proposals(
        method_id=method_id,
        owner=owner if is_restr else None,
    )
    reviews = _decisions().policies.proposal_reviews()
    for p in res.get("proposals") or []:
        if isinstance(p, dict) and p.get("proposal_id") in reviews:
            p["review"] = reviews[p["proposal_id"]]
    return res


class ReviewCalibrationBody(BaseModel):
    status: Literal["accepted", "dismissed"]
    note: str = ""


@router.post("/decision-logs/calibration/{proposal_id}/review")
async def api_review_calibration_proposal(proposal_id: str, body: ReviewCalibrationBody) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥无权审阅或修改全局校准提案状态")
    return _decisions().policies.review_proposal(
        proposal_id,
        status=body.status,
        actor=owner or "operator",
        note=body.note,
    )


class PublishDecisionPolicyBody(BaseModel):
    method_id: str
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    assumptions_override: dict[str, Any] = Field(default_factory=dict)
    note: str = ""
    source_replay_id: str | None = None


class RollbackDecisionPolicyBody(BaseModel):
    policy_version: str


@router.get("/decision-policies")
async def api_list_decision_policies(method_id: str | None = Query(default=None)) -> dict[str, Any]:
    rows = _decisions().policies.list_versions(method_id=method_id)
    return {"count": len(rows), "policies": rows}


@router.post("/decision-policies")
async def api_publish_decision_policy(body: PublishDecisionPolicyBody) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥无权发布全局决策策略版本")
    if _decisions().registry.get(body.method_id) is None:
        raise HTTPException(status_code=404, detail=f"未找到决策方法 `{body.method_id}`")
    try:
        ver = _decisions().policies.publish(
            method_id=body.method_id,
            policy_overrides=body.policy_overrides,
            assumptions_override=body.assumptions_override,
            published_by=owner or "operator",
            note=body.note,
            source_replay_id=body.source_replay_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ver.model_dump()


@router.post("/decision-policies/{method_id}/rollback")
async def api_rollback_decision_policy(method_id: str, body: RollbackDecisionPolicyBody) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr:
        raise HTTPException(status_code=403, detail="受限访问密钥无权回滚全局决策策略版本")
    try:
        ver = _decisions().policies.rollback(
            method_id=method_id,
            target_version=body.policy_version,
            actor=owner or "operator",
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ver.model_dump()


@router.post("/decision-methods/{method_id}/verify-golden")
async def api_verify_decision_method_golden(method_id: str) -> dict[str, Any]:
    try:
        return await _decisions().verify_golden_cases(method_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/decision-logs/{decision_id}/outcome")
async def api_record_decision_outcome(
    decision_id: str,
    body: DecisionOutcomeRequest,
    drift_threshold: float = Query(default=0.10, gt=0.0, le=1.0),
) -> dict[str, Any]:
    owner, _, _ = _current_owner()
    try:
        rec = _decisions().logs.get(decision_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_decision_owner(rec)
    payload = body.model_dump()
    if owner and payload.get("actor") == "system":
        payload["actor"] = owner
    rep = await _decisions().record_outcome(decision_id, payload, drift_threshold=drift_threshold)
    return rep.model_dump()


@router.get("/decision-reservations")
async def api_list_decision_reservations(
    active_only: bool = Query(default=True),
    resource_key: str | None = Query(default=None),
    decision_id: str | None = Query(default=None),
) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr and not owner:
        return {"count": 0, "reservations": []}
    rows = _decisions().contention.list_reservations(
        active_only=active_only,
        resource_key=resource_key,
        decision_id=decision_id,
        owner=owner if is_restr else None,
    )
    return {"count": len(rows), "reservations": rows}


@router.get("/decision-triggers")
async def api_list_decision_triggers(event_type: str | None = Query(default=None)) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr and not owner:
        return {"count": 0, "triggers": []}
    rows = _decisions().triggers.list_triggers(event_type=event_type, owner=owner if is_restr else None)
    return {"count": len(rows), "triggers": rows}


@router.post("/decision-triggers")
async def api_register_decision_trigger(body: DecisionTriggerSpec) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    spec_data = body.model_dump()
    if owner:
        spec_data["owner"] = owner
    elif is_restr:
        raise HTTPException(status_code=403, detail="无法识别当前调用身份，拒绝注册决策触发器")
    try:
        saved = _decisions().triggers.register(spec_data, owner=owner, restrict_owner=is_restr)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return saved.model_dump()


@router.post("/decision-triggers/fire")
async def api_fire_decision_event(body: FireDecisionEventBody) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    return await _decisions().fire_event(
        body.event_type,
        body.payload,
        owner=owner,
        restrict_owner=is_restr,
    )


@router.delete("/decision-triggers/{trigger_id}")
async def api_delete_decision_trigger(trigger_id: str) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    try:
        existing = _decisions().triggers.get(trigger_id)
        if is_restr and existing.owner != owner:
            raise HTTPException(status_code=403, detail="没有权限删除其他账号或密钥的决策触发器")
        return _decisions().triggers.delete(trigger_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# -- 企业决策后台解耦作业（202 提交 + 断连可续传 SSE + 显式取消）-------------


@router.post("/decision-jobs", status_code=202)
async def api_create_decision_job(body: CreateDecisionJobBody) -> dict[str, Any]:
    """提交后台解耦决策作业（evaluate / replay / trigger_fire），立即返回 202 与 job_id，断连或刷新不丢失进度。"""
    owner, is_restr, _ = _current_owner()
    dec = _decisions()
    try:
        if body.kind == "evaluate":
            req_data = dict(body.request or {})
            if not req_data.get("actor") and owner:
                req_data["actor"] = owner
            return dec.jobs.submit_evaluate(dec, req_data, owner=owner, persist=True, seal=True)
        if body.kind == "replay":
            return dec.jobs.submit_replay(dec, dict(body.replay or {}), owner=owner, restrict_owner=is_restr)
        if body.kind == "trigger_fire":
            if not body.event_type.strip():
                raise HTTPException(status_code=422, detail="trigger_fire 作业必须指定 event_type")
            return dec.jobs.submit_trigger_fire(
                dec,
                body.event_type.strip(),
                dict(body.payload or {}),
                owner=owner,
                restrict_owner=is_restr,
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raise HTTPException(status_code=422, detail=f"不支持的决策后台作业类型：{body.kind}")


@router.get("/decision-jobs")
async def api_list_decision_jobs(
    active_only: bool = Query(default=False),
    kind: Literal["evaluate", "replay", "trigger_fire"] | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=150),
) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    if is_restr and not owner:
        return {"count": 0, "active_count": 0, "jobs": []}
    rows = _decisions().jobs.list_jobs(
        owner=owner if is_restr else None,
        active_only=active_only,
        kind=kind,
        limit=limit,
        include_result=False,
    )
    active_n = _decisions().jobs.active_count(owner=owner if is_restr else None)
    return {"count": len(rows), "active_count": active_n, "jobs": rows}


@router.get("/decision-jobs/{job_id}")
async def api_get_decision_job(job_id: str) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    try:
        job = _decisions().jobs.get(job_id, include_result=True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if is_restr and (not owner or job.get("owner") != owner):
        raise HTTPException(status_code=403, detail="没有权限查看其他账号或密钥的决策后台作业")
    return job


@router.post("/decision-jobs/{job_id}/cancel")
async def api_cancel_decision_job(job_id: str) -> dict[str, Any]:
    owner, is_restr, _ = _current_owner()
    try:
        existing = _decisions().jobs.get(job_id, include_result=False)
        if is_restr and (not owner or existing.get("owner") != owner):
            raise HTTPException(status_code=403, detail="没有权限取消其他账号或密钥的决策后台作业")
        return _decisions().jobs.cancel(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/decision-jobs/{job_id}/events")
async def api_stream_decision_job_events(
    job_id: str,
    after_seq: int = Query(default=0, ge=0),
) -> StreamingResponse:
    """可断连重连的企业决策后台作业进度 SSE 流（仅订阅，断开连接绝不取消后台作业）。"""
    owner, is_restr, _ = _current_owner()
    dec = _decisions()
    try:
        initial = dec.jobs.get(job_id, include_result=True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if is_restr and (not owner or initial.get("owner") != owner):
        raise HTTPException(status_code=403, detail="没有权限订阅其他账号或密钥的决策后台作业")

    stream_sid = str(initial.get("stream_session_id") or "")
    bus = dec.bus
    terminal_states = {"succeeded", "failed", "cancelled", "interrupted"}

    async def _job_sse() -> AsyncIterator[str]:
        cursor = int(after_seq)
        yield f"event: decision.job.snapshot\ndata: {json.dumps({'job': initial}, ensure_ascii=False)}\n\n"
        if initial.get("status") in terminal_states:
            return
        try:
            with bus.open_subscription(stream_sid, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        yield f"event: {item.type}\ndata: {json.dumps(item.to_dict(), ensure_ascii=False)}\n\n"
                idle_ticks = 0
                while True:
                    cur_job = dec.jobs.get(job_id, include_result=True)
                    if cur_job.get("status") in terminal_states:
                        for ev in bus.history(stream_sid, after_seq=cursor):
                            cursor = max(cursor, ev.seq)
                            yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                        yield f"event: decision.job.snapshot\ndata: {json.dumps({'job': cur_job}, ensure_ascii=False)}\n\n"
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=0.5)
                        idle_ticks = 0
                        if ev.seq <= cursor:
                            continue
                        cursor = ev.seq
                        yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        idle_ticks += 1
                        if idle_ticks >= 20:
                            idle_ticks = 0
                            yield ": ping\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            return

    return StreamingResponse(
        _job_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# MCP Protocol Bridge (exposes full Harness loop to external MCP agents)
# ---------------------------------------------------------------------------


def mcp_harness_tool_definitions() -> list[dict[str, Any]]:
    """供 `/api/mcp` `tools/list` 发布的完整 Harness 证据闭环原语。"""
    return [
        {
            "name": "harness_open_session",
            "title": "开启 Harness 可追溯会话",
            "description": "创建一个带持久证据台账（Q/A/M）与认知 LSP 护栏的 Harness 会话（支持 explore / governed / architect 模式）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "会话标题"},
                    "mode": {"type": "string", "enum": ["explore", "governed", "architect"], "default": "governed"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_query_grounded",
            "title": "受管查数并生成证据快照 Qn",
            "description": "在 Harness 会话内对数据源执行只读守卫 SQL，自动生成 SHA-256 快照【证据 Qn】并运行数据目录 7 类 SQL 检查与口径等价证明。",
            "inputSchema": {
                "type": "object",
                "required": ["datasource", "sql"],
                "properties": {
                    "session_id": {"type": "string", "description": "可选：已有 Harness 会话 ID；留空自动创建"},
                    "datasource": {"type": "string", "description": "数据源名称"},
                    "sql": {"type": "string", "description": "只读 SELECT / WITH 查询语句"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "harness_verify_draft",
            "title": "核验结论草稿与三档出具契约",
            "description": "对外部 Agent 编写的报告草稿执行单元格引用填值（[[v:Q1.r0.col]]）、裸数字拦截、分析判断词核对与三档出具判定（formal/degraded/withheld）。",
            "inputSchema": {
                "type": "object",
                "required": ["session_id", "draft"],
                "properties": {
                    "session_id": {"type": "string", "description": "关联的 Harness 会话 ID"},
                    "draft": {"type": "string", "description": "含 [[v:Qn.rR.col]] 引用的结论草稿"},
                    "mode": {"type": "string", "enum": ["governed", "explore"], "default": "governed"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "harness_prove_caliber",
            "title": "SQL 与受管口径等价证明",
            "description": "形式化证明候选 SQL 与平台受管语义指标口径是否 AST 语义等价，不等价时返回精确差异列表。",
            "inputSchema": {
                "type": "object",
                "required": ["sql"],
                "properties": {
                    "sql": {"type": "string", "description": "待核验的 SQL"},
                    "datasource": {"type": "string", "description": "可选数据源名称"},
                    "metric_key": {"type": "string", "description": "可选：指定受管语义指标标识 key"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_run",
            "title": "运行完整 Harness 受管问答与封存",
            "description": "一键运行 AgentLab Full Harness（取数 -> 认知 LSP 诊断自愈 -> 引用填值 -> SHA-256 封存），返回可验证结论与 manifest_hash。",
            "inputSchema": {
                "type": "object",
                "required": ["prompt"],
                "properties": {
                    "prompt": {"type": "string", "description": "任务指令，或以 @blind-recompute / @adversary 开头触发专职核查子 Agent"},
                    "session_id": {"type": "string", "description": "可选：续跑的会话 ID"},
                    "mode": {"type": "string", "enum": ["explore", "governed", "architect"], "default": "governed"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_solidify_workflow",
            "title": "将会话固化为受管 DAG 工作流",
            "description": "将 Harness 会话中已查实入账的查询与指标编译固化为带口径卡与三档出具契约的可视化 DAG 工作流。",
            "inputSchema": {
                "type": "object",
                "required": ["session_id", "name"],
                "properties": {
                    "session_id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_verify_seal",
            "title": "核验运行或会话的 SHA-256 封存完整性",
            "description": "重算事件清单哈希并逐一校验所有内容寻址工件字节完整性。",
            "inputSchema": {
                "type": "object",
                "required": ["target_id"],
                "properties": {
                    "target_id": {"type": "string", "description": "Harness session_id（hs_...）或 run_id"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_ontology_inspect",
            "title": "查看对象—关系—事件本体图谱",
            "description": "读取标准业务实体、跨源对象拓扑关系（含探针命中率与扇出风险）、离散事件表绑定与语义指标构成因子图。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_proposed": {"type": "boolean", "default": True},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_ontology_discover",
            "title": "自动发现候选对象关系与事件流并运行实测探针",
            "description": "扫描数据源结构与指标算术闭合，自动发现候选对象拓扑边、离散事件绑定与指标因子，挂载只读 SQL 探针证据并写入 proposed 待确认队列。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "datasource": {"type": "string", "description": "可选：限定数据源名称"},
                    "note": {"type": "string", "description": "可选：扫描重点提示"},
                    "dry_run": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_attribution_investigate",
            "title": "执行四步漏斗自主异动归因",
            "description": "对指定语义指标执行 L0 MAD 门禁、L1 因子拆解、L2 异动实体队列定位与 L3 跨源多跳拓扑穿透及对照组背景噪声事件剪除，返回封存的 ATn 归因证据树。",
            "inputSchema": {
                "type": "object",
                "required": ["metric_key"],
                "properties": {
                    "metric_key": {"type": "string", "description": "语义指标标识 key"},
                    "session_id": {"type": "string", "description": "可选：关联会话 ID；留空自动创建"},
                    "target_period": {"type": "string", "description": "可选：目标期次"},
                    "base_period": {"type": "string", "description": "可选：对比基期"},
                    "max_object_hops": {"type": "integer", "default": 2},
                    "force_drill": {"type": "boolean", "default": False},
                    "mode": {"type": "string", "enum": ["governed", "explore"], "default": "governed"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_list_datasources",
            "title": "列出工作区数据源与目录覆盖状态",
            "description": "返回工作区所有已接入数据源名称、方言类型、只读/脱敏配置与表数量。",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_list_calibers",
            "title": "列出受管语义指标与口径工作流",
            "description": "返回全部启用态语义指标（含公式、时间列、维度）与已发布受管口径卡工作流清单。",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_run_subagent",
            "title": "触发专职核查子 Agent",
            "description": "在指定 Harness 会话上触发 `@blind-recompute`（双盲独立复算）、`@adversary`（反方审稿）、`@cataloger`（目录起草）或 `@investigator`（异动归因）。",
            "inputSchema": {
                "type": "object",
                "required": ["session_id", "subagent"],
                "properties": {
                    "session_id": {"type": "string", "description": "Harness 会话 ID"},
                    "subagent": {
                        "type": "string",
                        "enum": ["blind-recompute", "adversary", "cataloger", "investigator"],
                    },
                    "task": {"type": "string", "description": "可选：子 Agent 核查任务描述"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_ontology_review",
            "title": "审阅确认或驳回本体关系项",
            "description": "确认（confirmed）或驳回（rejected）候选的对象拓扑关系、离散事件流绑定或语义指标因子边。",
            "inputSchema": {
                "type": "object",
                "required": ["subject_kind", "subject_key", "target_kind", "item_id", "status"],
                "properties": {
                    "subject_kind": {"type": "string", "enum": ["entity", "metric"]},
                    "subject_key": {"type": "string"},
                    "target_kind": {
                        "type": "string",
                        "enum": ["binding", "caliber_param", "relation", "event_binding", "action_binding", "constraint_rule", "link"],
                    },
                    "item_id": {"type": "string"},
                    "status": {"type": "string", "enum": ["confirmed", "verified", "rejected"]},
                    "reason": {"type": "string"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_export_proof",
            "title": "导出会话或运行的密码学证据包（proof.json）",
            "description": "导出包含事件序列 SHA-256 哈希、内容寻址工件摘要与 manifest_hash 的完整 JSON 验真证明。",
            "inputSchema": {
                "type": "object",
                "required": ["target_id"],
                "properties": {
                    "target_id": {"type": "string", "description": "Harness session_id（hs_...）或 run_id"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_list_decision_methods",
            "title": "列出已注册的企业决策求解方法（Method-as-Code）",
            "description": "返回所有已注册垂直行业确定性求解器、版本、适用决策域、默认约束与声明式 ui_schema。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "description": "可选：按 decision_domain 过滤"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "harness_evaluate_decision",
            "title": "执行企业决策 7 阶段评估与有界模拟",
            "description": "运行 Stage 1-5 决策状态机、确定性求解、有界模拟与不可行最小修复反推、6 项 Pre-Flight 门禁与 SHA-256 封存，返回标准 DecisionOutput。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "decision_domain": {"type": "string", "description": "决策域（如 manufacturing.order_acceptance）"},
                    "method_id": {"type": "string", "description": "可选：指定版本化方法 ID"},
                    "trigger_event": {"type": "string", "description": "触发事件描述"},
                    "autonomy_level": {"type": "string", "enum": ["L1", "L2", "L3", "L4"]},
                    "facts": {"type": "object", "description": "客观业务事实字典"},
                    "hard_constraints": {"type": "array", "items": {"type": "string"}},
                    "policy_overrides": {"type": "object"},
                    "assumptions_override": {"type": "object"},
                    "simulation_config": {"type": "object"},
                    "shadow": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_simulate_decision",
            "title": "基于已封存决策快照执行无副作用假设推演与压力测试",
            "description": "在不改原记录、不占资源锁的前提下调整假设或策略参数重算方案与违约率。",
            "inputSchema": {
                "type": "object",
                "required": ["decision_id"],
                "properties": {
                    "decision_id": {"type": "string"},
                    "assumptions_override": {"type": "object"},
                    "policy_overrides": {"type": "object"},
                    "simulation_config": {"type": "object"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "harness_execute_decision",
            "title": "执行 Stage 6 分级授权、TTL/TOCTOU 重验与安全写回",
            "description": "按 L1-L4 自动化等级发起审批或护栏内执行，自动核验保质期、实时事实漂移、资源竞争与人工改选原因。",
            "inputSchema": {
                "type": "object",
                "required": ["decision_id"],
                "properties": {
                    "decision_id": {"type": "string"},
                    "option_id": {"type": "string"},
                    "approved": {"type": "boolean", "default": False},
                    "override_reason_code": {"type": "string"},
                    "override_note": {"type": "string"},
                    "live_facts": {"type": "object"},
                    "shadow": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "harness_replay_decision_policy",
            "title": "历史封存决策策略回放（Policy Replay）",
            "description": "在历史封存 DecisionLog 快照上确定性重放候选策略阈值或新版求解器，量化翻转率与净收益差值。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "method_id": {"type": "string"},
                    "decision_domain": {"type": "string"},
                    "policy_overrides": {"type": "object"},
                    "assumptions_override": {"type": "object"},
                    "limit": {"type": "integer", "default": 100},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
    ]


async def dispatch_mcp_harness_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """执行 `harness_*` MCP 工具调用并返回标准 MCP structuredContent。"""
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    def _req_arg(key: str) -> str:
        val = arguments.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            raise ValueError(f"工具 `{name}` 缺少必填参数 `{key}`")
        return str(val)

    owner, is_restr, _ = _current_owner()
    sm = _sm()
    try:
        if name == "harness_open_session":
            rec = sm.create_session(
                title=arguments.get("title"),
                mode=arguments.get("mode") or "governed",
                owner=owner,
            )
            out = {"session_id": rec["id"], "mode": rec["mode"], "title": rec["title"]}
        elif name == "harness_query_grounded":
            ds_arg = _req_arg("datasource")
            sql_arg = _req_arg("sql")
            sid = str(arguments.get("session_id") or "").strip()
            if not sid:
                rec = sm.create_session(title="MCP Grounded Session", mode="governed", owner=owner)
                sid = rec["id"]
            else:
                _assert_session_owner(sm.get_session(sid))
            qres = await sm.run_grounded_query(
                sid,
                datasource=ds_arg,
                sql=sql_arg,
            )
            snap = qres["snapshot"]
            alias = qres["alias"]
            rec = sm.get_session(sid)
            out = {
                "session_id": sid,
                "alias": alias,
                "citation_hint": qres["citation_hint"],
                "columns": snap["columns"],
                "rows": snap["rows"][:50],
                "row_count": snap["row_count"],
                "artifact_sha256": (rec.get("evidence_catalog") or {}).get(alias, {}).get("artifact"),
                "diagnostics": qres["diagnostics"],
            }
        elif name == "harness_verify_draft":
            sid = _req_arg("session_id")
            draft_arg = _req_arg("draft")
            rec = sm.get_session(sid)
            _assert_session_owner(rec)
            rep = diagnose_response(
                raw_text=draft_arg,
                evidence_catalog=rec.get("evidence_catalog") or {},
                mode=str(arguments.get("mode") or "governed"),
                masked_columns=rec.get("masked_columns") or {},
            )
            out = {
                "session_id": sid,
                **rep.to_dict(),
                "repair_prompt": rep.repair_prompt,
            }
        elif name == "harness_prove_caliber":
            out = await api_prove_caliber(
                ProveCaliberBody(
                    sql=_req_arg("sql"),
                    datasource=str(arguments["datasource"]) if arguments.get("datasource") else None,
                    metric_key=str(arguments["metric_key"]) if arguments.get("metric_key") else None,
                )
            )
        elif name == "harness_run":
            prompt_arg = _req_arg("prompt")
            sid = str(arguments.get("session_id") or "").strip()
            mode_arg = arguments.get("mode") or "governed"
            if not sid:
                rec = sm.create_session(mode=mode_arg, owner=owner)
                sid = rec["id"]
            else:
                _assert_session_owner(sm.get_session(sid))
            turn = await sm.run_turn(sid, prompt_arg, mode_override=mode_arg, started_by=owner)
            out = {"session_id": sid, "turn": turn}
        elif name == "harness_solidify_workflow":
            sid = _req_arg("session_id")
            wf_name = _req_arg("name")
            _assert_session_owner(sm.get_session(sid))
            out = await sm.solidify(
                sid,
                name=wf_name,
                description=str(arguments.get("description") or ""),
            )
        elif name == "harness_verify_seal":
            tid = _req_arg("target_id")
            if tid.startswith("hs_"):
                rec = sm.get_session(tid)
                _assert_session_owner(rec)
                if rec.get("latest_run_id"):
                    await _ensure_run_readable(str(rec["latest_run_id"]))
                out = await sm.verify_session(tid)
            else:
                await _ensure_run_readable(tid)
                out = await verify_run_integrity(tid)
        elif name == "harness_ontology_inspect":
            from app.ledger.ontology import build_published_ontology_graph

            inc_p = bool(arguments.get("include_proposed", True))
            async with SessionLocal() as db:
                out = await build_published_ontology_graph(
                    db,
                    include_proposed=False if is_restr else inc_p,
                    restricted=is_restr,
                )
        elif name == "harness_ontology_discover":
            if is_restr:
                raise PermissionError("受限访问密钥或普通使用者账号无权扫描或写入全局业务本体")
            from app.data import entity_discovery

            ds_name = str(arguments.get("datasource") or "").strip()
            async with SessionLocal() as db:
                sids: list[str] | None = None
                if ds_name:
                    ds = (await db.execute(select(DataSource).where(DataSource.name == ds_name))).scalar_one_or_none()
                    if ds is not None:
                        sids = [ds.id]
                out = await entity_discovery.discover_ontology_candidates(
                    db,
                    source_ids=sids,
                    note=str(arguments.get("note") or ""),
                    use_llm=True,
                    auto_apply_proposed=not bool(arguments.get("dry_run", False)),
                    actor=owner or "mcp_discovery",
                )
        elif name == "harness_attribution_investigate":
            m_key = _req_arg("metric_key")
            sid = str(arguments.get("session_id") or "").strip()
            mode_arg = str(arguments.get("mode") or "governed")
            if not sid:
                rec = sm.create_session(
                    title=f"MCP Attribution · {m_key}",
                    mode=mode_arg,  # type: ignore[arg-type]
                    owner=owner,
                )
                sid = rec["id"]
            else:
                _assert_session_owner(sm.get_session(sid))
            turn = await sm.run_attribution(
                sid,
                metric_key=m_key,
                target_period=arguments.get("target_period"),
                base_period=arguments.get("base_period"),
                max_object_hops=arguments.get("max_object_hops"),
                force_drill=bool(arguments.get("force_drill", False)),
                mode_override=mode_arg,  # type: ignore[arg-type]
                started_by=owner or "mcp_client",
            )
            out = {"session_id": sid, "turn": turn}
        elif name == "harness_list_datasources":
            out = await api_list_datasources()
        elif name == "harness_list_calibers":
            out = await api_list_calibers()
        elif name == "harness_run_subagent":
            sid = _req_arg("session_id")
            sub_arg = _req_arg("subagent")
            _assert_session_owner(sm.get_session(sid))
            out = await sm.trigger_subagent(
                sid,
                sub_arg,
                task=arguments.get("task"),
            )
        elif name == "harness_ontology_review":
            out = await api_harness_review_ontology(
                OntologyReviewBody(
                    subject_kind=str(arguments.get("subject_kind") or "entity"),
                    subject_key=_req_arg("subject_key"),
                    target_kind=_req_arg("target_kind"),
                    item_id=_req_arg("item_id"),
                    status=_req_arg("status"),
                    reason=str(arguments.get("reason") or ""),
                )
            )
        elif name == "harness_export_proof":
            tid = _req_arg("target_id")
            if tid.startswith("hs_"):
                rec = sm.get_session(tid)
                _assert_session_owner(rec)
                if rec.get("latest_run_id"):
                    await _ensure_run_readable(str(rec["latest_run_id"]), forbid_raw_proof_for_restricted=True)
                out = await sm.export_proof_json(tid)
            else:
                await _ensure_run_readable(tid, forbid_raw_proof_for_restricted=True)
                out = await build_cryptographic_proof(tid)
        elif name == "harness_list_decision_methods":
            out = await api_list_decision_methods(domain=arguments.get("domain"))
        elif name == "harness_evaluate_decision":
            dec_req = DecisionRequest.model_validate({**arguments, "actor": arguments.get("actor") or owner or "mcp_client"})
            res_out = await _decisions().evaluate(dec_req, persist=True, seal=True, owner=owner)
            out = res_out.model_dump()
        elif name == "harness_simulate_decision":
            did = _req_arg("decision_id")
            _assert_decision_owner(_decisions().logs.get(did))
            sim_out = await _decisions().simulate(
                did,
                assumptions_override=arguments.get("assumptions_override"),
                policy_overrides=arguments.get("policy_overrides"),
                simulation_config=arguments.get("simulation_config"),
            )
            out = sim_out.model_dump()
        elif name == "harness_execute_decision":
            did = _req_arg("decision_id")
            rec = _decisions().logs.get(did)
            _assert_decision_owner(rec)
            exec_args = {k: v for k, v in arguments.items() if k != "decision_id"}
            exec_args["as_of_timestamp"] = None
            exec_args.setdefault("actor", owner or "mcp_client")
            if is_restr and not exec_args.get("shadow"):
                if exec_args.get("environment") in ("prod", "test"):
                    raise PermissionError("受限访问密钥不允许经 MCP 直接执行 prod/test 写回")
                if exec_args.get("approved") and rec.get("autonomy_level") == "L2":
                    raise PermissionError("受限访问密钥不允许经 MCP 直接批准 L2 决策写回")
            exec_out = await _decisions().execute(did, exec_args)
            out = exec_out.model_dump()
        elif name == "harness_replay_decision_policy":
            rep_out = await _decisions().replay_policy(arguments, owner=owner if is_restr else None)
            out = rep_out.model_dump()
        else:
            raise LookupError(f"未知的 Harness MCP 工具：{name}")
    except HTTPException as exc:
        if exc.status_code == 403:
            raise PermissionError(str(exc.detail)) from exc
        if exc.status_code == 404:
            raise LookupError(str(exc.detail)) from exc
        raise ValueError(str(exc.detail)) from exc

    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
        "structuredContent": out,
    }


def serve_daemon(*, host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    """启动无头 Harness Daemon（托管 `/api/harness`、`/api/mcp`、`/api/a2a` 及全套底层引擎）。"""
    import uvicorn

    uvicorn.run("app.main:app", host=host, port=port, reload=reload)
