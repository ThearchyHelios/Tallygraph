"""A2A（Agent-to-Agent）跨平台协作协议路由。

实现端点：
- `GET /.well-known/agent.json` 与 `GET /api/a2a/agent-card`：返回标准 A2A `AgentCard`
  （含 `name`、`description`、`url`、`version`、
  `capabilities: {"streaming": False, "pushNotifications": False, "stateTransitionHistory": True}`，
  以及动态汇总的已发布应用、受管工作流与启用态语义指标 `skills` 列表）；
- `POST /api/a2a`（JSON-RPC 2.0）：支持 `tasks/send`（兼容 `message/send`）、`tasks/get` 与 `tasks/cancel`，
  按文本或结构化 `skill_id` 执行语义指标查询或检索工作流正式运行产物，返回标准 A2A `Task` 结构。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
import json
import logging
import re
import threading
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.api import deps
from app.auth.chat_policy import restricted_actor
from app.core.telemetry import record_db_span, start_span
from app.data.entities import list_entities
from app.data.semantic_metrics import (
    MetricInvalid,
    MetricNotFound,
    authorized_metric_source_ids,
    compile_metric_sql,
    get_metric,
)
from app.db.base import SessionLocal, utcnow
from app.db.models import DataSource, Run, Workflow
from app.db.models_apps import App, AppVersion
from app.tally.contracts import Refusal as TallyRefusal
from app.tally.host import gateway as tally
from app.db.models_metrics import SemanticMetric
from app.tools.datasource import QUERY_PREFIX
from app.tools.registry import ToolContext, Versions, build_tools

logger = logging.getLogger(__name__)

router = APIRouter(tags=["a2a"])
well_known_router = APIRouter(tags=["a2a"])

_MAX_TASKS = 2000
_TASK_LOCK = threading.Lock()
_TASKS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_TASK_OWNERS: dict[str, str | None] = {}

_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")

# JSON-RPC 2.0 错误码
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001


def _now_iso() -> str:
    return utcnow().isoformat()


_A2A_LOADED_PATH: str | None = None
_A2A_LOADED_MTIME: int = 0


def _a2a_store_path():
    from app.core.config import settings

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings.data_dir / "a2a_tasks.json"


def _ensure_a2a_loaded() -> None:
    global _A2A_LOADED_PATH, _A2A_LOADED_MTIME
    path = _a2a_store_path()
    key = str(path.resolve())
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = 0
    with _TASK_LOCK:
        if _A2A_LOADED_PATH == key and _A2A_LOADED_MTIME == mtime:
            return
        if _A2A_LOADED_PATH != key:
            _TASKS.clear()
            _TASK_OWNERS.clear()
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                rows = raw.get("tasks") if isinstance(raw, dict) else None
                owners = raw.get("owners") if isinstance(raw, dict) else None
                if isinstance(rows, list):
                    for item in rows[-_MAX_TASKS:]:
                        if isinstance(item, dict) and item.get("id"):
                            tid = str(item["id"])
                            _TASKS[tid] = item
                if isinstance(owners, dict):
                    for k, v in owners.items():
                        if k in _TASKS:
                            _TASK_OWNERS[str(k)] = str(v) if v is not None else None
            except Exception:  # noqa: BLE001
                pass
        _A2A_LOADED_PATH = key
        _A2A_LOADED_MTIME = mtime


def _persist_a2a_locked() -> None:
    global _A2A_LOADED_PATH, _A2A_LOADED_MTIME
    from app.core import atomic

    path = _a2a_store_path()
    payload = {
        "tasks": list(_TASKS.values())[-_MAX_TASKS:],
        "owners": {k: _TASK_OWNERS.get(k) for k in _TASKS},
    }
    try:
        atomic.write_text(path, json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        _A2A_LOADED_PATH = str(path.resolve())
        try:
            _A2A_LOADED_MTIME = path.stat().st_mtime_ns
        except OSError:
            _A2A_LOADED_MTIME = 0
    except Exception:  # noqa: BLE001
        pass


def _store_task(task: dict[str, Any], *, owner: str | None = None) -> dict[str, Any]:
    _ensure_a2a_loaded()
    tid = str(task["id"])
    with _TASK_LOCK:
        _TASKS[tid] = copy.deepcopy(task)
        if owner is not None or tid not in _TASK_OWNERS:
            _TASK_OWNERS[tid] = owner
        _TASKS.move_to_end(tid)
        while len(_TASKS) > _MAX_TASKS:
            old_id, _ = _TASKS.popitem(last=False)
            _TASK_OWNERS.pop(old_id, None)
        _persist_a2a_locked()
    return task


def _get_task(task_id: str) -> dict[str, Any] | None:
    _ensure_a2a_loaded()
    with _TASK_LOCK:
        found = _TASKS.get(task_id)
        return copy.deepcopy(found) if found is not None else None


def _assert_a2a_task_owner(task_id: str) -> None:
    _ensure_a2a_loaded()
    principal = deps.current_principal()
    if not deps.restricted():
        return
    with _TASK_LOCK:
        task_owner = _TASK_OWNERS.get(task_id)
    cur_owner = principal.username or getattr(principal, "user_id", None)
    if task_owner != cur_owner:
        raise PermissionError("没有权限访问或操作其他账号或密钥的 A2A 任务")


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


async def _build_skills() -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    async with SessionLocal() as session:
        principal = deps.current_principal()
        if not principal.username and principal.mode != "off":
            return []
        for op in tally.A2A:
            if tally.permitted(principal, op):
                skills.append({"id": "tally:" + op, "name": "TallyGraph · " + op,
                               "description": tally.COMMANDS[op][1] + " 在 data.arguments 传入参数，任务只保留引用。",
                               "tags": ["semantic", "attribution"], "inputModes": ["application/json"],
                               "outputModes": ["application/json"]})
        is_restricted = deps.restricted() or bool(await restricted_actor(session, principal))
        permitted_sources = await authorized_metric_source_ids(session, principal) if is_restricted else None

        m_stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled").order_by(SemanticMetric.key)
        if permitted_sources is not None:
            if permitted_sources:
                m_stmt = m_stmt.where(SemanticMetric.source_id.in_(permitted_sources))
            else:
                m_stmt = m_stmt.where(SemanticMetric.id == "__none__")
        metrics = list((await session.execute(m_stmt)).scalars())
        for m in metrics:
            aliases = [str(a) for a in (m.aliases or []) if a]
            skills.append(
                {
                    "id": f"metric:{m.key}",
                    "name": m.name,
                    "description": m.description or f"查询语义指标「{m.name}」标准口径数值与趋势。",
                    "tags": ["metric", m.key, *aliases[:6]],
                    "examples": [f"查询 {m.name}", f"{m.name} 2026-10-01 至 2026-10-07"],
                    "inputModes": ["text/plain", "application/json"],
                    "outputModes": ["application/json", "text/plain"],
                }
            )

        from app.apps.access import app_role
        from app.auth import keys

        apps = list(
            (
                await session.execute(
                    select(App)
                    .where(
                        App.published_version.is_not(None),
                        App.status == "active",
                        App.scope == "shared",
                    )
                    .order_by(App.updated_at.desc())
                )
            ).scalars()
        )
        for app_row in apps:
            if not keys.app_allowed(principal, app_row):
                continue
            if is_restricted and await app_role(session, principal, app_row) is None:
                continue
            skills.append(
                {
                    "id": f"app:{app_row.id}",
                    "name": app_row.name,
                    "description": app_row.description or f"已发布业务应用「{app_row.name}」正式结果检索。",
                    "tags": ["app", app_row.name],
                    "examples": [f"查看应用「{app_row.name}」最新正式结果"],
                    "inputModes": ["text/plain", "application/json"],
                    "outputModes": ["application/json", "text/plain"],
                }
            )

        workflows = list(
            (
                await session.execute(
                    select(Workflow).where(Workflow.published_version.is_not(None)).order_by(Workflow.updated_at.desc())
                )
            ).scalars()
        )
        for wf in workflows:
            if is_restricted and not await deps.can_read_workflow(principal, wf.id):
                continue
            skills.append(
                {
                    "id": f"workflow:{wf.id}",
                    "name": wf.name,
                    "description": wf.description or f"受管工作流「{wf.name}」已封存正式运行产物查询。",
                    "tags": ["workflow", wf.name],
                    "examples": [f"获取工作流「{wf.name}」最新封存报告"],
                    "inputModes": ["text/plain", "application/json"],
                    "outputModes": ["application/json", "text/plain"],
                }
            )

        can_harness = (not is_restricted) or (
            principal.via == "key"
            and (
                "protocols.use" in principal.scopes
                or "harness.run" in principal.scopes
                or "harness.read" in principal.scopes
            )
        )
        if can_harness:
            skills.extend(
                [
                    {
                        "id": "harness:governed",
                        "name": "Harness 受管零幻觉分析",
                        "description": "执行完整 AgentLab Full Harness（受管查数、认知 LSP 自愈、单元格引用与 SHA-256 封存）。",
                        "tags": ["harness", "governed", "verified"],
                        "examples": ["核实总营收并出具可验证封存报告"],
                        "inputModes": ["text/plain", "application/json"],
                        "outputModes": ["application/json", "text/plain"],
                    },
                    {
                        "id": "harness:explore",
                        "name": "Harness 敏捷探索分析",
                        "description": "以探索模式快速查数并绑定无歧义数字引用。",
                        "tags": ["harness", "explore"],
                        "examples": ["快速探索各区域订单趋势"],
                        "inputModes": ["text/plain", "application/json"],
                        "outputModes": ["application/json", "text/plain"],
                    },
                    {
                        "id": "harness:attribute",
                        "name": "Harness 四步漏斗异动归因",
                        "description": "对指定语义指标开展 L0–L3 确定性漏斗异动归因与对照组背景噪声事件剪除。",
                        "tags": ["harness", "attribution", "rca"],
                        "examples": ["对指标 gross_revenue 执行异动归因"],
                        "inputModes": ["text/plain", "application/json"],
                        "outputModes": ["application/json", "text/plain"],
                    },
                    {
                        "id": "harness:verify",
                        "name": "Harness 封存完整性验真",
                        "description": "按 session_id 或 run_id 重算事件清单哈希并校验内容寻址工件防篡改完整性。",
                        "tags": ["harness", "verify", "audit"],
                        "examples": ["核验会话封存完整性"],
                        "inputModes": ["application/json", "text/plain"],
                        "outputModes": ["application/json", "text/plain"],
                    },
                    {
                        "id": "harness:decision",
                        "name": "Harness 企业决策智能（DI）评估",
                        "description": "执行 7 阶段企业决策治理状态机、确定性垂直求解、有界模拟、不可行最小修复反推与 SHA-256 封存。",
                        "tags": ["harness", "decision", "di", "simulation"],
                        "examples": ["评估制造业急单接单与报价方案"],
                        "inputModes": ["application/json", "text/plain"],
                        "outputModes": ["application/json", "text/plain"],
                    },
                ]
            )
    return skills


async def _build_agent_card(request: Request) -> dict[str, Any]:
    base = str(request.base_url).rstrip("/")
    skills = await _build_skills()
    return {
        "name": "AgentLab 数据治理与分析 Agent",
        "description": "对外提供受控语义指标标准口径查询、已发布应用与已封存正式运行产物的跨平台 A2A 协作。",
        "url": f"{base}/api/a2a",
        "version": "1.0.0",
        "protocolVersion": "0.2.1",
        "provider": {
            "organization": "AgentLab",
            "url": base,
        },
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "skills": skills,
    }


@well_known_router.get("/.well-known/agent.json")
async def get_well_known_agent_card(request: Request) -> JSONResponse:
    card = await _build_agent_card(request)
    return JSONResponse(card, headers={"Cache-Control": "no-store"})


@router.get("/api/a2a/agent-card")
async def get_agent_card(request: Request) -> JSONResponse:
    card = await _build_agent_card(request)
    return JSONResponse(card, headers={"Cache-Control": "no-store"})


def _extract_message_inputs(params: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """解析入站 message 的文本与结构化 data 部分，返回 (user_text, data_args, normalized_user_message)。"""
    raw_msg = params.get("message") if isinstance(params.get("message"), dict) else {}
    parts = raw_msg.get("parts") if isinstance(raw_msg.get("parts"), list) else []
    texts: list[str] = []
    data_args: dict[str, Any] = {}

    if isinstance(params.get("metadata"), dict):
        data_args.update(params["metadata"])
    for top_key in ("skill_id", "skillId", "metric", "workflow_id", "app_id", "run_id", "date_from", "date_to"):
        if params.get(top_key) is not None and top_key not in data_args:
            data_args[top_key] = params[top_key]

    normalized_parts: list[dict[str, Any]] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        ptype = str(p.get("type") or p.get("kind") or "text")
        if ptype == "text" or ("text" in p and ptype not in ("data", "file")):
            t = str(p.get("text") or "").strip()
            if t:
                texts.append(t)
                normalized_parts.append({"type": "text", "text": t})
        elif ptype == "data" and isinstance(p.get("data"), dict):
            data_args.update(p["data"])
            normalized_parts.append({"type": "data", "data": p["data"]})

    if not normalized_parts and isinstance(params.get("text"), str) and params["text"].strip():
        t = params["text"].strip()
        texts.append(t)
        normalized_parts.append({"type": "text", "text": t})

    joined_text = "\n".join(texts).strip()
    if joined_text and ("date_from" not in data_args and "date_to" not in data_args):
        found_dates = _DATE_RE.findall(joined_text)
        if len(found_dates) >= 2:
            data_args["date_from"], data_args["date_to"] = found_dates[0], found_dates[1]
        elif len(found_dates) == 1:
            data_args["date_from"] = data_args["date_to"] = found_dates[0]

    user_message = {
        "role": str(raw_msg.get("role") or "user"),
        "parts": normalized_parts or [{"type": "text", "text": joined_text}],
    }
    return joined_text, data_args, user_message


async def _execute_metric_skill(metric_ref: str, data_args: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    async with SessionLocal() as session:
        principal = deps.current_principal()
        is_restricted = deps.restricted() or bool(await restricted_actor(session, principal))
        permitted_sources = await authorized_metric_source_ids(session, principal) if is_restricted else None

        row = await get_metric(session, metric_ref)
        if permitted_sources is not None and row.source_id not in permitted_sources:
            raise PermissionError(f"当前账号未获授权访问语义指标「{row.name}」")
        if row.status != "enabled":
            raise ValueError(f"语义指标「{row.name}」当前未启用")

        ds = await session.get(DataSource, row.source_id)
        if ds is None or not ds.enabled:
            raise ValueError(f"指标「{row.name}」关联的数据源未启用")

        entities = await list_entities(session)
        limit = int(data_args.get("limit") or 200)
        sql, alignments = compile_metric_sql(
            row,
            source=ds,
            entities=entities,
            date_from=data_args.get("date_from"),
            date_to=data_args.get("date_to"),
            group_by_date=bool(data_args.get("group_by_date", False)),
            time_grain=data_args.get("time_grain"),
            group_by=list(data_args.get("group_by") or []),
            filters=dict(data_args.get("filters") or {}),
            limit=limit,
        )
        ctx = ToolContext(started_by=principal.username or "a2a_peer", data_versions=Versions.CURRENT)
        built = await build_tools([f"{QUERY_PREFIX}{ds.name}"], ctx, session=session)
        if not built:
            raise ValueError(f"数据源「{ds.name}」查询工具未就绪")

        t0 = time.perf_counter()
        raw_res = await built[0].ainvoke({"sql": sql, "limit": limit})
        record_db_span(
            operation="SELECT",
            db_system=str(ds.kind or "sql"),
            statement=None if is_restricted else sql,
            duration_s=time.perf_counter() - t0,
            source_name=ds.name,
        )

        raw_str = raw_res if isinstance(raw_res, str) else json.dumps(raw_res, ensure_ascii=False, default=str)
        parsed = json.loads(raw_str) if raw_str.lstrip().startswith("{") else {"raw": raw_str}
        if not isinstance(parsed, dict) or "rows" not in parsed:
            raise ValueError(raw_str)

        rows = parsed.get("rows") or []
        cols = parsed.get("columns") or []
        first_val = rows[0][-1] if rows and isinstance(rows[0], list) and rows[0] else None
        unit_suffix = f" {row.unit}" if row.unit else ""
        summary = (
            f"指标「{row.name}（{row.key}）」查询完成，返回 {len(rows)} 行"
            + (f"，首行结果：{first_val}{unit_suffix}" if first_val is not None else "")
        )
        structured = {
            "kind": "metric_result",
            "skill_id": f"metric:{row.key}",
            "metric": {"id": row.id, "key": row.key, "name": row.name, "unit": row.unit or "", "version": row.version},
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "audit": {
                "source_id": ds.id,
                "source_name": ds.name,
                "sql": None if is_restricted else sql,
                "query_artifact": parsed.get("artifact"),
                "entity_alignments": alignments,
            },
        }
        return summary, structured, f"metric-{row.key}"


async def _execute_workflow_or_app_skill(
    target_kind: str,
    target_id: str,
    data_args: dict[str, Any],
) -> tuple[str, dict[str, Any], str]:
    async with SessionLocal() as session:
        principal = deps.current_principal()
        is_restricted = deps.restricted() or bool(await restricted_actor(session, principal))

        wf_ids: list[str] = []
        title_label = target_id
        if target_kind == "app":
            from app.apps.access import app_role
            from app.auth import keys

            app_row = await session.get(App, target_id)
            if app_row is None or app_row.published_version is None or app_row.scope != "shared":
                raise LookupError(f"未找到已发布应用：{target_id}")
            if not keys.app_allowed(principal, app_row):
                raise PermissionError("当前访问密钥无权读取该应用产物")
            if is_restricted and await app_role(session, principal, app_row) is None:
                raise PermissionError("当前账号无权读取该应用产物")
            title_label = app_row.name
            ver = (
                await session.execute(
                    select(AppVersion).where(
                        AppVersion.app_id == app_row.id,
                        AppVersion.version == app_row.published_version,
                    )
                )
            ).scalar_one_or_none()
            for pin in (ver.pins if ver is not None else []) or []:
                if isinstance(pin, dict) and pin.get("workflow_id"):
                    wf_ids.append(str(pin["workflow_id"]))
        else:
            wf = await session.get(Workflow, target_id)
            if wf is None:
                raise LookupError(f"未找到受管工作流：{target_id}")
            if is_restricted and not await deps.can_read_workflow(principal, wf.id):
                raise PermissionError("当前账号无权读取该工作流产物")
            title_label = wf.name
            wf_ids = [wf.id]

        explicit_run_id = str(data_args.get("run_id") or "").strip()
        if explicit_run_id:
            run = await session.get(Run, explicit_run_id)
            if run is None or (wf_ids and run.workflow_id not in wf_ids):
                raise LookupError("未找到对应的已封存正式运行记录")
        elif wf_ids:
            run = (
                await session.execute(
                    select(Run)
                    .where(
                        Run.workflow_id.in_(wf_ids),
                        Run.status == "succeeded",
                        Run.manifest_hash.is_not(None),
                    )
                    .order_by(Run.finished_at.desc(), Run.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        else:
            run = None

        if run is None:
            raise LookupError(f"「{title_label}」暂无已封存的正式运行产物")
        if is_restricted and not await deps.can_read_run(principal, run.id):
            raise PermissionError("当前账号无权读取该次正式运行产物")

        output_copy = dict(run.output or {})
        issuance = output_copy.pop("_issuance", None)
        summary = f"已检索「{title_label}」正式运行产物（运行 #{run.id[:6]}，清单哈希 {(run.manifest_hash or '')[:12]}）。"
        structured = {
            "kind": "formal_run_output",
            "skill_id": f"{target_kind}:{target_id}",
            "run_id": run.id,
            "workflow_id": run.workflow_id,
            "workflow_name": run.workflow_name or title_label,
            "workflow_version": run.version,
            "output": output_copy,
            "audit": {
                "sealed": bool(run.manifest_hash),
                "manifest_hash": run.manifest_hash,
                "manifest_seq": run.manifest_seq,
                "issuance": issuance,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            },
        }
        return summary, structured, f"{target_kind}-{target_id}"


async def _execute_harness_skill(
    action: str,
    user_text: str,
    data_args: dict[str, Any],
) -> tuple[str, dict[str, Any], str]:
    from agentlab_harness.session import get_active_session_manager
    from agentlab_harness.snapshot import verify_run_integrity

    async with SessionLocal() as session:
        principal = deps.current_principal()
        is_restricted = deps.restricted() or bool(await restricted_actor(session, principal))
        if is_restricted:
            if action == "verify":
                can_harness = principal.via == "key" and (
                    "protocols.use" in principal.scopes
                    or "harness.run" in principal.scopes
                    or "harness.read" in principal.scopes
                )
            else:
                can_harness = principal.via == "key" and "harness.run" in principal.scopes
        else:
            can_harness = True
        if not can_harness:
            raise PermissionError("当前账号或访问密钥缺少所需权限（执行类技能需开启 harness.run）")

    sm = get_active_session_manager()
    actor = principal.username or "a2a_peer"

    def _check_sid(sid_val: str) -> None:
        if not sid_val:
            return
        try:
            srec = sm.get_session(sid_val)
        except KeyError as exc:
            raise LookupError(str(exc)) from exc
        if is_restricted and srec.get("owner") != (principal.username or getattr(principal, "user_id", None)):
            raise PermissionError("没有权限访问其他账号或密钥的 Harness 会话")

    if action == "verify":
        target_id = str(data_args.get("session_id") or data_args.get("run_id") or data_args.get("target_id") or user_text).strip()
        if not target_id:
            raise ValueError("harness:verify 需要提供 session_id 或 run_id")
        if target_id.startswith("hs_"):
            _check_sid(target_id)
        elif not await deps.can_read_run(principal, target_id):
            raise PermissionError("没有权限核验该运行")
        res = await sm.verify_session(target_id) if target_id.startswith("hs_") else await verify_run_integrity(target_id)
        summary = f"封存核验{'通过' if res.get('ok') else '未通过'}（目标 {target_id}）。"
        return summary, {"kind": "harness_verify", "skill_id": "harness:verify", **res}, "harness-verify"

    if action == "decision":
        from agentlab_harness.decision import (
            DecisionRequest,
            get_active_decision_engine,
            render_decision_markdown,
        )

        dec_payload: dict[str, Any] = {}
        if isinstance(data_args.get("decision_request"), dict):
            dec_payload.update(data_args["decision_request"])
        else:
            for k in (
                "request_id",
                "decision_domain",
                "method_id",
                "autonomy_level",
                "trigger_event",
                "objectives",
                "hard_constraints",
                "context_refs",
                "facts",
                "fact_timestamps",
                "policy_overrides",
                "assumptions_override",
                "simulation_config",
                "as_of_timestamp",
                "ttl_seconds",
                "shadow",
            ):
                if k in data_args:
                    dec_payload[k] = data_args[k]
        if user_text and not dec_payload.get("trigger_event"):
            dec_payload["trigger_event"] = user_text
        dec_payload.setdefault("actor", actor)
        dec_out = await get_active_decision_engine().evaluate(
            DecisionRequest.model_validate(dec_payload),
            persist=True,
            seal=True,
            owner=actor,
        )
        return (
            render_decision_markdown(dec_out),
            {
                "kind": "harness_decision",
                "skill_id": "harness:decision",
                "decision_id": dec_out.decision_id,
                "status": dec_out.status,
                "recommended_option_id": dec_out.recommended_option_id,
                "run_id": dec_out.run_id,
                "manifest_hash": dec_out.manifest_hash,
                "decision": dec_out.model_dump(),
            },
            f"harness-decision-{dec_out.decision_id}",
        )

    if action == "attribute":
        metric_key = str(data_args.get("metric_key") or data_args.get("metric") or "").strip()
        if not metric_key:
            raise ValueError("harness:attribute 需要提供 metric_key")
        sid = str(data_args.get("session_id") or "").strip()
        if sid:
            _check_sid(sid)
        else:
            sid = sm.create_session(title=f"A2A Attribution · {metric_key}", mode="governed", owner=actor)["id"]
        turn = await sm.run_attribution(
            sid,
            metric_key=metric_key,
            target_period=data_args.get("target_period"),
            base_period=data_args.get("base_period"),
            force_drill=bool(data_args.get("force_drill", False)),
            started_by=actor,
        )
        return (
            str(turn.get("answer") or ""),
            {"kind": "harness_attribution", "skill_id": "harness:attribute", "session_id": sid, "turn": turn},
            f"harness-attribute-{metric_key}",
        )

    eff_mode = "explore" if action == "explore" else ("architect" if action == "architect" else "governed")
    prompt = str(data_args.get("prompt") or user_text).strip()
    if not prompt:
        raise ValueError(f"harness:{action} 需要提供问题或任务文本")
    sid = str(data_args.get("session_id") or "").strip()
    if sid:
        _check_sid(sid)
    else:
        sid = sm.create_session(title=prompt.splitlines()[0][:48], mode=eff_mode, owner=actor)["id"]  # type: ignore[arg-type]
    turn = await sm.run_turn(sid, prompt, mode_override=eff_mode, started_by=actor)  # type: ignore[arg-type]
    return (
        str(turn.get("answer") or ""),
        {
            "kind": "harness_turn",
            "skill_id": f"harness:{eff_mode}",
            "session_id": sid,
            "run_id": turn.get("run_id"),
            "tier": turn.get("tier"),
            "seal": turn.get("seal"),
            "turn": turn,
        },
        f"harness-{eff_mode}",
    )


async def _resolve_and_execute(user_text: str, data_args: dict[str, Any]) -> tuple[str, dict[str, Any], str, str]:
    skill_id = str(data_args.get("skill_id") or data_args.get("skillId") or "").strip()
    if not skill_id:
        if data_args.get("metric"):
            skill_id = f"metric:{data_args['metric']}"
        elif data_args.get("workflow_id"):
            skill_id = f"workflow:{data_args['workflow_id']}"
        elif data_args.get("app_id"):
            skill_id = f"app:{data_args['app_id']}"

    if skill_id.startswith("tally:"):
        op = skill_id.split(":", 1)[1]
        args = data_args.get("arguments")
        if op not in tally.A2A or not isinstance(args, dict):
            raise ValueError("须指定 tally:plan 或 tally:execute，并在 arguments 中提供完整参数。")
        try:
            async with SessionLocal() as session:
                result = await tally.invoke(session, deps.current_principal(), op, args)
            summary = ("已生成计划标识。请使用相同参数预览并核对计划。" if op == "plan" else
                       "已生成原件。请使用当前身份按引用读取结果及更正。")
            return summary, tally.task_projection(op, result), "TallyGraph", skill_id
        except TallyRefusal as exc:
            if exc.status in (401, 403):
                raise PermissionError(exc.message) from None
            raise ValueError(exc.message) from None

    if skill_id.startswith("harness:"):
        h_action = skill_id.split(":", 1)[1].strip() or "governed"
        summary, structured, art_name = await _execute_harness_skill(h_action, user_text, data_args)
        return summary, structured, art_name, skill_id

    if skill_id.startswith("metric:"):
        metric_ref = skill_id.split(":", 1)[1].strip()
        summary, structured, art_name = await _execute_metric_skill(metric_ref, data_args)
        return summary, structured, art_name, skill_id

    if skill_id.startswith("workflow:"):
        wf_id = skill_id.split(":", 1)[1].strip()
        summary, structured, art_name = await _execute_workflow_or_app_skill("workflow", wf_id, data_args)
        return summary, structured, art_name, skill_id

    if skill_id.startswith("app:"):
        app_id = skill_id.split(":", 1)[1].strip()
        summary, structured, art_name = await _execute_workflow_or_app_skill("app", app_id, data_args)
        return summary, structured, art_name, skill_id

    if data_args.get("run_id"):
        async with SessionLocal() as session:
            run = await session.get(Run, str(data_args["run_id"]))
            if run is not None and run.workflow_id:
                summary, structured, art_name = await _execute_workflow_or_app_skill(
                    "workflow", run.workflow_id, data_args
                )
                return summary, structured, art_name, f"workflow:{run.workflow_id}"

    # 自然语言文本匹配已启用指标或已发布工作流 / 应用
    lowered = user_text.lower()
    if lowered:
        async with SessionLocal() as session:
            principal = deps.current_principal()
            is_restricted = deps.restricted() or bool(await restricted_actor(session, principal))
            permitted_sources = await authorized_metric_source_ids(session, principal) if is_restricted else None
            m_stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled").order_by(SemanticMetric.key)
            if permitted_sources is not None:
                if permitted_sources:
                    m_stmt = m_stmt.where(SemanticMetric.source_id.in_(permitted_sources))
                else:
                    m_stmt = m_stmt.where(SemanticMetric.id == "__none__")
            for m in (await session.execute(m_stmt)).scalars():
                candidates = [m.key.lower(), m.name.lower(), *(str(a).lower() for a in (m.aliases or []) if a)]
                if any(c and c in lowered for c in candidates):
                    m_key = m.key
                    break
            else:
                m_key = None

            matched_wf_id: str | None = None
            if m_key is None:
                wfs = list(
                    (await session.execute(select(Workflow).where(Workflow.published_version.is_not(None)))).scalars()
                )
                for wf in wfs:
                    if wf.name and wf.name.lower() in lowered:
                        if not is_restricted or await deps.can_read_workflow(principal, wf.id):
                            matched_wf_id = wf.id
                            break

        if m_key is not None:
            summary, structured, art_name = await _execute_metric_skill(m_key, data_args)
            return summary, structured, art_name, f"metric:{m_key}"
        if matched_wf_id is not None:
            summary, structured, art_name = await _execute_workflow_or_app_skill("workflow", matched_wf_id, data_args)
            return summary, structured, art_name, f"workflow:{matched_wf_id}"

    skills = await _build_skills()
    summary = f"未匹配到指定的指标或受管工作流，当前共有 {len(skills)} 项可用协作技能。"
    structured = {
        "kind": "skill_catalog",
        "available_skills": [{"id": s["id"], "name": s["name"]} for s in skills],
    }
    return summary, structured, "available-skills", "catalog"


#: 正在后台运行的异步 A2A 协作任务映射（支持真正取消而非仅改内存状态）
_A2A_RUNNING_TASKS: dict[str, str] = {}


async def _handle_tasks_send(params: dict[str, Any]) -> dict[str, Any]:
    task_id = str(params.get("id") or uuid.uuid4().hex)
    session_id = str(params.get("sessionId") or params.get("contextId") or uuid.uuid4().hex)
    user_text, data_args, user_message = _extract_message_inputs(params)
    selected = str(data_args.get("skill_id") or data_args.get("skillId") or "").strip()
    if selected.startswith("tally:"):
        # The task store has a different lifetime and audience than the record.
        # Do not persist the user's filters, request key or free-form question.
        user_text = "TallyGraph"
        user_message = {"role": "user", "parts": [{"type": "text", "text": user_text}]}

    principal = deps.current_principal()
    owner = principal.username or getattr(principal, "user_id", None)
    if _get_task(task_id) is not None:
        _assert_a2a_task_owner(task_id)
    cfg = params.get("configuration") if isinstance(params.get("configuration"), dict) else {}
    non_blocking = bool(params.get("async") is True or cfg.get("blocking") is False)

    submitted_ts = _now_iso()
    transitions: list[dict[str, Any]] = [
        {"state": "submitted", "timestamp": submitted_ts},
        {"state": "working", "timestamp": _now_iso()},
    ]

    if non_blocking:
        from app.core.bg_jobs import PlatformJobContext, platform_jobs

        working_task = {
            "id": task_id,
            "sessionId": session_id,
            "status": {
                "state": "working",
                "timestamp": transitions[-1]["timestamp"],
                "message": {"role": "agent", "parts": [{"type": "text", "text": "任务已进入后台执行队列。"}]},
            },
            "artifacts": [],
            "history": [user_message],
            "stateTransitionHistory": list(transitions),
            "metadata": {"stateTransitionHistory": list(transitions)},
        }
        _store_task(working_task, owner=owner)

        async def _run_a2a_bg(ctx: PlatformJobContext) -> dict[str, Any]:
            try:
                ctx.progress("正在后台执行 A2A 跨代理协作任务…", progress_pct=30)
                with start_span("a2a.tasks.send", attributes={"gen_ai.operation.name": "invoke_agent", "a2a.task_id": task_id}):
                    summary, structured, art_name, resolved_skill = await _resolve_and_execute(user_text, data_args)
                ctx.check_cancelled()
                completed_ts = _now_iso()
                agent_message = {"role": "agent", "parts": [{"type": "text", "text": summary}]}
                done_trans = [*transitions, {"state": "completed", "timestamp": completed_ts}]
                done_task = {
                    "id": task_id,
                    "sessionId": session_id,
                    "status": {"state": "completed", "timestamp": completed_ts, "message": agent_message},
                    "artifacts": [
                        {
                            "name": art_name,
                            "index": 0,
                            "parts": [
                                {"type": "text", "text": summary},
                                {"type": "data", "data": structured},
                            ],
                        }
                    ],
                    "history": [user_message, agent_message],
                    "stateTransitionHistory": done_trans,
                    "metadata": {"skill_id": resolved_skill, "stateTransitionHistory": done_trans},
                }
                _store_task(done_task, owner=owner)
                return {"task_id": task_id, "skill_id": resolved_skill, "_phase": f"A2A 协作任务已完成（{resolved_skill}）"}
            except asyncio.CancelledError:
                c_ts = _now_iso()
                c_msg = {"role": "agent", "parts": [{"type": "text", "text": "任务已取消。"}]}
                c_trans = [*transitions, {"state": "canceled", "timestamp": c_ts}]
                _store_task(
                    {
                        **working_task,
                        "status": {"state": "canceled", "timestamp": c_ts, "message": c_msg},
                        "stateTransitionHistory": c_trans,
                        "metadata": {**(working_task.get("metadata") or {}), "stateTransitionHistory": c_trans},
                    },
                    owner=owner,
                )
                raise
            except Exception as exc:  # noqa: BLE001
                f_ts = _now_iso()
                err_text = str(exc) or type(exc).__name__
                f_msg = {"role": "agent", "parts": [{"type": "text", "text": f"任务执行失败：{err_text}"}]}
                f_trans = [*transitions, {"state": "failed", "timestamp": f_ts}]
                _store_task(
                    {
                        **working_task,
                        "status": {"state": "failed", "timestamp": f_ts, "message": f_msg},
                        "stateTransitionHistory": f_trans,
                        "metadata": {**(working_task.get("metadata") or {}), "stateTransitionHistory": f_trans},
                    },
                    owner=owner,
                )
                raise
            finally:
                _A2A_RUNNING_TASKS.pop(task_id, None)

        pjob = platform_jobs.submit(
            kind="a2a_task",
            title=f"A2A 跨代理任务 · {(user_text or task_id)[:28]}",
            worker=_run_a2a_bg,
            owner=owner,
            dedupe_key=f"a2a_task:{task_id}",
            href="/harness",
            initial_phase="已接收异步 A2A 协作任务…",
            meta={"a2a_task_id": task_id, "session_id": session_id},
        )
        _A2A_RUNNING_TASKS[task_id] = str(pjob["job_id"])
        working_task["metadata"]["platform_job_id"] = pjob["job_id"]
        return _store_task(working_task, owner=owner)

    with start_span("a2a.tasks.send", attributes={"gen_ai.operation.name": "invoke_agent", "a2a.task_id": task_id}):
        summary, structured, art_name, resolved_skill = await _resolve_and_execute(user_text, data_args)

    completed_ts = _now_iso()
    agent_message = {
        "role": "agent",
        "parts": [{"type": "text", "text": summary}],
    }
    transitions.append({"state": "completed", "timestamp": completed_ts})
    task = {
        "id": task_id,
        "sessionId": session_id,
        "status": {
            "state": "completed",
            "timestamp": completed_ts,
            "message": agent_message,
        },
        "artifacts": [
            {
                "name": art_name,
                "index": 0,
                "parts": [
                    {"type": "text", "text": summary},
                    {"type": "data", "data": structured},
                ],
            }
        ],
        "history": [user_message, agent_message],
        "stateTransitionHistory": transitions,
        "metadata": {
            "skill_id": resolved_skill,
            "stateTransitionHistory": transitions,
        },
    }
    return _store_task(task, owner=owner)


def _handle_tasks_get(params: dict[str, Any]) -> dict[str, Any]:
    task_id = str(params.get("id") or "").strip()
    if not task_id:
        raise ValueError("缺少任务编号 id")
    task = _get_task(task_id)
    if task is None:
        raise LookupError(f"未找到 A2A 任务：{task_id}")
    _assert_a2a_task_owner(task_id)
    hist_len = params.get("historyLength")
    if isinstance(hist_len, int) and hist_len >= 0 and isinstance(task.get("history"), list):
        task["history"] = task["history"][-hist_len:] if hist_len > 0 else []
    return task


def _handle_tasks_cancel(params: dict[str, Any]) -> dict[str, Any]:
    task_id = str(params.get("id") or "").strip()
    if not task_id:
        raise ValueError("缺少任务编号 id")
    task = _get_task(task_id)
    if task is None:
        raise LookupError(f"未找到 A2A 任务：{task_id}")
    _assert_a2a_task_owner(task_id)
    running_pjob_id = _A2A_RUNNING_TASKS.pop(task_id, None) or (
        str((task.get("metadata") or {}).get("platform_job_id") or "") if isinstance(task.get("metadata"), dict) else ""
    )
    if running_pjob_id:
        try:
            from app.core.bg_jobs import platform_jobs

            platform_jobs.cancel(running_pjob_id)
        except Exception:  # noqa: BLE001
            pass
    canceled_ts = _now_iso()
    cancel_msg = {"role": "agent", "parts": [{"type": "text", "text": "任务已取消。"}]}
    if task.get("status", {}).get("state") != "canceled":
        transitions = list(task.get("stateTransitionHistory") or [])
        transitions.append({"state": "canceled", "timestamp": canceled_ts})
        task["stateTransitionHistory"] = transitions
        if isinstance(task.get("metadata"), dict):
            task["metadata"]["stateTransitionHistory"] = transitions
        task["status"] = {
            "state": "canceled",
            "timestamp": canceled_ts,
            "message": cancel_msg,
        }
        _store_task(task)
    return task


@router.post("/api/a2a")
async def a2a_rpc(request: Request) -> JSONResponse:
    """A2A JSON-RPC 2.0 协作入口。"""
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return JSONResponse(_rpc_error(None, PARSE_ERROR, "请求体不是合法的 JSON"), status_code=400)

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        req_id = payload.get("id") if isinstance(payload, dict) else None
        return JSONResponse(_rpc_error(req_id, INVALID_REQUEST, "无效的 JSON-RPC 2.0 请求"), status_code=400)

    req_id = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    try:
        if method in ("tasks/send", "message/send"):
            return JSONResponse(_rpc_result(req_id, await _handle_tasks_send(params)))
        if method == "tasks/get":
            return JSONResponse(_rpc_result(req_id, _handle_tasks_get(params)))
        if method == "tasks/cancel":
            return JSONResponse(_rpc_result(req_id, _handle_tasks_cancel(params)))
        return JSONResponse(_rpc_error(req_id, METHOD_NOT_FOUND, f"不支持的 A2A 方法：{method}"))
    except (ValueError, MetricInvalid) as exc:
        return JSONResponse(_rpc_error(req_id, INVALID_PARAMS, str(exc)))
    except PermissionError as exc:
        return JSONResponse(_rpc_error(req_id, -32003, str(exc)))
    except (LookupError, MetricNotFound) as exc:
        return JSONResponse(_rpc_error(req_id, TASK_NOT_FOUND, str(exc)))
    except Exception as exc:  # noqa: BLE001
        logger.exception("处理 A2A 请求 %s 失败", method)
        return JSONResponse(_rpc_error(req_id, INTERNAL_ERROR, f"内部处理错误：{type(exc).__name__}"))
