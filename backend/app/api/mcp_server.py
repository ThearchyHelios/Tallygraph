"""对外暴露的 MCP（Model Context Protocol）Streamable HTTP 服务端路由。

遵循 MCP 2025/2026 Streamable HTTP（JSON-RPC 2.0）规范：
- `POST /api/mcp`：处理 JSON-RPC 2.0 请求、通知与批处理（`initialize`、`ping`、`tools/list`、`tools/call`、
  `resources/list`、`resources/read`），支持 `Mcp-Session-Id` 会话能力协商；
- `GET /api/mcp`：提供 Streamable HTTP SSE 端点流（`text/event-stream`）或服务端能力元数据；
- 动态按当前主体权限列出启用态 `SemanticMetric` 指标查询工具与已发布受管工作流工具；
- `tools/call` 返回带可溯源 SQL 与审计元数据的结构化内容；当必填时间范围或必填输入缺失且客户端支持 `elicitation`
  时，返回标准 `elicitation` 表单 Schema 描述。
"""
from __future__ import annotations

from collections import OrderedDict
import json
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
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
    metric_to_dict,
)
from app.db.base import SessionLocal, utcnow
from app.db.models import DataSource, Run, Workflow, WorkflowVersion
from app.db.models_metrics import SemanticMetric
from app.scheduler.service import input_fields
from app.tally.contracts import Refusal as TallyRefusal
from app.tally.host import gateway as tally
from app.tools.builtin.elicit import build_elicitation_payload
from app.tools.datasource import QUERY_PREFIX
from app.tools.registry import ToolContext, Versions, build_tools

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp", tags=["mcp"])

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"
SESSION_HEADER = "Mcp-Session-Id"
_MAX_SESSIONS = 1024

#: 内存会话表：session_id -> {"elicitation": bool, "protocol": str, "created_at": float}
_SESSIONS: OrderedDict[str, dict[str, Any]] = OrderedDict()

# 标准 JSON-RPC 2.0 错误码
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def _save_session(session_id: str, state: dict[str, Any]) -> None:
    _SESSIONS[session_id] = state
    _SESSIONS.move_to_end(session_id)
    while len(_SESSIONS) > _MAX_SESSIONS:
        _SESSIONS.popitem(last=False)


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


async def _auth_scope(session: Any) -> tuple[deps.Principal, bool, set[str] | None]:
    principal = deps.current_principal()
    is_restricted = deps.restricted() or bool(await restricted_actor(session, principal))
    if is_restricted:
        permitted_sources = await authorized_metric_source_ids(session, principal)
    else:
        permitted_sources = None
    return principal, is_restricted, permitted_sources


_HARNESS_READ_ONLY_MCP_TOOLS = frozenset(
    {
        "harness_verify_draft",
        "harness_prove_caliber",
        "harness_verify_seal",
        "harness_ontology_inspect",
        "harness_list_datasources",
        "harness_list_calibers",
        "harness_export_proof",
        "harness_decision_intake",
        "harness_get_decision",
        "harness_get_worksheet",
        "harness_evaluate_worksheet",
    }
)


def _can_use_harness_mcp(principal: deps.Principal, is_restricted: bool, *, mutating: bool = False) -> bool:
    """判断当前 MCP 调用方是否允许访问 Full Harness 工具与资源（区分只读核验与执行/修改类工具权限）。"""
    if not is_restricted:
        return True
    if principal.via == "key":
        if mutating:
            return "harness.run" in principal.scopes
        return "harness.run" in principal.scopes or "harness.read" in principal.scopes
    return False


def _supports_elicitation(session_id: str | None, params: dict[str, Any], arguments: dict[str, Any]) -> bool:
    if session_id and session_id in _SESSIONS:
        if _SESSIONS[session_id].get("elicitation"):
            return True
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    if meta.get("elicitation") or params.get("elicitation") or params.get("supports_elicitation"):
        return True
    if arguments.get("_elicitation") or arguments.get("supports_elicitation"):
        return True
    return False


def _metric_tool_schema(row: SemanticMetric) -> dict[str, Any]:
    dims = [d for d in (row.dimensions or []) if isinstance(d, dict) and d.get("key")]
    dim_keys = [str(d["key"]) for d in dims]
    filter_props = {
        str(d["key"]): {
            "type": "string",
            "description": f"按维度「{d.get('label') or d['key']}」过滤",
        }
        for d in dims
    }
    props: dict[str, Any] = {
        "date_from": {
            "type": "string",
            "description": "起始业务日期（YYYY-MM-DD）",
        },
        "date_to": {
            "type": "string",
            "description": "结束业务日期（YYYY-MM-DD）",
        },
        "group_by_date": {
            "type": "boolean",
            "default": False,
            "description": "是否按时间序列分组输出趋势",
        },
        "time_grain": {
            "type": "string",
            "enum": ["day", "month", "hour"],
            "description": "时间分组粒度",
        },
        "group_by": {
            "type": "array",
            "items": {"type": "string", **({"enum": dim_keys} if dim_keys else {})},
            "description": "按声明的业务维度下钻分组",
        },
        "filters": {
            "type": "object",
            "properties": filter_props,
            "additionalProperties": True,
            "description": "按业务维度筛选条件",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 1000,
            "default": 200,
            "description": "最大返回行数",
        },
    }
    return {"type": "object", "properties": props}


def _workflow_tool_schema(fields: list[dict[str, Any]]) -> dict[str, Any]:
    input_props: dict[str, Any] = {}
    req_inputs: list[str] = []
    for f in fields:
        fname = str(f.get("name") or "").strip()
        if not fname:
            continue
        input_props[fname] = {"type": "string", "description": f"工作流入口字段「{fname}」"}
        if f.get("required") and f.get("default") in (None, ""):
            req_inputs.append(fname)
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["latest_sealed_run", "get_run", "trigger"],
                "default": "latest_sealed_run",
                "description": "执行动作：读取最近一次已封存正式运行结果、按编号读取正式运行结果或触发受管正式运行",
            },
            "run_id": {
                "type": "string",
                "description": "当 action 为 get_run 时指定正式运行编号",
            },
            "inputs": {
                "type": "object",
                "properties": input_props,
                **({"required": req_inputs} if req_inputs else {}),
                "additionalProperties": True,
                "description": "触发正式运行时的入口参数",
            },
        },
    }


async def _handle_initialize(params: dict[str, Any], existing_session_id: str | None) -> tuple[dict[str, Any], str]:
    requested_proto = str(params.get("protocolVersion") or DEFAULT_PROTOCOL)
    negotiated = requested_proto if requested_proto in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
    client_caps = params.get("capabilities") if isinstance(params.get("capabilities"), dict) else {}
    session_id = existing_session_id or uuid.uuid4().hex
    _save_session(
        session_id,
        {
            "protocol": negotiated,
            "elicitation": "elicitation" in client_caps,
            "client_info": params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {},
            "created_at": time.time(),
        },
    )
    return (
        {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
                "elicitation": {"form": {}},
            },
            "serverInfo": {
                "name": "agentlab-mcp-server",
                "version": "1.0.0",
            },
            "instructions": "AgentLab 语义指标、数据目录与受管工作流 MCP 服务端。",
        },
        session_id,
    )


async def _published_workflows(session: Any, principal: deps.Principal, is_restricted: bool) -> list[tuple[Workflow, dict[str, Any]]]:
    rows = list(
        (
            await session.execute(
                select(Workflow).where(Workflow.published_version.is_not(None)).order_by(Workflow.updated_at.desc())
            )
        ).scalars()
    )
    out: list[tuple[Workflow, dict[str, Any]]] = []
    for wf in rows:
        if is_restricted and not await deps.can_read_workflow(principal, wf.id):
            continue
        ver = (
            await session.execute(
                select(WorkflowVersion).where(
                    WorkflowVersion.workflow_id == wf.id,
                    WorkflowVersion.version == wf.published_version,
                )
            )
        ).scalar_one_or_none()
        graph = ver.graph if ver is not None and isinstance(ver.graph, dict) else (wf.graph or {})
        out.append((wf, graph))
    return out


async def _handle_tools_list() -> dict[str, Any]:
    async with SessionLocal() as session:
        principal, is_restricted, permitted_sources = await _auth_scope(session)
        stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled").order_by(SemanticMetric.key)
        if permitted_sources is not None:
            if permitted_sources:
                stmt = stmt.where(SemanticMetric.source_id.in_(permitted_sources))
            else:
                stmt = stmt.where(SemanticMetric.id == "__none__")
        metrics = list((await session.execute(stmt)).scalars())

        tools: list[dict[str, Any]] = []
        for op, (schema, description) in tally.COMMANDS.items():
            if tally.permitted(principal, op):
                tools.append({"name": "tally_" + op, "title": "TallyGraph · " + op, "description": description,
                              "inputSchema": schema.model_json_schema(),
                              "annotations": {"readOnlyHint": op != "execute", "destructiveHint": False,
                                              "idempotentHint": True}})
        for m in metrics:
            unit_note = f"（单位：{m.unit}）" if m.unit else ""
            desc = f"查询语义指标「{m.name}」{unit_note}。{m.description or ''}".strip()
            tools.append(
                {
                    "name": f"metric__{m.key}",
                    "title": m.name,
                    "description": desc,
                    "inputSchema": _metric_tool_schema(m),
                    "annotations": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": False,
                    },
                }
            )

        if metrics or not is_restricted:
            tools.append(
                {
                    "name": "metric_query",
                    "title": "通用语义指标查询",
                    "description": "按指标标识（key）查询已启用的语义指标标准口径结果。",
                    "inputSchema": {
                        "type": "object",
                        "required": ["metric"],
                        "properties": {
                            "metric": {"type": "string", "description": "语义指标标识 key 或名称"},
                            **_metric_tool_schema(SemanticMetric(key="x", name="x", source_id="s", table_name="t", sql_expression="1"))["properties"],
                        },
                    },
                    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
                }
            )

        workflows = await _published_workflows(session, principal, is_restricted)
        for wf, graph in workflows:
            fields = input_fields(graph)
            tools.append(
                {
                    "name": f"workflow__{wf.id}",
                    "title": wf.name,
                    "description": f"受管工作流「{wf.name}」：查询已封存正式运行结果或按发布版本发起受管运行。",
                    "inputSchema": _workflow_tool_schema(fields),
                    "annotations": {
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "openWorldHint": False,
                    },
                }
            )
        if _can_use_harness_mcp(principal, is_restricted):
            from app.harness import mcp_harness_tool_definitions

            can_mut = _can_use_harness_mcp(principal, is_restricted, mutating=True)
            for td in mcp_harness_tool_definitions():
                if can_mut or str(td.get("name") or "") in _HARNESS_READ_ONLY_MCP_TOOLS:
                    tools.append(td)
        return {"tools": tools}


def _mcp_elicitation_result(question: str, fields: list[dict[str, Any]], *, ambiguity: str) -> dict[str, Any]:
    payload = build_elicitation_payload(question, fields, ambiguity=ambiguity)
    structured = {
        **payload,
        "action": "elicitation/create",
        "message": payload["question"],
    }
    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}],
        "structuredContent": structured,
        "elicitation": {
            "action": "elicitation/create",
            "message": payload["question"],
            "requestedSchema": payload["requestedSchema"],
            "fields": payload["fields"],
        },
    }


async def _call_metric_tool(
    metric_ref: str,
    arguments: dict[str, Any],
    *,
    can_elicit: bool,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        principal, is_restricted, permitted_sources = await _auth_scope(session)
        try:
            row = await get_metric(session, metric_ref)
        except MetricNotFound as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"未找到语义指标：{exc}"}],
            }
        if permitted_sources is not None and row.source_id not in permitted_sources:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"当前账号未获授权访问指标「{row.name}」"}],
            }
        if row.status != "enabled":
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"指标「{row.name}」当前未启用"}],
            }
        ds = await session.get(DataSource, row.source_id)
        if ds is None or not ds.enabled:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"指标「{row.name}」关联的数据源不可用"}],
            }

        date_from = arguments.get("date_from")
        date_to = arguments.get("date_to")
        require_dims = arguments.get("required_dimensions") or []
        missing_dims = [
            d for d in (row.dimensions or [])
            if isinstance(d, dict)
            and (d.get("required") or d.get("key") in require_dims)
            and d.get("key") not in (arguments.get("filters") or {})
            and d.get("key") not in (arguments.get("group_by") or [])
        ]

        if can_elicit and not arguments.get("skip_elicitation"):
            has_date_col = bool(str(row.date_column or "").strip())
            missing_date = has_date_col and not date_from and not date_to and not arguments.get("all_time")
            if missing_date or missing_dims:
                elicit_fields: list[dict[str, Any]] = []
                if missing_date:
                    elicit_fields.append(
                        {
                            "name": "date_range",
                            "label": f"「{row.name}」统计日期区间",
                            "type": "date_range",
                            "options": [
                                {"value": "yesterday", "label": "昨天"},
                                {"value": "last_7_days", "label": "近 7 天"},
                                {"value": "this_month", "label": "本月"},
                            ],
                            "required": True,
                        }
                    )
                for dim in missing_dims:
                    elicit_fields.append(
                        {
                            "name": str(dim.get("key") or "dimension"),
                            "label": str(dim.get("label") or dim.get("key") or "业务维度"),
                            "type": "select",
                            "options": list(dim.get("options") or []),
                            "required": True,
                        }
                    )
                return _mcp_elicitation_result(
                    f"查询指标「{row.name}」前请确认时间范围或维度筛选条件：",
                    elicit_fields,
                    ambiguity="time_range" if missing_date else "dimension",
                )

        entities = await list_entities(session)
        limit = int(arguments.get("limit") or 200)
        try:
            sql, alignments = compile_metric_sql(
                row,
                source=ds,
                entities=entities,
                date_from=date_from,
                date_to=date_to,
                group_by_date=bool(arguments.get("group_by_date", False)),
                time_grain=arguments.get("time_grain"),
                group_by=list(arguments.get("group_by") or []),
                filters=dict(arguments.get("filters") or {}),
                limit=limit,
            )
        except MetricInvalid as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"指标参数校验未通过：{exc}"}],
            }

        actor_name = principal.username or "mcp_client"
        ctx = ToolContext(started_by=actor_name, data_versions=Versions.CURRENT)
        query_tool_name = f"{QUERY_PREFIX}{ds.name}"
        built = await build_tools([query_tool_name], ctx, session=session)
        if not built:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"数据源「{ds.name}」查询工具未就绪"}],
            }

        t0 = time.perf_counter()
        raw_res = await built[0].ainvoke({"sql": sql, "limit": limit})
        elapsed_s = time.perf_counter() - t0
        record_db_span(
            operation="SELECT",
            db_system=str(ds.kind or "sql"),
            statement=None if is_restricted else sql,
            duration_s=elapsed_s,
            source_name=ds.name,
        )

        raw_str = raw_res if isinstance(raw_res, str) else json.dumps(raw_res, ensure_ascii=False, default=str)
        try:
            parsed = json.loads(raw_str) if raw_str.lstrip().startswith("{") else {"raw": raw_str}
        except ValueError:
            parsed = {"raw": raw_str}

        if not isinstance(parsed, dict) or ("rows" not in parsed and "raw" in parsed):
            return {
                "isError": True,
                "content": [{"type": "text", "text": raw_str}],
            }

        structured = {
            "kind": "metric_result",
            "metric": {
                "id": row.id,
                "key": row.key,
                "name": row.name,
                "unit": row.unit or "",
                "version": int(row.version or 1),
            },
            "columns": parsed.get("columns") or [],
            "rows": parsed.get("rows") or [],
            "row_count": parsed.get("row_count", len(parsed.get("rows") or [])),
            "truncated": bool(parsed.get("truncated", False)),
            "audit": {
                "source_id": ds.id,
                "source_name": ds.name,
                "table_name": None if is_restricted else row.table_name,
                "sql": None if is_restricted else sql,
                "query_artifact": parsed.get("artifact"),
                "entity_alignments": alignments,
                "queried_at": utcnow().isoformat(),
            },
        }
        return {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}],
            "structuredContent": structured,
        }


async def _call_workflow_tool(
    workflow_id: str,
    arguments: dict[str, Any],
    *,
    can_elicit: bool,
) -> dict[str, Any]:
    action = str(arguments.get("action") or "latest_sealed_run")
    async with SessionLocal() as session:
        principal, is_restricted, _ = await _auth_scope(session)
        wf = await session.get(Workflow, workflow_id)
        if wf is None or wf.published_version is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": "未找到已发布的受管工作流"}],
            }
        if is_restricted and not await deps.can_read_workflow(principal, wf.id):
            return {
                "isError": True,
                "content": [{"type": "text", "text": "当前账号未获授权访问该工作流"}],
            }

        if action == "trigger":
            ver = (
                await session.execute(
                    select(WorkflowVersion).where(
                        WorkflowVersion.workflow_id == wf.id,
                        WorkflowVersion.version == wf.published_version,
                    )
                )
            ).scalar_one_or_none()
            graph = ver.graph if ver is not None and isinstance(ver.graph, dict) else (wf.graph or {})
            declared = input_fields(graph)
            provided = dict(arguments.get("inputs") or {})
            missing = [
                f for f in declared
                if f.get("required") and f.get("default") in (None, "") and f["name"] not in provided
            ]
            if missing and can_elicit:
                return _mcp_elicitation_result(
                    f"发起受管工作流「{wf.name}」前请补充必填入口参数：",
                    [
                        {"name": f["name"], "label": f["name"], "type": "text", "options": [], "required": True}
                        for f in missing
                    ],
                    ambiguity="general",
                )
            if is_restricted:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": "受限读者账号仅可读取已封存正式运行结果，不能直接触发运行"}],
                }
            from app.engine.launch import LaunchRefused, launch_run

            try:
                run = await launch_run(
                    session,
                    workflow_id=wf.id,
                    run_class="formal",
                    input_payload=provided,
                    actor=principal.username or "mcp_client",
                    origin_kind="mcp",
                    origin={"protocol": "mcp"},
                )
            except LaunchRefused as exc:
                return {"isError": True, "content": [{"type": "text", "text": exc.message}]}
            structured = {
                "kind": "workflow_triggered",
                "workflow_id": wf.id,
                "workflow_name": wf.name,
                "workflow_version": wf.published_version,
                "run_id": run.id,
                "status": run.status,
            }
            return {
                "isError": False,
                "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}],
                "structuredContent": structured,
            }

        target_run_id = str(arguments.get("run_id") or "").strip()
        if target_run_id:
            run = await session.get(Run, target_run_id)
            if run is None or run.workflow_id != wf.id:
                return {"isError": True, "content": [{"type": "text", "text": "未找到对应的工作流正式运行记录"}]}
        else:
            run = (
                await session.execute(
                    select(Run)
                    .where(
                        Run.workflow_id == wf.id,
                        Run.run_class == "formal",
                        Run.status == "succeeded",
                        Run.manifest_hash.is_not(None),
                    )
                    .order_by(Run.finished_at.desc(), Run.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if run is None:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": f"工作流「{wf.name}」暂无已封存的正式运行结果"}],
                }

        if is_restricted and not await deps.can_read_run(principal, run.id):
            return {"isError": True, "content": [{"type": "text", "text": "当前账号无权读取该次运行结果"}]}

        raw_out = dict(run.output or {})
        issuance = raw_out.pop("_issuance", None)
        structured = {
            "kind": "sealed_run_result",
            "workflow_id": wf.id,
            "workflow_name": wf.name,
            "run_id": run.id,
            "workflow_version": run.version,
            "status": run.status,
            "output": raw_out,
            "audit": {
                "sealed": bool(run.manifest_hash),
                "manifest_hash": run.manifest_hash,
                "manifest_seq": run.manifest_seq,
                "issuance": issuance,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            },
        }
        return {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}],
            "structuredContent": structured,
        }


async def _handle_tools_call(params: dict[str, Any], session_id: str | None) -> dict[str, Any]:
    name = str(params.get("name") or "").strip()
    if not name:
        raise ValueError("缺少工具名称 name")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    can_elicit = _supports_elicitation(session_id, params, arguments)

    with start_span("mcp.tools.call", attributes={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}):
        if name.startswith("tally_"):
            op = name.removeprefix("tally_")
            try:
                async with SessionLocal() as session:
                    result = await tally.invoke(session, deps.current_principal(), op, arguments)
                return {"isError": False, "structuredContent": result,
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
            except TallyRefusal as exc:
                return {"isError": True, "structuredContent": exc.wire(),
                        "content": [{"type": "text", "text": exc.message}]}
        if name == "metric_query":
            metric_ref = str(arguments.get("metric") or arguments.get("metric_key") or "").strip()
            if not metric_ref:
                raise ValueError("metric_query 缺少必填参数 metric")
            return await _call_metric_tool(metric_ref, arguments, can_elicit=can_elicit)
        if name.startswith("metric__"):
            return await _call_metric_tool(name[len("metric__"):], arguments, can_elicit=can_elicit)
        if name.startswith("workflow__"):
            return await _call_workflow_tool(name[len("workflow__"):], arguments, can_elicit=can_elicit)
        if name.startswith("harness_"):
            async with SessionLocal() as session:
                principal, is_restricted, _ = await _auth_scope(session)
            is_mutating = name not in _HARNESS_READ_ONLY_MCP_TOOLS
            if name == "harness_ontology_discover" and bool(arguments.get("dry_run", False)):
                is_mutating = False
            if not _can_use_harness_mcp(principal, is_restricted, mutating=is_mutating):
                msg = (
                    "当前访问密钥缺少 harness.run 权限，无法执行写入或触发类 Harness 工具"
                    if is_mutating and principal.via == "key"
                    else "受限角色无权调用完整的 Harness 编排与核验工具"
                )
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": msg}],
                }
            if is_restricted and name in ("harness_ontology_review", "harness_solidify_workflow"):
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": "受限访问密钥不支持直接修改全局本体状态或发布工作流"}],
                }
            from app.harness import dispatch_mcp_harness_tool

            return await dispatch_mcp_harness_tool(name, arguments)
        raise LookupError(f"未知的 MCP 工具：{name}")


def _source_catalog_summary(ds: DataSource, *, restricted: bool) -> dict[str, Any]:
    cache = ds.schema_cache if isinstance(ds.schema_cache, dict) else {}
    raw_tables = cache.get("tables") if isinstance(cache.get("tables"), dict) else {}
    tables_summary: list[dict[str, Any]] = []
    for tname, tinfo in raw_tables.items():
        if not isinstance(tinfo, dict):
            continue
        cols = tinfo.get("columns") if isinstance(tinfo.get("columns"), list) else []
        tables_summary.append(
            {
                "table": None if restricted else tname,
                "title": tinfo.get("title") or tinfo.get("comment") or tname,
                "grain": tinfo.get("grain") or "",
                "column_count": len(cols),
                "columns": [
                    {
                        "name": c.get("label") or c.get("name") if restricted else c.get("name"),
                        "label": c.get("label") or c.get("comment") or "",
                        "type": c.get("type") or "",
                    }
                    for c in cols[:80]
                    if isinstance(c, dict)
                ],
            }
        )
    return {
        "source_id": ds.id,
        "name": ds.name,
        "type": ds.kind,
        "description": ds.description or "",
        "table_count": len(tables_summary),
        "tables": tables_summary,
    }


async def _handle_resources_list() -> dict[str, Any]:
    async with SessionLocal() as session:
        principal, is_restricted, permitted_sources = await _auth_scope(session)
        ds_stmt = select(DataSource).where(DataSource.enabled.is_(True)).order_by(DataSource.name)
        m_stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled").order_by(SemanticMetric.key)
        if permitted_sources is not None:
            if permitted_sources:
                ds_stmt = ds_stmt.where(DataSource.id.in_(permitted_sources))
                m_stmt = m_stmt.where(SemanticMetric.source_id.in_(permitted_sources))
            else:
                ds_stmt = ds_stmt.where(DataSource.id == "__none__")
                m_stmt = m_stmt.where(SemanticMetric.id == "__none__")
        sources = list((await session.execute(ds_stmt)).scalars())
        metrics = list((await session.execute(m_stmt)).scalars())

        resources: list[dict[str, Any]] = [
            {
                "uri": "agentlab://catalog/summary",
                "name": "数据目录总览",
                "description": "当前账号获授权访问的数据源与语义指标目录摘要。",
                "mimeType": "application/json",
            }
        ]
        if _can_use_harness_mcp(principal, is_restricted):
            resources.extend(
                [
                    {
                        "uri": "agentlab://harness/status",
                        "name": "Harness 运行时状态",
                        "description": "AgentLab Full Harness 版本、模式、子 Agent、工具数与协议端点状态。",
                        "mimeType": "application/json",
                    },
                    {
                        "uri": "agentlab://harness/ontology",
                        "name": "对象—关系—事件本体图谱",
                        "description": "当前工作区的标准业务实体、跨源对象关系、离散事件绑定与语义指标因子拓扑。",
                        "mimeType": "application/json",
                    },
                ]
            )
        for ds in sources:
            resources.append(
                {
                    "uri": f"agentlab://catalog/source/{ds.id}",
                    "name": f"数据目录：{ds.name}",
                    "description": ds.description or f"数据源「{ds.name}」的表结构与业务语义目录。",
                    "mimeType": "application/json",
                }
            )
        for m in metrics:
            resources.append(
                {
                    "uri": f"agentlab://metrics/{m.key}",
                    "name": f"指标口径：{m.name}",
                    "description": m.description or f"语义指标「{m.name}（{m.key}）」的标准定义与维度。",
                    "mimeType": "application/json",
                }
            )
        return {"resources": resources}


async def _handle_resources_read(params: dict[str, Any]) -> dict[str, Any]:
    uri = str(params.get("uri") or "").strip()
    if not uri:
        raise ValueError("缺少资源 URI")
    async with SessionLocal() as session:
        principal, is_restricted, permitted_sources = await _auth_scope(session)
        if uri == "agentlab://harness/status":
            if not _can_use_harness_mcp(principal, is_restricted):
                raise PermissionError("当前账号无权读取 Harness 运行时状态")
            from agentlab_harness.server import get_harness_status

            payload = await get_harness_status()
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(payload, ensure_ascii=False),
                    }
                ]
            }

        if uri == "agentlab://harness/ontology":
            if not _can_use_harness_mcp(principal, is_restricted):
                raise PermissionError("当前账号无权读取对象本体图谱")
            from app.ledger.ontology import build_published_ontology_graph

            payload = await build_published_ontology_graph(
                session,
                include_proposed=not is_restricted,
                restricted=is_restricted,
            )
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(payload, ensure_ascii=False),
                    }
                ]
            }

        if uri == "agentlab://catalog/summary":
            ds_stmt = select(DataSource).where(DataSource.enabled.is_(True)).order_by(DataSource.name)
            m_stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled").order_by(SemanticMetric.key)
            if permitted_sources is not None:
                if permitted_sources:
                    ds_stmt = ds_stmt.where(DataSource.id.in_(permitted_sources))
                    m_stmt = m_stmt.where(SemanticMetric.source_id.in_(permitted_sources))
                else:
                    ds_stmt = ds_stmt.where(DataSource.id == "__none__")
                    m_stmt = m_stmt.where(SemanticMetric.id == "__none__")
            sources = list((await session.execute(ds_stmt)).scalars())
            metrics = list((await session.execute(m_stmt)).scalars())
            payload: dict[str, Any] = {
                "sources": [_source_catalog_summary(ds, restricted=is_restricted) for ds in sources],
                "metrics": [metric_to_dict(m, restricted=is_restricted) for m in metrics],
            }
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(payload, ensure_ascii=False),
                    }
                ]
            }

        if uri.startswith("agentlab://catalog/source/"):
            source_id = uri[len("agentlab://catalog/source/"):].strip()
            ds = await session.get(DataSource, source_id)
            if ds is None or not ds.enabled:
                raise LookupError(f"未找到数据源目录：{source_id}")
            if permitted_sources is not None and ds.id not in permitted_sources:
                raise PermissionError("当前账号无权读取该数据源目录")
            payload = _source_catalog_summary(ds, restricted=is_restricted)
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(payload, ensure_ascii=False),
                    }
                ]
            }

        if uri.startswith("agentlab://metrics/"):
            mkey = uri[len("agentlab://metrics/"):].strip()
            try:
                m = await get_metric(session, mkey)
            except MetricNotFound as exc:
                raise LookupError(str(exc)) from exc
            if permitted_sources is not None and m.source_id not in permitted_sources:
                raise PermissionError("当前账号无权读取该指标定义")
            ds = await session.get(DataSource, m.source_id)
            payload = metric_to_dict(m, source_name=ds.name if ds else "", restricted=is_restricted)
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(payload, ensure_ascii=False),
                    }
                ]
            }

    raise LookupError(f"未知的资源 URI：{uri}")


_MCP_PROMPTS: tuple[dict[str, Any], ...] = (
    {
        "name": "governed_analysis",
        "title": "受管零幻觉数据分析",
        "description": "按 AgentLab Full Harness 受管规程取数、通过认知 LSP 检查并用 [[v:Qn.rR.col]] 引用出具结论。",
        "arguments": [
            {"name": "question", "description": "待分析的业务问题", "required": True},
            {"name": "datasource", "description": "可选：优先查询的数据源名称", "required": False},
        ],
    },
    {
        "name": "anomaly_attribution",
        "title": "四步漏斗指标异动归因",
        "description": "对指定语义指标执行 L0 MAD 门禁、L1 因子拆解、L2 异动队列与 L3 对照组事件富集剪除。",
        "arguments": [
            {"name": "metric_key", "description": "语义指标 key", "required": True},
            {"name": "target_period", "description": "可选：异动目标期次（YYYY-MM-DD）", "required": False},
        ],
    },
    {
        "name": "caliber_audit",
        "title": "SQL 口径等价审计",
        "description": "静态检查 SQL 是否违反数据目录 7 类约束并形式化证明是否与受管语义指标等价。",
        "arguments": [
            {"name": "sql", "description": "待审查的 SQL 查询", "required": True},
            {"name": "metric_key", "description": "可选：目标受管指标 key", "required": False},
        ],
    },
    {
        "name": "blind_recompute",
        "title": "双盲独立复算对账",
        "description": "隔离原查询独立复算并对账数值与 SQL AST 等价性。",
        "arguments": [
            {"name": "question", "description": "需要双盲独立复算的业务问题", "required": True},
            {"name": "session_id", "description": "可选：待复核的 Harness 会话 ID", "required": False},
        ],
    },
)


async def _handle_prompts_list() -> dict[str, Any]:
    return {"prompts": list(_MCP_PROMPTS)}


async def _handle_prompts_get(params: dict[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "").strip()
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if name == "governed_analysis":
        q = str(args.get("question") or "").strip()
        if not q:
            raise ValueError("governed_analysis 缺少必填参数 question")
        ds_hint = f"（优先核查数据源 `{args['datasource']}`）" if args.get("datasource") else ""
        text = (
            f"请严格遵循 AgentLab 受管出具规程回答问题：{q}{ds_hint}\n"
            "步骤：1) 调用 `harness_open_session(mode='governed')`；"
            "2) 调用 `harness_query_grounded` 获取只读证据快照 Qn；"
            "3) 使用 `[[v:Qn.rR.col]]` 撰写报告并调用 `harness_verify_draft` 确认通过零裸数字门禁。"
        )
        return {
            "description": "受管零幻觉数据分析工作流提示模板",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    if name == "anomaly_attribution":
        mk = str(args.get("metric_key") or "").strip()
        if not mk:
            raise ValueError("anomaly_attribution 缺少必填参数 metric_key")
        tp = f"，目标期次 `{args['target_period']}`" if args.get("target_period") else ""
        text = (
            f"请调用 `harness_attribution_investigate(metric_key='{mk}')` 对指标 `{mk}` 开展四步漏斗异动归因{tp}。\n"
            "注意：严格区分富集异常事件与已被正常对照组剪除的背景噪声事件，严禁将背景噪声表述为异动成因。"
        )
        return {
            "description": "四步漏斗异动归因提示模板",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    if name == "caliber_audit":
        sql_text = str(args.get("sql") or "").strip()
        if not sql_text:
            raise ValueError("caliber_audit 缺少必填参数 sql")
        mk = str(args.get("metric_key") or "").strip()
        mk_note = f"并与受管口径 `{mk}` 进行等价性比对" if mk else "并与同源全部启用态受管口径逐一比对"
        text = (
            f"请调用 `harness_prove_caliber` 审查以下 SQL {mk_note}：\n```sql\n{sql_text}\n```"
        )
        return {
            "description": "SQL 与受管口径形式化等价审计提示模板",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    if name == "blind_recompute":
        q = str(args.get("question") or "").strip()
        if not q:
            raise ValueError("blind_recompute 缺少必填参数 question")
        sid = str(args.get("session_id") or "").strip()
        if sid:
            text = f"请在会话 `{sid}` 上调用 `harness_run_subagent(session_id='{sid}', subagent='blind-recompute', task='{q}')` 执行双盲复算并汇报 SQL AST 与结果对账差异。"
        else:
            text = f"请调用 `harness_run(prompt='@blind-recompute {q}', mode='governed')` 独立双盲复算并输出可追溯证据。"
        return {
            "description": "双盲独立复算提示模板",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    raise LookupError(f"未知的 MCP 提示模板：{name}")


async def _dispatch_one(
    item: Any,
    session_id: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(item, dict) or item.get("jsonrpc") != "2.0":
        req_id = item.get("id") if isinstance(item, dict) else None
        return _rpc_error(req_id, INVALID_REQUEST, "无效的 JSON-RPC 2.0 请求对象"), session_id

    method = item.get("method")
    if not isinstance(method, str) or not method:
        return _rpc_error(item.get("id"), INVALID_REQUEST, "缺少方法名 method"), session_id

    is_notification = "id" not in item
    req_id = item.get("id")
    params = item.get("params") if isinstance(item.get("params"), dict) else {}

    if is_notification:
        # 例如 notifications/initialized、notifications/cancelled
        return None, session_id

    try:
        if method == "initialize":
            res, new_sid = await _handle_initialize(params, session_id)
            return _rpc_result(req_id, res), new_sid
        if method == "ping":
            return _rpc_result(req_id, {}), session_id
        if method == "tools/list":
            return _rpc_result(req_id, await _handle_tools_list()), session_id
        if method == "tools/call":
            return _rpc_result(req_id, await _handle_tools_call(params, session_id)), session_id
        if method == "resources/list":
            return _rpc_result(req_id, await _handle_resources_list()), session_id
        if method == "resources/read":
            return _rpc_result(req_id, await _handle_resources_read(params)), session_id
        if method == "prompts/list":
            return _rpc_result(req_id, await _handle_prompts_list()), session_id
        if method == "prompts/get":
            return _rpc_result(req_id, await _handle_prompts_get(params)), session_id
        return _rpc_error(req_id, METHOD_NOT_FOUND, f"不支持的 MCP 方法：{method}"), session_id
    except ValueError as exc:
        return _rpc_error(req_id, INVALID_PARAMS, str(exc)), session_id
    except PermissionError as exc:
        return _rpc_error(req_id, -32003, str(exc)), session_id
    except LookupError as exc:
        return _rpc_error(req_id, -32002, str(exc)), session_id
    except RuntimeError as exc:
        from agentlab_harness.permission import PermissionDeniedError

        if isinstance(exc, PermissionDeniedError):
            return _rpc_error(req_id, -32003, str(exc)), session_id
        logger.exception("处理 MCP 请求 %s 失败", method)
        return _rpc_error(req_id, INTERNAL_ERROR, f"内部处理错误：{type(exc).__name__}"), session_id
    except Exception as exc:  # noqa: BLE001
        logger.exception("处理 MCP 请求 %s 失败", method)
        return _rpc_error(req_id, INTERNAL_ERROR, f"内部处理错误：{type(exc).__name__}"), session_id


@router.post("")
async def mcp_post(request: Request) -> Response:
    """MCP Streamable HTTP JSON-RPC 2.0 主入口。"""
    session_id = request.headers.get(SESSION_HEADER)
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return JSONResponse(_rpc_error(None, PARSE_ERROR, "请求体不是合法的 JSON"), status_code=400)

    headers: dict[str, str] = {"Cache-Control": "no-store"}
    if isinstance(payload, list):
        if not payload:
            return JSONResponse(_rpc_error(None, INVALID_REQUEST, "批处理列表不能为空"), status_code=400)
        replies: list[dict[str, Any]] = []
        cur_sid = session_id
        for item in payload:
            reply, cur_sid = await _dispatch_one(item, cur_sid)
            if reply is not None:
                replies.append(reply)
        if cur_sid:
            headers[SESSION_HEADER] = cur_sid
        if not replies:
            return Response(status_code=202, headers=headers)
        return JSONResponse(replies, headers=headers)

    reply, new_sid = await _dispatch_one(payload, session_id)
    if new_sid:
        headers[SESSION_HEADER] = new_sid
    if reply is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(reply, headers=headers)


@router.get("")
async def mcp_get(request: Request) -> Response:
    """MCP Streamable HTTP 服务端事件流与探活入口（支持 SSE 与 JSON 描述）。"""
    session_id = request.headers.get(SESSION_HEADER) or uuid.uuid4().hex
    if session_id not in _SESSIONS:
        _save_session(session_id, {"protocol": DEFAULT_PROTOCOL, "elicitation": False, "created_at": time.time()})
    headers = {
        SESSION_HEADER: session_id,
        "Cache-Control": "no-cache, no-store",
    }
    accept = (request.headers.get("accept") or "").lower()
    descriptor = {
        "name": "agentlab-mcp-server",
        "version": "1.0.0",
        "protocolVersion": _SESSIONS[session_id].get("protocol", DEFAULT_PROTOCOL),
        "transport": "streamable-http",
        "endpoint": "/api/mcp",
        "capabilities": {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
            "elicitation": {"form": {}},
        },
    }
    if "text/event-stream" in accept:
        async def _stream():
            yield f"event: endpoint\ndata: {json.dumps(descriptor, ensure_ascii=False)}\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream", headers=headers)
    return JSONResponse(descriptor, headers=headers)
