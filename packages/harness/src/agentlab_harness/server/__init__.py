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


class OntologyDiscoverBody(BaseModel):
    datasource: str | None = None
    source_ids: list[str] | None = None
    note: str = ""
    use_llm: bool = True
    dry_run: bool = False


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


@router.post("/sessions/{session_id}/attribute")
async def api_run_session_attribution(
    session_id: str,
    body: RunAttributionBody,
) -> dict[str, Any]:
    from app.api import deps

    principal = deps.current_principal()
    actor = principal.username or None
    try:
        return await session_manager.run_attribution(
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

    async with SessionLocal() as db:
        graph = await build_published_ontology_graph(db, include_proposed=include_proposed)
    rels = graph.get("entity_relations") or []
    evts = graph.get("event_bindings") or []
    mlinks = graph.get("semantic_metric_links") or []
    return {
        **graph,
        "pending_summary": {
            "relations": sum(1 for r in rels if r.get("status") == "proposed"),
            "event_bindings": sum(1 for e in evts if e.get("status") == "proposed"),
            "metric_links": sum(1 for l in mlinks if l.get("status") == "proposed"),
        },
    }


@router.post("/ontology/discover")
async def api_harness_discover_ontology(body: OntologyDiscoverBody) -> dict[str, Any]:
    from app.api import deps
    from app.data import entity_discovery
    from app.db.base import SessionLocal
    from app.db.models import DataSource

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
    elif name == "harness_ontology_inspect":
        from app.ledger.ontology import build_published_ontology_graph

        inc_p = bool(arguments.get("include_proposed", True))
        async with SessionLocal() as db:
            out = await build_published_ontology_graph(db, include_proposed=inc_p)
    elif name == "harness_ontology_discover":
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
                actor="mcp_discovery",
            )
    elif name == "harness_attribution_investigate":
        sid = str(arguments.get("session_id") or "").strip()
        mode_arg = str(arguments.get("mode") or "governed")
        if not sid:
            rec = session_manager.create_session(
                title=f"MCP Attribution · {arguments['metric_key']}",
                mode=mode_arg,  # type: ignore[arg-type]
            )
            sid = rec["id"]
        turn = await session_manager.run_attribution(
            sid,
            metric_key=str(arguments["metric_key"]),
            target_period=arguments.get("target_period"),
            base_period=arguments.get("base_period"),
            max_object_hops=arguments.get("max_object_hops"),
            force_drill=bool(arguments.get("force_drill", False)),
            mode_override=mode_arg,  # type: ignore[arg-type]
            started_by="mcp_client",
        )
        out = {"session_id": sid, "turn": turn}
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
