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
from typing import Any, AsyncIterator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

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
from agentlab_harness.diagnostics import (
    diagnose_response,
    diagnose_sql,
    prove_caliber_equivalence,
)
from agentlab_harness.permission import PermissionDecision, permission_broker
from agentlab_harness.session import session_manager
from agentlab_harness.snapshot import verify_run_integrity
from agentlab_harness.tool import HarnessToolContext, execute_and_record_query

router = APIRouter(prefix="/api/harness", tags=["harness"])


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


@router.get("/status")
async def get_harness_status() -> dict[str, Any]:
    cfg, ws_root, cfg_path = load_config()
    return {
        "version": __version__,
        "workspace_root": str(ws_root),
        "config_path": str(cfg_path) if cfg_path else None,
        "config": cfg.model_dump(),
        "modes": [p.to_dict() for p in AGENT_PROFILES.values()],
        "subagents": [p.to_dict() for p in SUBAGENT_PROFILES.values()],
        "pending_permissions": permission_broker.list_pending(),
        "sessions_count": len(session_manager.list_sessions(limit=200)),
    }


@router.post("/workspace/init")
async def api_workspace_init(body: WorkspaceActionBody) -> dict[str, Any]:
    return init_workspace(body.directory, name=body.name, overwrite=body.overwrite)


@router.post("/workspace/sync")
async def api_workspace_sync(body: WorkspaceActionBody) -> dict[str, Any]:
    from app.db.base import SessionLocal

    async with SessionLocal() as db:
        return await sync_workspace_to_db(db, start_dir=body.directory)


@router.post("/workspace/export")
async def api_workspace_export(body: WorkspaceActionBody) -> dict[str, Any]:
    from app.db.base import SessionLocal

    async with SessionLocal() as db:
        return await export_workspace_from_db(db, start_dir=body.directory)


@router.get("/sessions")
async def api_list_sessions(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return {"sessions": session_manager.list_sessions(limit=limit)}


@router.post("/sessions")
async def api_create_session(body: CreateSessionBody) -> dict[str, Any]:
    return session_manager.create_session(
        title=body.title,
        mode=body.mode,
        model=body.model,
        permissions=body.permissions,
        workspace_dir=body.workspace_dir,
    )


@router.get("/sessions/{session_id}")
async def api_get_session(session_id: str) -> dict[str, Any]:
    try:
        rec = session_manager.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    rec["pending_permissions"] = permission_broker.list_pending(session_id)
    return rec


@router.patch("/sessions/{session_id}")
async def api_update_session(session_id: str, body: UpdateSessionBody) -> dict[str, Any]:
    try:
        return session_manager.update_session(
            session_id,
            mode=body.mode,
            title=body.title,
            model=body.model,
            permissions=body.permissions,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/fork")
async def api_fork_session(session_id: str, body: ForkSessionBody) -> dict[str, Any]:
    try:
        return session_manager.fork_session(session_id, title=body.title)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/turns")
async def api_run_turn(session_id: str, body: RunTurnBody) -> Response:
    from app.api import deps

    try:
        _ = session_manager.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    principal = deps.current_principal()
    actor = principal.username or None

    if not body.stream:
        turn = await session_manager.run_turn(
            session_id,
            body.prompt,
            mode_override=body.mode,
            interactive_permissions=body.interactive_permissions,
            started_by=actor,
        )
        return JSONResponse(turn)

    # SSE 流式执行：实时推送 tool.called / evidence.recorded / diagnostics.published / permission.asked / turn.completed
    last_hist = harness_bus.history(session_id)
    start_seq = last_hist[-1].seq if last_hist else 0

    async def _sse_stream() -> AsyncIterator[str]:
        cursor = start_seq
        task = asyncio.create_task(
            session_manager.run_turn(
                session_id,
                body.prompt,
                mode_override=body.mode,
                interactive_permissions=body.interactive_permissions,
                started_by=actor,
            )
        )
        try:
            with harness_bus.open_subscription(session_id, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        yield f"event: {item.type}\ndata: {json.dumps(item.to_dict(), ensure_ascii=False)}\n\n"
                while True:
                    if task.done():
                        for ev in harness_bus.history(session_id, after_seq=cursor):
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
                        if ev.type in ("turn.completed", "turn.failed"):
                            try:
                                await task
                            except BaseException:  # noqa: BLE001
                                pass
                            break
                    except asyncio.TimeoutError:
                        continue
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:  # noqa: BLE001
                    pass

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
    try:
        _ = session_manager.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not follow:
        events = [e.to_dict() for e in harness_bus.history(session_id, after_seq=after_seq)]
        return JSONResponse({"session_id": session_id, "events": events})

    async def _follow_sse() -> AsyncIterator[str]:
        async for ev in harness_bus.subscribe(session_id, after_seq=after_seq, replay=True):
            yield f"event: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _follow_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/sessions/{session_id}/evidence")
async def api_list_evidence(session_id: str) -> dict[str, Any]:
    try:
        return session_manager.inspect_evidence(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/evidence/{alias}")
async def api_get_evidence_item(session_id: str, alias: str) -> dict[str, Any]:
    try:
        return session_manager.inspect_evidence(session_id, alias)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/permissions/{request_id}")
async def api_reply_permission(
    session_id: str,
    request_id: str,
    body: PermissionReplyBody,
) -> dict[str, Any]:
    _ = session_id
    try:
        return permission_broker.reply(request_id, body.decision, note=body.note)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/subagents/{subagent_name}")
async def api_trigger_subagent(
    session_id: str,
    subagent_name: str,
    body: TriggerSubagentBody,
) -> dict[str, Any]:
    try:
        return await session_manager.trigger_subagent(session_id, subagent_name, task=body.task)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/solidify")
async def api_solidify_session(session_id: str, body: SolidifyBody) -> dict[str, Any]:
    try:
        return await session_manager.solidify(
            session_id,
            name=body.name,
            description=body.description,
            report_template=body.report_template,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/verify")
async def api_verify_session(session_id: str) -> dict[str, Any]:
    try:
        return await session_manager.verify_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/bundle.html")
async def api_export_session_bundle(session_id: str) -> Response:
    try:
        html_page = await session_manager.export_bundle_html(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        html_page,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="harness-{session_id}-bundle.html"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/sessions/{session_id}/proof.json")
async def api_export_session_proof(session_id: str) -> dict[str, Any]:
    try:
        return await session_manager.export_proof_json(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/diagnostics/sql")
async def api_diagnose_sql(body: SqlDiagnosticBody) -> dict[str, Any]:
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    async with SessionLocal() as db:
        ds = (
            await db.execute(
                select(DataSource).where(
                    (DataSource.name == body.datasource) | (DataSource.id == body.datasource)
                )
            )
        ).scalar_one_or_none()
        if ds is None:
            raise HTTPException(status_code=404, detail=f"数据源 `{body.datasource}` 不存在")
        rep = await diagnose_sql(db, alias="LINT", source=ds, sql=body.sql)
    return rep.to_dict()


@router.post("/diagnostics/draft")
async def api_diagnose_draft(body: DraftDiagnosticBody) -> dict[str, Any]:
    evidence_catalog: dict[str, dict[str, Any]] = {}
    masked: dict[str, Any] = {}
    if body.session_id:
        try:
            rec = session_manager.get_session(body.session_id)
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
    ]


async def dispatch_mcp_harness_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """执行 `harness_*` MCP 工具调用并返回标准 MCP structuredContent。"""
    from app.db.base import SessionLocal
    from app.db.models import DataSource

    if name == "harness_open_session":
        rec = session_manager.create_session(
            title=arguments.get("title"),
            mode=arguments.get("mode") or "governed",
        )
        out = {"session_id": rec["id"], "mode": rec["mode"], "title": rec["title"]}
    elif name == "harness_query_grounded":
        sid = str(arguments.get("session_id") or "").strip()
        if sid:
            rec = session_manager.get_session(sid)
        else:
            rec = session_manager.create_session(title="MCP Grounded Session", mode="governed")
            sid = rec["id"]
        cfg, _, _ = load_config()
        ctx = HarnessToolContext(
            session_id=sid,
            turn_id=f"mcp_{uuid.uuid4().hex[:8]}",
            run_id=rec.get("latest_run_id") or uuid.uuid4().hex,
            mode=rec.get("mode") or "governed",
            config=cfg,
            evidence_catalog=dict(rec.get("evidence_catalog") or {}),
            masked_columns=dict(rec.get("masked_columns") or {}),
        )
        alias, snap, diag = await execute_and_record_query(
            ctx,
            datasource_name=str(arguments["datasource"]),
            sql=str(arguments["sql"]),
        )
        rec["evidence_catalog"] = ctx.evidence_catalog
        rec["masked_columns"] = ctx.masked_columns
        session_manager._save(rec)
        out = {
            "session_id": sid,
            "alias": alias,
            "citation_hint": f"[[v:{alias}.r0.{snap['columns'][0]}]]" if snap["columns"] else f"[[table:{alias}]]",
            "columns": snap["columns"],
            "rows": snap["rows"][:50],
            "row_count": snap["row_count"],
            "artifact_sha256": ctx.evidence_catalog[alias]["artifact"],
            "diagnostics": diag.to_dict(),
        }
    elif name == "harness_verify_draft":
        sid = str(arguments["session_id"])
        rec = session_manager.get_session(sid)
        rep = diagnose_response(
            raw_text=str(arguments["draft"]),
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
        ds_name = arguments.get("datasource")
        async with SessionLocal() as db:
            ds = (
                (await db.execute(select(DataSource).where(DataSource.name == str(ds_name)))).scalar_one_or_none()
                if ds_name
                else None
            )
            proof = await prove_caliber_equivalence(
                db,
                source_id=ds.id if ds else None,
                source_kind=ds.kind if ds else "sqlite",
                schema_cache=ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None,
                sql=str(arguments["sql"]),
            )
        out = proof.to_dict()
    elif name == "harness_run":
        sid = str(arguments.get("session_id") or "").strip()
        mode_arg = arguments.get("mode") or "governed"
        if not sid:
            rec = session_manager.create_session(mode=mode_arg)
            sid = rec["id"]
        turn = await session_manager.run_turn(sid, str(arguments["prompt"]), mode_override=mode_arg)
        out = {"session_id": sid, "turn": turn}
    elif name == "harness_solidify_workflow":
        out = await session_manager.solidify(
            str(arguments["session_id"]),
            name=str(arguments["name"]),
            description=str(arguments.get("description") or ""),
        )
    elif name == "harness_verify_seal":
        tid = str(arguments["target_id"])
        if tid.startswith("hs_"):
            out = await session_manager.verify_session(tid)
        else:
            out = await verify_run_integrity(tid)
    else:
        raise LookupError(f"未知的 Harness MCP 工具：{name}")

    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
        "structuredContent": out,
    }


def serve_daemon(*, host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    """启动无头 Harness Daemon（托管 `/api/harness`、`/api/mcp`、`/api/a2a` 及全套底层引擎）。"""
    import uvicorn

    uvicorn.run("app.main:app", host=host, port=port, reload=reload)
