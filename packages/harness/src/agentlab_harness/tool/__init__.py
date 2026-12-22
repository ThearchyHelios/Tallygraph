"""5. `tool` — 五大一等领域工具集与会话证据台账桥接器（对标 OpenCode `tool/`）。

将以下五大领域能力统一封装为 LangChain `StructuredTool` 与可直接编程调用的原语：
1. **数据源（Datasource）**：`datasource_list`、`datasource_schema`（附数据目录防错事实与遮罩脱敏）、`datasource_query`（只读守卫 + 自动入账 `Q1..Qn` + 实时认知 LSP 诊断）；
2. **数据目录（Data Catalog）**：`catalog_inspect`、`catalog_check_sql`、`catalog_propose_fact`、`catalog_entities`；
3. **受管口径与语义层（Caliber & Semantic Layer）**：`caliber_list`、`caliber_query`、`caliber_prove_sql`、`caliber_interchange`（OSI / dbt MetricFlow 互转与口径卡晋升）；
4. **确定性分析算子（Deterministic Analysis）**：复用 `AnalysisScope` 挂载平台全部 11 种确定性统计/业务分析算子（`analysis_decompose`、`analysis_baseline`、`analysis_trend`、`analysis_differ`、`analysis_comparable`、`analysis_rca`、`analysis_cohort`、`analysis_funnel`、`analysis_forecast`、`analysis_reconcile`、`analysis_cochange`），结论自动落盘为 `A1..An`；
5. **工作流编排与固化（Workflow Orchestration — 3A 双核协同）**：`workflow_list`、`workflow_inspect`、`workflow_lint`（G1–G5 门禁检查）、`workflow_solidify`（将当前会话中已核实的取数、口径与出具契约一键编译固化为可发布 DAG 工作流）。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import json
from typing import Any, Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field
from sqlalchemy import select

from agentlab_harness.bus import HarnessBus, harness_bus
from agentlab_harness.config import HarnessConfig
from agentlab_harness.diagnostics import (
    SqlDiagnosticsReport,
    cache_immutable_artifact,
    diagnose_sql,
    prove_caliber_equivalence,
)
from agentlab_harness.permission import (
    PermissionBroker,
    PermissionDeniedError,
    classify_sql_effect,
    permission_broker,
)

_SCHEMA_SERIALIZED_CACHE: OrderedDict[tuple[Any, ...], tuple[str, str]] = OrderedDict()
_RUN_SCHEMA_LINKED: OrderedDict[tuple[str, str], bool] = OrderedDict()

MASKED_PLACEHOLDER = "已遮罩"


@dataclass
class HarnessToolContext:
    """单次会话/轮次共享的证据台账与权限诊断上下文。"""

    session_id: str
    turn_id: str
    run_id: str
    mode: str
    config: HarnessConfig
    evidence_catalog: dict[str, dict[str, Any]] = field(default_factory=dict)
    sql_reports: dict[str, SqlDiagnosticsReport] = field(default_factory=dict)
    masked_columns: dict[str, list[str]] = field(default_factory=dict)
    always_allowed: set[str] = field(default_factory=set)
    interactive_permissions: bool = False
    analysis_scope: Any = None
    bus: HarnessBus = field(default_factory=lambda: harness_bus)
    permissions: PermissionBroker = field(default_factory=lambda: permission_broker)
    extra_tools: Any = None
    hooks: Any = None
    cancel_event: asyncio.Event | None = None
    solidified_workflows: list[dict[str, Any]] = field(default_factory=list)
    query_source_ids: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.analysis_scope is None:
            from app.core.artifact_store import load as load_artifact
            from app.tools.analysis import AnalysisScope, input_snapshot

            scope = AnalysisScope(node_id="agent1")
            # 将跨轮已有的 Q1..Qn 快照预热进 AnalysisScope，支持多轮追问下钻分析
            for alias, entry in self.evidence_catalog.items():
                if isinstance(entry, dict) and entry.get("kind") == "query":
                    art_id = str(entry.get("artifact") or "")
                    snap_data = load_artifact(art_id) if art_id else None
                    if isinstance(snap_data, dict):
                        try:
                            scope.add_query(
                                alias,
                                input_snapshot(
                                    snap_data,
                                    ref=alias,
                                    artifact=art_id,
                                    node_id="agent1",
                                    masked=snap_data.get("masked_columns") or (),
                                ),
                            )
                        except Exception:  # noqa: BLE001
                            pass
            self.analysis_scope = scope

    def next_query_alias(self) -> str:
        existing = [
            int(k[1:])
            for k in self.evidence_catalog
            if k.startswith("Q") and k[1:].isdigit()
        ]
        nxt = (max(existing) + 1) if existing else 1
        return f"Q{nxt}"

    def next_metric_alias(self) -> str:
        existing = [
            int(k[1:])
            for k in self.evidence_catalog
            if k.startswith("M") and k[1:].isdigit()
        ]
        nxt = (max(existing) + 1) if existing else 1
        return f"M{nxt}"

    def next_tool_alias(self) -> str:
        existing = [
            int(k[1:])
            for k in self.evidence_catalog
            if k.startswith("T") and k[1:].isdigit()
        ]
        nxt = (max(existing) + 1) if existing else 1
        return f"T{nxt}"


# ---------------------------------------------------------------------------
# Pydantic Tool Schemas
# ---------------------------------------------------------------------------


class EmptyArgs(BaseModel):
    pass


class SchemaArgs(BaseModel):
    datasource: str = Field(description="数据源名称（见 datasource_list）")
    tables: list[str] | None = Field(default=None, description="可选：只查看指定的表名列表；留空查看该源全部表概览与结构")


class QueryArgs(BaseModel):
    datasource: str = Field(description="数据源名称")
    sql: str = Field(description="只读 SELECT / WITH 查询语句；所有聚合与比率须在 SQL 中直接算出以便单元格引用")


class CatalogInspectArgs(BaseModel):
    datasource: str = Field(description="数据源名称")
    table: str | None = Field(default=None, description="可选：指定物理表名查看完整字段级目录、有效记录条件与码值")


class CatalogCheckSqlArgs(BaseModel):
    datasource: str = Field(description="数据源名称")
    sql: str = Field(description="待静态检查的 SQL 语句")


class CatalogProposeFactArgs(BaseModel):
    datasource: str = Field(description="数据源名称")
    table: str = Field(description="物理表名")
    grain: str | None = Field(default=None, description="表粒度说明（一行代表什么）")
    business_date: str | None = Field(default=None, description="约定业务日期列名")
    valid_filter: str | None = Field(default=None, description="有效记录过滤 SQL 条件（如 status != 'cancelled'）")
    column: str | None = Field(default=None, description="可选：要补充目录说明的列名")
    column_meaning: str | None = Field(default=None, description="列业务含义")
    measure_type: Literal["flow", "additive", "stock", "ratio", "identifier", "non_additive"] | None = Field(
        default=None,
        description="度量可加性分类：flow/additive(流量可加) / stock(存量不可跨期相加) / ratio(比率不可直接相加平均) / identifier",
    )
    confirm: bool = Field(default=False, description="是否直接标记为人工已确认（需要 catalog_confirm 权限）；默认 false 记为推断提议")
    reason: str = Field(default="", description="提出该目录事实的依据说明")


class CaliberQueryArgs(BaseModel):
    metric_key: str = Field(description="受管语义指标标识 key（见 caliber_list）")
    date_from: str | None = Field(default=None, description="起始业务日期 YYYY-MM-DD")
    date_to: str | None = Field(default=None, description="结束业务日期 YYYY-MM-DD")
    group_by: list[str] | None = Field(default=None, description="按声明的维度 key 分组下钻")
    group_by_date: bool = Field(default=False, description="是否按时间序列分组输出")
    time_grain: Literal["day", "month", "hour"] | None = Field(default=None, description="时间分组粒度")
    filters: dict[str, Any] | None = Field(default=None, description="按业务维度过滤键值")
    limit: int = Field(default=200, ge=1, le=1000, description="最大返回行数")


class CaliberProveArgs(BaseModel):
    sql: str = Field(description="待核验等价性的 SQL 查询")
    metric_key: str | None = Field(default=None, description="可选：指定对比的语义指标 key；留空则自动与同源全部启用态口径逐一比对")
    datasource: str | None = Field(default=None, description="可选：数据源名称（提供方言与表结构辅助判定）")


class CaliberInterchangeArgs(BaseModel):
    action: Literal["export_osi", "export_metricflow_yaml", "promote_to_caliber"] = Field(
        description="动作：导出 OSI JSON、导出 dbt MetricFlow YAML，或将指标晋升为受管口径卡四节点工作流草稿"
    )
    metric_key: str | None = Field(default=None, description="promote_to_caliber 时必填的目标语义指标 key")


class WorkflowInspectArgs(BaseModel):
    workflow_id: str = Field(description="工作流 ID")


class WorkflowLintArgs(BaseModel):
    workflow_id: str = Field(description="要执行发布门禁检查的工作流 ID")
    level: Literal["published", "governed"] = Field(default="governed", description="目标发布等级：published 或 governed（G1–G5 严格门禁）")


class WorkflowSolidifyArgs(BaseModel):
    name: str = Field(description="固化生成的受管工作流名称")
    description: str = Field(default="", description="工作流用途与口径说明")
    report_template: str | None = Field(
        default=None,
        description="可选：报告撰写节点的引用模板文本（含 [[m:...]] 或 [[v:...]]）；留空则按当前会话证据自动生成受控指标出具图",
    )


class OntologyInspectArgs(BaseModel):
    include_proposed: bool = Field(default=True, description="是否一并展示待人工确认（proposed）的候选关系与事件绑定")


class OntologyDiscoverArgs(BaseModel):
    datasource: str | None = Field(default=None, description="可选：限定扫描的数据源名称或 ID；留空扫描全部启用数据源")
    note: str = Field(default="", description="可选：补充扫描重点提示")
    dry_run: bool = Field(default=False, description="为 true 时仅预览候选与探针证据而不落库")


class OntologyReviewArgs(BaseModel):
    subject_kind: Literal["entity", "metric"] = Field(description="审阅主体：entity（标准业务实体）或 metric（语义指标）")
    subject_key: str = Field(description="标准实体标识 key 或 ID，或语义指标 key 或 ID")
    target_kind: Literal["binding", "caliber_param", "relation", "event_binding", "action_binding", "constraint_rule", "link"] = Field(
        description="子项类型：实体支持 binding / caliber_param / relation / event_binding / action_binding / constraint_rule；指标填 link"
    )
    item_id: str = Field(description="待审阅子项 ID")
    status: Literal["confirmed", "verified", "rejected"] = Field(description="审阅决定：confirmed（确认生效）或 rejected（驳回）")
    reason: str = Field(default="", description="审阅备注或驳回依据")


class DecisionMethodsArgs(BaseModel):
    domain: str | None = Field(default=None, description="可选：按决策域（decision_domain）过滤")


class DecisionEvaluateArgs(BaseModel):
    decision_domain: str = Field(default="", description="决策域，如 manufacturing.order_acceptance 或 inventory.slow_moving_disposal")
    method_id: str | None = Field(default=None, description="可选：指定求解方法 ID（含或不含 @版本号）")
    autonomy_level: Literal["L1", "L2", "L3", "L4"] | None = Field(default=None, description="可选：指定自动化等级")
    trigger_event: str = Field(default="", description="触发本次决策的业务事件说明")
    facts: dict[str, Any] = Field(default_factory=dict, description="客观业务事实快照键值对（严禁编造）")
    policy_overrides: dict[str, Any] = Field(default_factory=dict, description="可选：策略红线覆盖参数")
    assumptions_override: dict[str, Any] = Field(default_factory=dict, description="可选：业务假设参数覆盖")
    hard_constraints: list[str] = Field(default_factory=list, description="可选：硬约束表达式列表")
    simulation_config: dict[str, Any] = Field(default_factory=dict, description="可选：有界模拟配置")
    shadow: bool = Field(default=False, description="是否启用影子演练模式")


class DecisionSimulateArgs(BaseModel):
    decision_id: str = Field(description="已评估的决策 ID（dec_...）")
    assumptions_override: dict[str, Any] = Field(default_factory=dict, description="假设滑块覆盖参数")
    policy_overrides: dict[str, Any] = Field(default_factory=dict, description="策略阈值覆盖参数")
    hard_constraints: list[str] | None = Field(default=None, description="可选：硬约束列表覆盖")
    facts_override: dict[str, Any] = Field(default_factory=dict, description="可选：反事实事实覆盖")


class DecisionExecuteArgs(BaseModel):
    decision_id: str = Field(description="已评估的决策 ID（dec_...）")
    option_id: str | None = Field(default=None, description="选定执行的方案 ID；留空取推荐方案")
    shadow: bool = Field(default=True, description="是否以影子模式演练（默认 true；正式执行需权限审批）")
    environment: Literal["simulated", "test", "prod"] = Field(default="simulated", description="执行环境")
    override_reason_code: str | None = Field(default=None, description="改选非推荐方案时的结构化原因枚举")
    override_note: str = Field(default="", description="改选或执行备注")


class DecisionReplayArgs(BaseModel):
    method_id: str | None = Field(default=None, description="历史源求解方法 ID")
    decision_domain: str | None = Field(default=None, description="按决策域过滤")
    policy_overrides: dict[str, Any] = Field(default_factory=dict, description="候选新策略阈值覆盖")
    hard_constraints_override: list[str] | None = Field(default=None, description="候选新硬约束表达式")
    limit: int = Field(default=100, ge=1, le=500, description="最大复算样本数")


class AttributionInvestigateArgs(BaseModel):
    metric_key: str = Field(description="要开展四步漏斗异动归因的语义指标标识 key（见 caliber_list）")
    target_period: str | None = Field(default=None, description="可选：异动目标期次（如 2026-11-12）；留空取最新一期")
    base_period: str | None = Field(default=None, description="可选：对比基期（如 2026-11-11）；留空取目标期前一期")
    date_from: str | None = Field(default=None, description="可选：时间序列起始日期 YYYY-MM-DD")
    date_to: str | None = Field(default=None, description="可选：时间序列结束日期 YYYY-MM-DD")
    time_grain: Literal["day", "week", "month", "quarter"] | None = Field(default=None, description="可选：时间聚合粒度")
    max_object_hops: int | None = Field(default=None, ge=0, le=3, description="对象关系最大穿透跳数（缺省 2 跳）")
    force_drill: bool = Field(default=False, description="即使 L0 判定为常规波动也强制执行下钻拆解")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _format_markdown_preview(columns: list[str], rows: list[list[Any]], *, max_rows: int = 20) -> str:
    if not columns:
        return "（无返回列）"
    if not rows:
        return f"列：`{', '.join(columns)}`\n（查询返回 0 行记录）"
    head = "| row | " + " | ".join(str(c) for c in columns) + " |"
    sep = "| --- | " + " | ".join("---" for _ in columns) + " |"
    body_lines = []
    for idx, r in enumerate(rows[:max_rows]):
        cells = [str(v) if v is not None else "NULL" for v in r]
        body_lines.append(f"| r{idx} | " + " | ".join(cells) + " |")
    out = "\n".join([head, sep, *body_lines])
    if len(rows) > max_rows:
        out += f"\n…（共 {len(rows)} 行，预览前 {max_rows} 行；可写 `[[table:Q编号]]` 渲染完整快照）"
    return out


def _tool_access() -> tuple[str | None, bool, Any]:
    """返回 `(owner, is_restricted, principal)`；独立无主平台依赖时回退为非受限本地模式。"""
    try:
        from app.api import deps
    except ImportError:
        return None, False, None
    p = deps.current_principal()
    owner = p.username or getattr(p, "user_id", None) or None
    return owner, bool(deps.restricted()), p


async def _allowed_tool_source_ids(db: Any) -> set[str] | None:
    """受限账号或访问密钥返回已授权数据源 ID 集合；未受限返回 None。"""
    _, is_restr, principal = _tool_access()
    if not is_restr or principal is None:
        return None
    from app.data.semantic_metrics import authorized_metric_source_ids

    return await authorized_metric_source_ids(db, principal)


async def _find_datasource(
    db_session: Any,
    name_or_id: str,
    *,
    allowed_source_ids: set[str] | None = None,
) -> Any:
    from app.db.models import DataSource

    ds = (
        await db_session.execute(
            select(DataSource).where((DataSource.name == name_or_id) | (DataSource.id == name_or_id))
        )
    ).scalar_one_or_none()
    if ds is not None and allowed_source_ids is not None:
        if not ds.enabled or ds.id not in allowed_source_ids:
            raise PermissionDeniedError(
                "datasource_read",
                "datasource_access",
                f"当前访问密钥或账号没有访问数据源 `{ds.name}` 的权限",
            )
    if ds is None:
        q = select(DataSource).order_by(DataSource.name)
        if allowed_source_ids is not None:
            if not allowed_source_ids:
                available: list[str] = []
            else:
                available = [
                    r.name
                    for r in (
                        await db_session.execute(
                            q.where(DataSource.enabled.is_(True), DataSource.id.in_(sorted(allowed_source_ids)))
                        )
                    ).scalars()
                ]
        else:
            available = [r.name for r in (await db_session.execute(q)).scalars()]
        raise ValueError(
            f"数据源 `{name_or_id}` 不存在。"
            + (f"当前可用数据源：{', '.join(available)}" if available else "当前尚未接入任何可用数据源。")
        )
    return ds


async def execute_and_record_query(
    ctx: HarnessToolContext,
    *,
    datasource_name: str,
    sql: str,
    direct_metric_key: str | None = None,
) -> tuple[str, dict[str, Any], SqlDiagnosticsReport]:
    """执行只读守卫查询、脱敏遮罩列、落盘 SHA-256 快照、登记证据台账 `Qn` 并运行认知 LSP 诊断。"""
    from sqlalchemy.exc import IntegrityError

    from app.cluster.mutex import lock as cluster_lock
    from app.core import atomic
    from app.core.artifact_store import _path_of, canonical_json, content_hash, put_json
    from app.data.engine import masked_columns as get_masked_columns, run_query
    from app.data.guard import check as guard_check
    from app.db.base import SessionLocal
    from app.db.models import Artifact, CatalogNote
    from app.engine.evidence import sql_tables
    from app.tools.analysis import input_snapshot

    effect = classify_sql_effect(sql)
    perm_cat = "datasource_write" if effect == "write" else "datasource_read"
    await ctx.permissions.check_or_ask(
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        category=perm_cat,
        tool_name="datasource_query",
        summary=f"对数据源 `{datasource_name}` 执行 {effect.upper()} SQL",
        arguments={"datasource": datasource_name, "sql": sql},
        mode=ctx.mode,
        config=ctx.config,
        always_allowed=ctx.always_allowed,
        interactive_wait=ctx.interactive_permissions,
    )

    # 阶段 1：短事务读取数据源元数据与目录版本号标量，立即归还应用库连接（严禁跨外部大库查询或跨 put_json 嵌套占池）
    _, is_restr, _ = _tool_access()
    async with SessionLocal() as db:
        allowed_sids = await _allowed_tool_source_ids(db)
        ds = await _find_datasource(db, datasource_name, allowed_source_ids=allowed_sids)
        is_ro = bool(ds.readonly or ctx.mode == "governed" or effect == "read")
        guard_check(sql, readonly=is_ro, source_name=ds.name, dialect=ds.kind)
        ver_rows = (
            await db.execute(
                select(CatalogNote.table_name, CatalogNote.version).where(CatalogNote.source_id == ds.id)
            )
        ).all()
        cat_versions = {str(r[0]): int(r[1] or 0) for r in ver_rows}
        raw_schema = ds.schema_cache if isinstance(ds.schema_cache, dict) else {}
        if not raw_schema.get("tables"):
            from app.data.introspect import introspect as introspect_datasource

            raw_schema = await introspect_datasource(ds)
            if not is_restr:
                ds.schema_cache = raw_schema
                await db.commit()
        db.expunge(ds)

    # 阶段 2：无应用库连接占用下执行外部数仓查询、血缘脱敏与 SHA-256 快照落盘
    qres = await run_query(ds, sql)
    mask_cols = get_masked_columns(ds.options)
    if mask_cols:
        from app.engine.masking import mask_query_result

        ctx.masked_columns[ds.name] = list(mask_cols)
        qmask = mask_query_result(
            {
                "sql": qres.sql or sql,
                "columns": list(qres.columns),
                "rows": [list(r) for r in qres.rows],
                "column_types": dict(qres.column_types or {}),
            },
            mask_cols,
            ds.kind,
            schema=raw_schema,
        )
        clean_rows = [list(r) for r in (qmask.payload.get("rows") or [])]
    else:
        clean_rows = [list(row) for row in qres.rows]

    schema_fp = (
        ds.id,
        ds.name,
        ds.kind,
        len((raw_schema.get("tables") or {}) if isinstance(raw_schema, dict) else {}),
        raw_schema.get("inspected_at") if isinstance(raw_schema, dict) else None,
        tuple(sorted(cat_versions.items())),
        tuple(mask_cols),
    )
    cached_schema = _SCHEMA_SERIALIZED_CACHE.get(schema_fp)
    if cached_schema is not None:
        _SCHEMA_SERIALIZED_CACHE.move_to_end(schema_fp)
        schema_text, schema_art_id = cached_schema
    else:
        schema_snap_payload = {
            **raw_schema,
            "source": ds.name,
            "kind": ds.kind,
            "catalog_versions": cat_versions,
            "masked_columns": mask_cols,
        }
        schema_text = await asyncio.to_thread(canonical_json, schema_snap_payload)
        schema_art_id = content_hash(schema_text)
        _SCHEMA_SERIALIZED_CACHE[schema_fp] = (schema_text, schema_art_id)
        while len(_SCHEMA_SERIALIZED_CACHE) > 16:
            _SCHEMA_SERIALIZED_CACHE.popitem(last=False)
        cache_immutable_artifact(schema_art_id, schema_snap_payload)

    link_key = (ctx.run_id, schema_art_id)
    if link_key not in _RUN_SCHEMA_LINKED or not _path_of(schema_art_id).exists():
        path = _path_of(schema_art_id)
        async with cluster_lock(f"artifact:{schema_art_id[:2]}"):
            if not path.exists():
                await asyncio.to_thread(atomic.write_text, path, schema_text)
            async with SessionLocal() as session:
                existing = await session.get(Artifact, (schema_art_id, ctx.run_id or ""))
                if existing is None:
                    session.add(
                        Artifact(
                            id=schema_art_id,
                            run_id=ctx.run_id or "",
                            kind="schema_snapshot",
                            node_id="agent1",
                            size=len(schema_text.encode("utf-8")),
                            meta={"source": ds.name},
                        )
                    )
                    try:
                        await session.commit()
                    except IntegrityError:
                        await session.rollback()
        _RUN_SCHEMA_LINKED[link_key] = True
        while len(_RUN_SCHEMA_LINKED) > 256:
            _RUN_SCHEMA_LINKED.popitem(last=False)

    alias = ctx.next_query_alias()
    snap_payload = {
        "alias": alias,
        "source": ds.name,
        "kind": ds.kind,
        "sql": qres.sql or sql,
        "columns": list(qres.columns),
        "column_types": qres.column_types or {},
        "rows": clean_rows,
        "row_count": qres.row_count,
        "truncated": qres.truncated,
        "elapsed_ms": qres.elapsed_ms,
        "masked_columns": mask_cols,
        "schema_artifact": schema_art_id,
    }
    art_id = await put_json(
        snap_payload,
        kind="query_snapshot",
        run_id=ctx.run_id,
        node_id="agent1",
        meta={"alias": alias, "source": ds.name},
    )

    # 阶段 3：短事务执行数据目录 7 类检查、假 0 覆盖探测与受管口径 AST 等价证明
    async with SessionLocal() as db:
        diag_report = await diagnose_sql(
            db,
            alias=alias,
            source=ds,
            sql=qres.sql or sql,
            columns=list(qres.columns),
            rows=clean_rows,
            direct_metric_key=direct_metric_key,
            cfg=ctx.config.diagnostics,
        )

    numeric_cols = [
        str(col)
        for j, col in enumerate(qres.columns)
        if (not clean_rows)
        or any(
            j < len(r) and isinstance(r[j], (int, float)) and not isinstance(r[j], bool)
            for r in clean_rows[:20]
        )
    ]

    ledger_entry = {
        "kind": "query",
        "alias": alias,
        "node_id": "agent1",
        "exec": len(ctx.evidence_catalog) + 1,
        "artifact": art_id,
        "schema_artifact": schema_art_id,
        "tables": sql_tables(qres.sql or sql),
        "source": ds.name,
        "dialect": ds.kind,
        "sql": qres.sql or sql,
        "columns": list(qres.columns),
        "numeric_columns": numeric_cols,
        "column_types": dict(qres.column_types or {}),
        "rows": len(clean_rows),
        "row_count": qres.row_count,
        "truncated": qres.truncated,
        "elapsed_ms": qres.elapsed_ms,
        "caliber_proof": diag_report.caliber_proof.to_dict() if diag_report.caliber_proof else None,
        "zero_columns": diag_report.zero_columns,
    }
    ctx.evidence_catalog[alias] = ledger_entry
    ctx.query_source_ids[alias] = ds.id
    ctx.sql_reports[alias] = diag_report

    if ctx.analysis_scope is not None:
        try:
            ctx.analysis_scope.add_query(
                alias,
                input_snapshot(
                    snap_payload,
                    ref=alias,
                    artifact=art_id,
                    node_id="agent1",
                    masked=mask_cols,
                ),
            )
        except Exception:  # noqa: BLE001
            pass

    ctx.bus.publish(
        "evidence.recorded",
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        run_id=ctx.run_id,
        data={"alias": alias, "entry": ledger_entry},
    )
    if diag_report.diagnostics or diag_report.caliber_proof:
        ctx.bus.publish(
            "diagnostics.published",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"phase": "sql", "report": diag_report.to_dict()},
        )
    return alias, snap_payload, diag_report


def _canonicalize_feeder_sql_for_caliber(
    sql_text: str,
    *,
    dialect: str | None = None,
) -> tuple[str, dict[str, int]]:
    """剥离取数 SQL 中的 `ROUND(expr, d)` 与 `COALESCE(expr, 0)`，将小数位上提至受控口径卡，满足受管 G1–G5 口径书写门禁。"""
    lifted_decimals: dict[str, int] = {}
    if not sql_text or not sql_text.strip():
        return sql_text, lifted_decimals
    try:
        import sqlglot
        from sqlglot import exp

        read_dialect = {"postgresql": "postgres", "mariadb": "mysql"}.get((dialect or "").lower(), dialect or None)
        tree = sqlglot.parse_one(sql_text, read=read_dialect)
        if tree is None:
            return sql_text, lifted_decimals

        changed = False
        # 先从顶层 SELECT 投影项提取被包裹在 ROUND(..., d) 中的别名精度，并在无别名时补上原列名作为别名
        if isinstance(tree, exp.Select):
            new_exprs: list[Any] = []
            for proj in tree.expressions:
                orig_name = proj.alias_or_name or proj.sql(dialect=read_dialect)
                inner_target = proj.this if isinstance(proj, exp.Alias) else proj
                if isinstance(inner_target, exp.Round):
                    scale_arg = inner_target.args.get("decimals")
                    if isinstance(scale_arg, exp.Literal) and scale_arg.is_int:
                        try:
                            lifted_decimals[orig_name] = max(0, min(int(scale_arg.this), 8))
                        except (TypeError, ValueError):
                            pass
                    unwrapped = inner_target.this
                    if unwrapped is not None:
                        changed = True
                        if isinstance(proj, exp.Alias):
                            proj.set("this", unwrapped)
                            new_exprs.append(proj)
                        else:
                            new_exprs.append(exp.alias_(unwrapped, orig_name, quoted=True))
                        continue
                new_exprs.append(proj)
            if changed:
                tree.set("expressions", new_exprs)

        def _strip_round_and_zero_coalesce(node: Any) -> Any:
            nonlocal changed
            if isinstance(node, exp.Round) and node.this is not None:
                changed = True
                return node.this
            if isinstance(node, exp.Coalesce) and node.this is not None:
                args = [node.this, *(node.expressions or [])]
                last = args[-1] if len(args) >= 2 else None
                while isinstance(last, (exp.Paren, exp.Neg)):
                    last = last.this
                if isinstance(last, exp.Literal) and last.is_number:
                    try:
                        if float(last.name) == 0.0:
                            changed = True
                            if len(args) == 2:
                                return args[0]
                            node.set("expressions", list(node.expressions)[:-1])
                            return node
                    except (TypeError, ValueError):
                        pass
            if isinstance(node, exp.Anonymous):
                fn_name = str(node.this or "").upper()
                exprs = list(node.expressions or [])
                if fn_name == "ROUND" and exprs:
                    changed = True
                    return exprs[0]
                if fn_name in ("COALESCE", "IFNULL", "NVL") and len(exprs) >= 2:
                    last = exprs[-1]
                    if isinstance(last, exp.Literal) and last.is_number:
                        try:
                            if float(last.name) == 0.0:
                                changed = True
                                return exprs[0] if len(exprs) == 2 else exp.Anonymous(this=node.this, expressions=exprs[:-1])
                        except (TypeError, ValueError):
                            pass
            return node

        cleaned_tree = tree.transform(_strip_round_and_zero_coalesce)
        if changed:
            return cleaned_tree.sql(dialect=read_dialect), lifted_decimals
    except Exception:  # noqa: BLE001
        return sql_text, lifted_decimals
    return sql_text, lifted_decimals


async def solidify_session_to_workflow(
    *,
    session_id: str,
    evidence_catalog: dict[str, dict[str, Any]],
    name: str,
    description: str = "",
    report_template: str | None = None,
) -> dict[str, Any]:
    """【3A 双核协同核心】将当前 Harness 会话已跑通的查询、口径与报告引用固化为受管 DAG 工作流。"""
    from app.core.artifact_store import graph_hash
    from app.data import sqlcheck
    from app.db.base import SessionLocal
    from app.db.models import Workflow
    from app.engine import governance
    from app.engine.schema import GraphSpec
    from app.providers.factory import list_providers

    queries = [
        (alias, entry)
        for alias, entry in evidence_catalog.items()
        if isinstance(entry, dict) and entry.get("kind") == "query"
    ]
    if not queries:
        raise ValueError("当前会话尚无已入账的查询快照（Q1..Qn），请先完成取数核实后再固化为工作流。")

    nodes: list[dict[str, Any]] = [
        {
            "id": "input_main",
            "type": "input",
            "position": {"x": 80, "y": 180},
            "data": {
                "label": "运行参数",
                "config": {
                    "fields": [
                        {"name": "note", "label": "运行备注", "type": "text", "required": False},
                    ]
                },
            },
        }
    ]
    edges: list[dict[str, Any]] = []
    metric_defs: list[dict[str, Any]] = []
    query_node_ids: list[str] = []
    seen_metric_ids: set[str] = set()

    for idx, (alias, q_entry) in enumerate(queries):
        cols = list(q_entry.get("columns") or [])
        num_cols = q_entry.get("numeric_columns")
        if isinstance(num_cols, list):
            candidate_cols = [c for c in cols if c in num_cols]
        else:
            candidate_cols = cols
        # 纯文本明细抽样查询（如归因事件样本表，无数值度量列）在未配置报告引用该节点时跳过进入数值口径卡，避免类型冲突与悬空节点
        q_node_id = f"pull_{alias.lower()}"
        if not candidate_cols and not (report_template and (q_node_id in report_template or alias in report_template)):
            continue
        query_node_ids.append(q_node_id)
        src_name = str(q_entry.get("source") or "")
        raw_sql_text = str(q_entry.get("sql") or "")
        clean_sql_text, lifted_decimals = _canonicalize_feeder_sql_for_caliber(
            raw_sql_text,
            dialect=str(q_entry.get("dialect") or ""),
        )
        nodes.append(
            {
                "id": q_node_id,
                "type": "tool",
                "position": {"x": 320, "y": 100 + len(query_node_ids) * 140},
                "data": {
                    "label": f"取数 {alias} ({src_name})",
                    "config": {
                        "tool": f"db_query__{src_name}",
                        "args": {"sql": clean_sql_text},
                    },
                },
            }
        )
        edges.append({"id": f"e_in_{q_node_id}", "source": "input_main", "target": q_node_id})

        for c in candidate_cols[:6]:
            c_clean = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in str(c).lower()).strip("_")
            if not c_clean or not c_clean[0].isalpha():
                c_clean = f"col_{c_clean or 'val'}"
            base_id = f"{alias.lower()}_{c_clean}"[:44]
            m_id = base_id
            dup_seq = 2
            while m_id in seen_metric_ids:
                m_id = f"{base_id}_{dup_seq}"
                dup_seq += 1
            seen_metric_ids.add(m_id)
            metric_defs.append(
                {
                    "id": m_id,
                    "name": f"{alias}.{c}",
                    "label": f"{alias}.{c}",
                    "expression": f"cell(nodes.{q_node_id}, 0, '{c}')",
                    "decimals": lifted_decimals.get(str(c), 2),
                }
            )

    if not query_node_ids:
        raise ValueError("当前会话仅包含无数值度量列的明细查询且未指定引用该节点的报告模板，无法固化为受控口径卡工作流")

    caliber_node_id = "caliber_card"
    nodes.append(
        {
            "id": caliber_node_id,
            "type": "metrics",
            "position": {"x": 600, "y": 180},
            "data": {
                "label": "受控口径卡",
                "config": {
                    "caliber": name,
                    "caliber_version": "1",
                    "metrics": metric_defs,
                },
            },
        }
    )
    for q_nid in query_node_ids:
        edges.append({"id": f"e_{q_nid}_cal", "source": q_nid, "target": caliber_node_id})

    req_metric_ids = [m["id"] for m in metric_defs[:3]]
    if report_template:
        nodes.extend(
            [
                {
                    "id": "report_writer",
                    "type": "report",
                    "position": {"x": 860, "y": 180},
                    "data": {
                        "label": "引用填值报告",
                        "config": {
                            "prompt": report_template,
                            "numbers": "strict",
                            "on_violation": "fail",
                            "claims": "require_citation",
                            "analysis_claims": "strict",
                            "max_repairs": 1,
                        },
                    },
                },
                {
                    "id": "formal_output",
                    "type": "output",
                    "position": {"x": 1120, "y": 180},
                    "data": {
                        "label": "三档契约出具",
                        "config": {
                            "fields": [
                                {
                                    "name": "report",
                                    "label": "正式报告",
                                    "value": "{{ nodes.report_writer.markdown }}",
                                }
                            ],
                            "contract": {
                                "strict": True,
                                "metrics_from": [caliber_node_id],
                                "report_from": "report_writer",
                                "required": req_metric_ids,
                            },
                        },
                    },
                },
            ]
        )
        edges.extend(
            [
                {"id": "e_cal_rep", "source": caliber_node_id, "target": "report_writer"},
                {"id": "e_rep_out", "source": "report_writer", "target": "formal_output"},
            ]
        )
    else:
        output_fields = [
            {
                "name": m["id"],
                "label": m["name"],
                "value": f"{{{{ nodes.{caliber_node_id}.metrics.{m['id']}.value }}}}",
            }
            for m in metric_defs[:6]
        ]
        nodes.append(
            {
                "id": "formal_output",
                "type": "output",
                "position": {"x": 900, "y": 180},
                "data": {
                    "label": "三档契约出具",
                    "config": {
                        "fields": output_fields,
                        "contract": {
                            "strict": True,
                            "metrics_from": [caliber_node_id],
                            "required": req_metric_ids,
                        },
                    },
                },
            }
        )
        edges.append({"id": "e_cal_out", "source": caliber_node_id, "target": "formal_output"})

    graph: dict[str, Any] = {"nodes": nodes, "edges": edges}
    g_hash = graph_hash(graph)

    async with SessionLocal() as db:
        wf = Workflow(
            name=name,
            description=description or f"由 Harness 会话 {session_id[:10]} 固化的受管可追溯工作流",
            graph=graph,
            tags=["harness", "solidified"],
            origin={"kind": "harness_session", "session_id": session_id},
        )
        db.add(wf)
        await db.commit()
        await db.refresh(wf)

        # 运行治理门禁预检（G1–G5 + 数据目录 SQL 检查）
        lint_issues: list[dict[str, Any]] = []
        lint_ok = True
        try:
            spec = GraphSpec.model_validate(graph)
            src_names = {str(e.get("source") or "") for _, e in queries if e.get("source")}
            checkers = await sqlcheck.load_checkers_by_name(db, src_names) if src_names else {}
            providers = await list_providers(db)
            vres = governance.lint_for_publish(spec, level="governed", checkers=checkers, providers=providers)
            lint_ok = bool(vres.ok)
            for issue in getattr(vres, "issues", []) or []:
                lint_issues.append(
                    {
                        "level": getattr(issue, "level", "warning"),
                        "message": getattr(issue, "message", str(issue)),
                        "node_id": getattr(issue, "node_id", None),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            lint_issues.append({"level": "info", "message": f"门禁静态预检提示：{exc}"})

    return {
        "workflow_id": wf.id,
        "name": wf.name,
        "graph_hash": g_hash,
        "nodes_count": len(nodes),
        "metrics_count": len(metric_defs),
        "lint_valid": lint_ok,
        "lint_issues": lint_issues,
        "studio_path": f"/studio/{wf.id}",
    }


# ---------------------------------------------------------------------------
# Build LangChain StructuredTools for the Agent Loop
# ---------------------------------------------------------------------------


async def build_harness_tools(ctx: HarnessToolContext) -> list[BaseTool]:
    """按当前会话模式装配五大一等领域工具集。"""
    from app.core.artifact_store import load as load_artifact
    from app.data import catalog as data_catalog, sqlcheck
    from app.data.engine import masked_columns as get_masked_columns
    from app.data.entities import list_entities
    from app.data.semantic_interchange import (
        export_semantic_interchange,
        promote_metric_to_caliber,
    )
    from app.data.semantic_metrics import compile_metric_sql, get_metric, list_metrics, metric_to_dict
    from app.db.base import SessionLocal
    from app.db.models import DataSource, Workflow
    from app.tools.analysis import ANALYSIS_TOOLS, SCOPE_KEY
    from app.tools.registry import ToolContext, Versions, build_tools

    async def _datasource_list() -> str:
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            stmt = select(DataSource).order_by(DataSource.name)
            if allowed_sids is not None:
                if not allowed_sids:
                    return "当前账号或访问密钥暂无可用数据源。"
                stmt = stmt.where(DataSource.enabled.is_(True), DataSource.id.in_(sorted(allowed_sids)))
            sources = list((await db.execute(stmt)).scalars())
            if not sources:
                return "当前尚未配置任何可用数据源。"
            lines = ["# 已接入数据源清单"]
            for ds in sources:
                tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
                cat_map = await data_catalog.read_catalog(db, ds.id)
                masks = get_masked_columns(ds.options)
                lines.append(
                    f"- **`{ds.name}`** (`{ds.kind}`, {'只读' if ds.readonly else '可读写'})："
                    f"共 {len(tables)} 张表，已建数据目录 {len(cat_map)} 张"
                    + (f"，遮罩敏感列 {len(masks)} 个" if masks else "")
                    + (f" — {ds.description}" if ds.description else "")
                )
            return "\n".join(lines)

    async def _datasource_schema(datasource: str, tables: list[str] | None = None) -> str:
        _, is_restr, _ = _tool_access()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            ds = await _find_datasource(db, datasource, allowed_source_ids=allowed_sids)
            schema_tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
            if not schema_tables:
                from app.data.introspect import introspect as introspect_datasource

                schema_data = await introspect_datasource(ds)
                if not is_restr:
                    ds.schema_cache = schema_data
                    await db.commit()
                schema_tables = (schema_data or {}).get("tables") or {}

            # 大库（>200 张表）初始探查截断保护：若点名查看的表不在前 200 张缓存内，按需实时反射并并入 schema_cache
            if tables:
                missing = [t for t in tables if t and t not in schema_tables]
                if missing:
                    try:
                        from app.data.engine import engines
                        from app.data.introspect import reflect_names

                        eng = await engines.get(ds)
                        async with eng.connect() as conn:
                            reflected = await conn.run_sync(
                                lambda sc: reflect_names(sc, None, missing, frozenset())
                            )
                        new_tables = (reflected or {}).get("tables") or {}
                        if new_tables:
                            merged_tables = {**schema_tables, **new_tables}
                            if not is_restr:
                                merged_cache = dict(ds.schema_cache or {})
                                merged_cache["tables"] = merged_tables
                                ds.schema_cache = merged_cache
                                await db.commit()
                            schema_tables = merged_tables
                    except Exception:  # noqa: BLE001
                        pass

            cat_map = await data_catalog.read_catalog(db, ds.id)
            masks = {m.lower() for m in get_masked_columns(ds.options)}
            wanted = [t for t in (tables or list(schema_tables.keys())) if t in schema_tables]
            if not wanted:
                return f"数据源 `{ds.name}` 可用表：{', '.join(schema_tables.keys()) or '（无）'}"

            out = [f"# 数据源 `{ds.name}` (`{ds.kind}`) 表结构与数据目录事实"]
            for t_name in wanted[:25]:
                t_info = schema_tables.get(t_name) or {}
                cols = t_info.get("columns") or []
                out.append(f"\n## 表 `{t_name}`")
                entry = cat_map.get(t_name)
                if entry is not None and entry.notes:
                    clean_notes = data_catalog.scrub_masked_columns(entry.notes, masks) if masks else entry.notes
                    rendered_notes = data_catalog.render_table_notes(clean_notes)
                    if rendered_notes:
                        out.append("【数据目录事实】\n" + rendered_notes)
                col_lines = []
                for col in cols[:80]:
                    c_name = str(col.get("name") or "")
                    c_type = str(col.get("type") or "")
                    is_masked = c_name.lower() in masks
                    if is_masked:
                        col_lines.append(f"  - `{c_name}` ({c_type}) [已遮罩敏感列]")
                    else:
                        pk_tag = " PK" if col.get("primary_key") else ""
                        comment = f" — {col['comment']}" if col.get("comment") else ""
                        col_lines.append(f"  - `{c_name}` ({c_type}{pk_tag}){comment}")
                out.extend(col_lines)
            return "\n".join(out)

    async def _datasource_query(datasource: str, sql: str) -> str:
        alias, snap, diag = await execute_and_record_query(
            ctx,
            datasource_name=datasource,
            sql=sql,
        )
        parts = [
            f"【证据 {alias}】数据源 `{snap['source']}` · 返回 {snap['row_count']} 行（耗时 {snap['elapsed_ms']}ms）",
            "引用规则：正文中引用单元格数值请写 `[[v:" + alias + ".r行号.列名]]`（如 `[[v:" + alias + ".r0." + (snap["columns"][0] if snap["columns"] else "col") + "]]`），整表写 `[[table:" + alias + "]]`。",
            "",
            _format_markdown_preview(snap["columns"], snap["rows"]),
        ]
        if diag.caliber_proof:
            parts.append(f"\n【口径账本比对】{diag.caliber_proof.summary}")
        if diag.diagnostics:
            parts.append("\n【认知 LSP 诊断】")
            for item in diag.diagnostics:
                parts.append(f"- [{item.severity.upper()} · {item.code}] {item.for_model or item.message}")
        return "\n".join(parts)

    async def _catalog_inspect(datasource: str, table: str | None = None) -> str:
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            ds = await _find_datasource(db, datasource, allowed_source_ids=allowed_sids)
            cat_map = await data_catalog.read_catalog(db, ds.id)
            masks = {m.lower() for m in get_masked_columns(ds.options)}
            if not cat_map:
                return f"数据源 `{ds.name}` 尚未建立数据目录条目。可用 `catalog_propose_fact` 补充关键粒度、业务日期与有效记录条件。"
            if table:
                entry = cat_map.get(table)
                if entry is None:
                    return f"表 `{table}` 暂无数据目录记录。已有目录的表：{', '.join(cat_map.keys())}"
                clean_notes = data_catalog.scrub_masked_columns(entry.notes, masks) if masks else entry.notes
                rendered = data_catalog.render_table_notes(clean_notes)
                return f"# `{ds.name}.{table}` 数据目录（v{entry.version}）\n\n{rendered or json.dumps(clean_notes, ensure_ascii=False, indent=2)}"
            lines = [f"# `{ds.name}` 数据目录总览（共 {len(cat_map)} 张表）"]
            for t_name, entry in sorted(cat_map.items()):
                counts = data_catalog.status_counts(entry.notes)
                lines.append(f"- `{t_name}` (v{entry.version})：状态统计 {json.dumps(counts, ensure_ascii=False)}")
            return "\n".join(lines)

    async def _catalog_check_sql(datasource: str, sql: str) -> str:
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            ds = await _find_datasource(db, datasource, allowed_source_ids=allowed_sids)
            rep = await diagnose_sql(
                db,
                alias="DRAFT",
                source=ds,
                sql=sql,
                cfg=ctx.config.diagnostics,
            )
        lines = [f"# SQL 静态语义与口径预检（`{datasource}`）"]
        if not rep.diagnostics:
            lines.append("- 数据目录 7 类防错检查：未发现违规。")
        else:
            for d in rep.diagnostics:
                lines.append(f"- [{d.severity.upper()} · {d.code}] {d.message}")
        if rep.caliber_proof:
            lines.append(f"- 口径比对：{rep.caliber_proof.summary}")
            for diff in rep.caliber_proof.diffs:
                lines.append(f"  - 差异（{diff['aspect']}）：{diff['text']}")
        return "\n".join(lines)

    async def _catalog_propose_fact(
        datasource: str,
        table: str,
        grain: str | None = None,
        business_date: str | None = None,
        valid_filter: str | None = None,
        column: str | None = None,
        column_meaning: str | None = None,
        measure_type: str | None = None,
        confirm: bool = False,
        reason: str = "",
    ) -> str:
        _, is_restr, _ = _tool_access()
        if is_restr:
            raise PermissionDeniedError("catalog_propose", "catalog_propose_fact", "受限账号或访问密钥无权写入数据目录")
        perm_cat = "catalog_confirm" if confirm else "catalog_propose"
        await ctx.permissions.check_or_ask(
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            category=perm_cat,
            tool_name="catalog_propose_fact",
            summary=f"{'确认' if confirm else '提议'} `{datasource}.{table}` 数据目录事实",
            arguments={
                "datasource": datasource,
                "table": table,
                "grain": grain,
                "business_date": business_date,
                "valid_filter": valid_filter,
                "column": column,
                "measure_type": measure_type,
                "confirm": confirm,
            },
            mode=ctx.mode,
            config=ctx.config,
            always_allowed=ctx.always_allowed,
            interactive_wait=ctx.interactive_permissions,
        )

        async with SessionLocal() as db:
            ds = await _find_datasource(db, datasource)
            schema_tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
            if valid_filter:
                t_meta = schema_tables.get(table) if isinstance(schema_tables.get(table), dict) else None
                prob = sqlcheck.valid_filter_problem(valid_filter, t_meta, kind=ds.kind, table=table)
                if prob:
                    return f"有效记录过滤条件校验未通过：{prob}"

            entry = await data_catalog.read_entry(db, ds.id, table)
            notes = dict(entry.notes) if (entry and isinstance(entry.notes, dict)) else {}
            status_val = "confirmed" if confirm else "inferred"
            src_val = "human" if confirm else "ai_draft"

            def _item(val: Any) -> dict[str, Any]:
                it: dict[str, Any] = {"value": val, "status": status_val, "source": src_val}
                if reason:
                    it["reason"] = reason[:200]
                return it

            if grain:
                notes["grain"] = _item(grain)
            if business_date:
                notes["business_date"] = _item({"column": business_date})
            if valid_filter:
                notes["valid_filter"] = _item(valid_filter)
            if column and (column_meaning or measure_type):
                cols_dict = dict(notes.get("columns") or {})
                c_note = dict(cols_dict.get(column) or {})
                if column_meaning:
                    c_note["label"] = _item(column_meaning)
                if measure_type:
                    canonical_measure = "flow" if measure_type == "additive" else measure_type
                    c_note["measure"] = _item(canonical_measure)
                cols_dict[column] = c_note
                notes["columns"] = cols_dict

            from app.db.models import CatalogNote

            row = (
                await db.execute(
                    select(CatalogNote).where(
                        CatalogNote.source_id == ds.id,
                        CatalogNote.table_name == table,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = CatalogNote(
                    source_id=ds.id,
                    table_name=table,
                    notes=notes,
                    version=1,
                    updated_by="harness",
                )
                db.add(row)
            else:
                row.notes = notes
                row.version = int(row.version or 1) + 1
                row.updated_by = "harness"
            await db.commit()
            return (
                f"已写入 `{ds.name}.{table}` 数据目录（版本 v{row.version}，状态：`{status_val}`）。"
                "后续 SQL 检查将即时应用该事实。"
            )

    async def _catalog_entities() -> str:
        from app.data.entities import entity_to_dict

        _, is_restr, _ = _tool_access()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            raw_entities = await list_entities(db)
            entities = [entity_to_dict(e) if not isinstance(e, dict) else dict(e) for e in raw_entities]
            if is_restr and allowed_sids is not None:
                filtered: list[dict[str, Any]] = []
                for e in entities:
                    bindings = [
                        b
                        for b in (e.get("bindings") or [])
                        if isinstance(b, dict) and b.get("source_id") in allowed_sids
                    ]
                    if not bindings:
                        continue
                    e_copy = dict(e)
                    e_copy["bindings"] = bindings
                    e_copy["relations"] = [
                        r
                        for r in (e.get("relations") or [])
                        if isinstance(r, dict)
                        and r.get("status") == "confirmed"
                        and (not r.get("join_source_id") or r.get("join_source_id") in allowed_sids)
                    ]
                    e_copy["event_bindings"] = [
                        ev
                        for ev in (e.get("event_bindings") or [])
                        if isinstance(ev, dict)
                        and ev.get("status") == "confirmed"
                        and ev.get("source_id") in allowed_sids
                    ]
                    filtered.append(e_copy)
                entities = filtered
        if not entities:
            return "当前尚未定义可用的标准业务实体映射。"
        return "# 标准业务实体桥\n" + json.dumps(entities[:30], ensure_ascii=False, indent=2)

    async def _caliber_list() -> str:
        _, is_restr, principal = _tool_access()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            metrics = await list_metrics(db)
            if allowed_sids is not None:
                metrics = [m for m in metrics if m.source_id in allowed_sids]
            wfs = list(
                (
                    await db.execute(
                        select(Workflow).where(Workflow.published_version.is_not(None)).order_by(Workflow.updated_at.desc())
                    )
                ).scalars()
            )
            if is_restr and principal is not None:
                from app.api import deps

                visible_wfs = []
                for wf in wfs:
                    if await deps.can_read_workflow(principal, wf.id):
                        visible_wfs.append(wf)
                wfs = visible_wfs
            lines = ["# 受管语义指标与已发布口径卡"]
            if metrics:
                lines.append("\n## 语义指标（可直接调 `caliber_query`）")
                for m in metrics:
                    d = metric_to_dict(m)
                    dims = ", ".join(str(x.get("key")) for x in (d.get("dimensions") or []) if isinstance(x, dict))
                    if is_restr:
                        lines.append(
                            f"- **`{m.key}`**（{m.name}）"
                            + (f" · 可分组维度：{dims}" if dims else "")
                        )
                    else:
                        lines.append(
                            f"- **`{m.key}`**（{m.name}，表 `{m.table_name}`，公式 `{m.sql_expression}`）"
                            + (f" · 可分组维度：{dims}" if dims else "")
                        )
            else:
                lines.append("- （暂无语义指标卡片）")

            caliber_wfs = [
                wf
                for wf in wfs
                if any(
                    isinstance(n, dict) and n.get("type") == "metrics"
                    for n in ((wf.graph or {}).get("nodes") or [])
                )
            ]
            if caliber_wfs:
                lines.append("\n## 已发布受管口径工作流")
                for wf in caliber_wfs[:20]:
                    lines.append(f"- `{wf.id}`：{wf.name}（已发布版本 v{wf.published_version}）")
            return "\n".join(lines)

    async def _caliber_query(
        metric_key: str,
        date_from: str | None = None,
        date_to: str | None = None,
        group_by: list[str] | None = None,
        group_by_date: bool = False,
        time_grain: str | None = None,
        filters: dict[str, Any] | None = None,
        limit: int = 200,
    ) -> str:
        _, is_restr, _ = _tool_access()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            m = await get_metric(db, metric_key)
            if allowed_sids is not None and m.source_id not in allowed_sids:
                raise PermissionDeniedError("datasource_read", "caliber_query", f"当前访问密钥或账号没有查询口径 `{metric_key}` 的权限")
            ds = await db.get(DataSource, m.source_id)
            if ds is None or (allowed_sids is not None and not ds.enabled):
                raise ValueError(f"语义指标 `{metric_key}` 关联的数据源不可用")
            sql_str, _ = compile_metric_sql(
                m,
                source=ds,
                date_from=date_from,
                date_to=date_to,
                group_by=group_by,
                group_by_date=group_by_date,
                time_grain=time_grain,
                filters=filters,
                limit=limit,
            )
            sql = str(sql_str)
            ds_name = ds.name
            m_name = m.name

        q_alias, snap, diag = await execute_and_record_query(
            ctx,
            datasource_name=ds_name,
            sql=sql,
            direct_metric_key=metric_key,
        )
        m_alias = ctx.next_metric_alias()
        ctx.evidence_catalog[m_alias] = {
            "kind": "metric",
            "alias": m_alias,
            "metric_key": metric_key,
            "metric_name": m_name,
            "query_alias": q_alias,
            "artifact": snap.get("schema_artifact"),
        }
        anom_hint = ""
        if group_by_date and not group_by and ctx.config.attribution.auto_l0_hint_on_trend:
            from agentlab_harness.attribution import quick_l0_anomaly_check

            l0_chk = quick_l0_anomaly_check(
                snap["columns"],
                snap["rows"],
                z_threshold=float(ctx.config.attribution.mad_z_threshold),
            )
            if l0_chk.get("is_anomaly"):
                ctx.bus.publish(
                    "anomaly.detected",
                    session_id=ctx.session_id,
                    turn_id=ctx.turn_id,
                    run_id=ctx.run_id,
                    data={"metric_key": metric_key, "metric_name": m_name, "query_alias": q_alias, **l0_chk},
                )
                anom_hint = (
                    f"\n\n【异动线索提示】检测到 `{l0_chk.get('period')}` 数值（`{l0_chk.get('value')}`）偏离历史稳健基线"
                    f"（稳健 `z={l0_chk.get('z_mad')}`）。如需开展对象拓扑与异常事件下钻，请调用 `attribution_investigate(metric_key='{metric_key}')`。"
                )
        sql_line = "" if is_restr else f"编译 SQL：`{sql}`\n"
        return (
            f"【证据 {q_alias} · 受管口径 `{metric_key}`（{m_name}）】\n"
            f"{sql_line}"
            f"引用写法：单元格写 `[[v:{q_alias}.r0.{snap['columns'][-1] if snap['columns'] else 'value'}]]`，整表写 `[[table:{q_alias}]]`。\n\n"
            + _format_markdown_preview(snap["columns"], snap["rows"])
            + anom_hint
        )

    async def _caliber_prove_sql(
        sql: str,
        metric_key: str | None = None,
        datasource: str | None = None,
    ) -> str:
        from app.data.sql_semantics import explain_sql_diff

        _, is_restr, _ = _tool_access()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            ds = (
                await _find_datasource(db, datasource, allowed_source_ids=allowed_sids)
                if datasource
                else None
            )
            if metric_key:
                m = await get_metric(db, metric_key)
                if allowed_sids is not None and m.source_id not in allowed_sids:
                    raise PermissionDeniedError("datasource_read", "caliber_prove_sql", f"当前访问密钥或账号没有核验口径 `{metric_key}` 的权限")
                if ds is None and m.source_id:
                    ds = await db.get(DataSource, m.source_id)
                eff_ds = ds or DataSource(id="tmp", name="tmp", kind="sqlite")
                target_sql_str, _ = compile_metric_sql(m, source=eff_ds)
                target_sql = str(target_sql_str)
                dialect = ds.kind if ds else "sqlite"
                schema_cache = ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None
                diff = await asyncio.to_thread(
                    explain_sql_diff,
                    sql,
                    target_sql,
                    dialect=dialect,
                    schema=schema_cache,
                    labels=("候选 SQL", f"受管口径 {m.key}"),
                )
                if diff.equivalent:
                    sql_note = "" if is_restr else f"\n标准口径 SQL：`{target_sql}`"
                    return f"【等价已证明】候选 SQL 与受管口径 `{m.key}`（{m.name}）在 `{dialect}` 方言下 AST 语义完全等价。{sql_note}"
                lines = [
                    f"【不等价】候选 SQL 与受管口径 `{m.key}`（{m.name}）存在 {len(diff.items)} 处语义差异：",
                ]
                if not is_restr:
                    lines.append(f"标准口径 SQL：`{target_sql}`")
                for it in diff.items:
                    lines.append(f"- [{it.aspect}] {it.text}")
                return "\n".join(lines)

            if is_restr and ds is None:
                raise PermissionDeniedError("datasource_read", "caliber_prove_sql", "受限账号或访问密钥核验口径等价性时必须指定已授权的数据源或指标")
            proof = await prove_caliber_equivalence(
                db,
                source_id=ds.id if ds else None,
                source_kind=ds.kind if ds else "sqlite",
                schema_cache=ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None,
                sql=sql,
            )
            payload = proof.to_dict()
            if is_restr:
                payload.pop("target_sql", None)
                payload.pop("compiled_sql", None)
            return json.dumps(payload, ensure_ascii=False, indent=2)

    async def _caliber_interchange(action: str, metric_key: str | None = None) -> str:
        _, is_restr, _ = _tool_access()
        if is_restr:
            raise PermissionDeniedError("caliber_promote", "caliber_interchange", "受限账号或访问密钥无权导出或晋升语义口径")
        if action == "promote_to_caliber":
            if not metric_key:
                return "请提供 `metric_key`。"
            await ctx.permissions.check_or_ask(
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                category="caliber_promote",
                tool_name="caliber_interchange",
                summary=f"将语义指标 `{metric_key}` 晋升为受管口径卡工作流",
                arguments={"action": action, "metric_key": metric_key},
                mode=ctx.mode,
                config=ctx.config,
                always_allowed=ctx.always_allowed,
                interactive_wait=ctx.interactive_permissions,
            )
            async with SessionLocal() as db:
                m_row = await get_metric(db, metric_key)
                promoted = await promote_metric_to_caliber(db, m_row)
                draft_info = promoted["caliber_draft"]
                wf = Workflow(
                    name=f"受管口径 · {draft_info.get('title') or metric_key}",
                    description=f"由语义指标 `{metric_key}` 晋升生成的标准四节点口径工作流",
                    graph=draft_info["graph_draft"],
                    tags=["caliber", "harness"],
                )
                db.add(wf)
                await db.commit()
                await db.refresh(wf)
            return f"已将 `{metric_key}` 晋升为受管口径工作流 `{wf.id}`（名称：{wf.name}）。"

        fmt = "metricflow_yaml" if action == "export_metricflow_yaml" else "osi"
        async with SessionLocal() as db:
            exported = await export_semantic_interchange(db, fmt=fmt)
        if isinstance(exported, dict) and "yaml" in exported:
            return str(exported["yaml"])
        return json.dumps(exported, ensure_ascii=False, indent=2)

    async def _workflow_list() -> str:
        from app.core.artifact_store import graph_hash

        _, is_restr, principal = _tool_access()
        async with SessionLocal() as db:
            wfs = list((await db.execute(select(Workflow).order_by(Workflow.updated_at.desc()))).scalars())
        if is_restr and principal is not None:
            from app.api import deps

            visible = []
            for wf in wfs:
                if await deps.can_read_workflow(principal, wf.id):
                    visible.append(wf)
            wfs = visible
        if not wfs:
            return "当前暂无可用工作流。"
        lines = ["# 编排工作流清单"]
        for wf in wfs[:30]:
            nodes = ((wf.graph or {}).get("nodes") or []) if isinstance(wf.graph, dict) else []
            gh = graph_hash(wf.graph)[:10] if isinstance(wf.graph, dict) else "-"
            pub = f"已发布 v{wf.published_version}" if wf.published_version else "草稿"
            lines.append(f"- `{wf.id}`：**{wf.name}**（{pub}，{len(nodes)} 节点，图指纹 `{gh}`）")
        return "\n".join(lines)

    async def _workflow_inspect(workflow_id: str) -> str:
        _, is_restr, principal = _tool_access()
        if is_restr and principal is not None:
            from app.api import deps

            if not await deps.can_read_workflow(principal, workflow_id):
                raise PermissionDeniedError("workflow_run", "workflow_inspect", f"当前访问密钥或账号无权查看工作流 `{workflow_id}`")
        async with SessionLocal() as db:
            wf = await db.get(Workflow, workflow_id)
            if wf is None:
                return f"工作流 `{workflow_id}` 不存在。"
            g = wf.graph or {}
            nodes_summary = [
                f"  - `{n.get('id')}` [{n.get('type')}] {(n.get('data') or {}).get('label') or ''}"
                for n in (g.get("nodes") or [])
                if isinstance(n, dict)
            ]
            return (
                f"# 工作流 `{wf.name}` (`{wf.id}`)\n"
                f"状态：{'已发布 v' + str(wf.published_version) if wf.published_version else '草稿'}\n"
                f"说明：{wf.description or '无'}\n"
                "节点拓扑：\n" + "\n".join(nodes_summary)
            )

    async def _workflow_lint(workflow_id: str, level: str = "governed") -> str:
        from app.engine import governance
        from app.engine.schema import GraphSpec
        from app.providers.factory import list_providers

        _, is_restr, principal = _tool_access()
        if is_restr and principal is not None:
            from app.api import deps

            if not await deps.can_read_workflow(principal, workflow_id):
                raise PermissionDeniedError("workflow_run", "workflow_lint", f"当前访问密钥或账号无权检查工作流 `{workflow_id}`")
        async with SessionLocal() as db:
            wf = await db.get(Workflow, workflow_id)
            if wf is None:
                return f"工作流 `{workflow_id}` 不存在。"
            spec = GraphSpec.model_validate(wf.graph or {"nodes": [], "edges": []})
            src_names = sqlcheck.graph_sources(spec)
            checkers = await sqlcheck.load_checkers_by_name(db, src_names) if src_names else {}
            providers = await list_providers(db)
            res = governance.lint_for_publish(spec, level=level, checkers=checkers, providers=providers)

        lines = [f"# 工作流 `{wf.name}` 发布与证据门禁检查（目标等级：`{level}`）"]
        lines.append(f"结论：{'通过' if res.ok else '未通过'}")
        for issue in getattr(res, "issues", []) or []:
            lines.append(f"- [{getattr(issue, 'level', 'error')}] 节点 `{getattr(issue, 'node_id', '-')}`：{getattr(issue, 'message', issue)}")
        return "\n".join(lines)

    async def _workflow_solidify(name: str, description: str = "", report_template: str | None = None) -> str:
        _, is_restr, _ = _tool_access()
        if is_restr:
            raise PermissionDeniedError("workflow_run", "workflow_solidify", "受限账号或访问密钥无权固化生成工作流")
        res = await solidify_session_to_workflow(
            session_id=ctx.session_id,
            evidence_catalog=ctx.evidence_catalog,
            name=name,
            description=description,
            report_template=report_template,
        )
        ctx.solidified_workflows.append(res)
        ctx.bus.publish(
            "session.solidified",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data=res,
        )
        return (
            f"已将当前会话固化为受管 DAG 工作流 **`{res['name']}`**（ID：`{res['workflow_id']}`，图哈希：`{res['graph_hash'][:12]}`）。\n"
            f"包含 {res['nodes_count']} 个编排节点、{res['metrics_count']} 项受控口径卡指标，门禁预检：{'通过' if res['lint_valid'] else '待完善'}。\n"
            f"画布查看地址：`{res['studio_path']}`"
        )

    async def _ontology_inspect(include_proposed: bool = True) -> str:
        from app.ledger.ontology import build_published_ontology_graph

        _, is_restr, _ = _tool_access()
        async with SessionLocal() as db:
            allowed_sids = await _allowed_tool_source_ids(db)
            graph_data = await build_published_ontology_graph(
                db,
                include_proposed=False if is_restr else include_proposed,
            )
            allowed_metric_keys: set[str] | None = None
            if is_restr and allowed_sids is not None:
                allowed_metric_keys = {m.key for m in await list_metrics(db) if m.source_id in allowed_sids}
        ents = graph_data.get("entities") or []
        rels = graph_data.get("entity_relations") or []
        evts = graph_data.get("event_bindings") or []
        mlinks = graph_data.get("semantic_metric_links") or []
        if is_restr and allowed_sids is not None:
            ents = [
                {
                    **e,
                    "bindings": [
                        b for b in (e.get("bindings") or [])
                        if isinstance(b, dict) and b.get("source_id") in allowed_sids
                    ],
                }
                for e in ents
                if any(
                    isinstance(b, dict) and b.get("source_id") in allowed_sids
                    for b in (e.get("bindings") or [])
                )
            ]
            allowed_ent_keys = {e.get("key") for e in ents}
            rels = [
                r
                for r in rels
                if r.get("from_entity_key") in allowed_ent_keys
                and r.get("target_entity_key") in allowed_ent_keys
                and (not r.get("join_source_id") or r.get("join_source_id") in allowed_sids)
            ]
            evts = [
                ev
                for ev in evts
                if ev.get("entity_key") in allowed_ent_keys and ev.get("source_id") in allowed_sids
            ]
            mlinks = [
                lk
                for lk in mlinks
                if allowed_metric_keys is not None
                and lk.get("from_metric_key") in allowed_metric_keys
                and lk.get("target_metric_key") in allowed_metric_keys
            ]
        lines = [
            f"# 对象—关系—事件本体图谱总览（标准实体 {len(ents)} 个 · 拓扑关系 {len(rels)} 条 · 事件绑定 {len(evts)} 条 · 指标关系 {len(mlinks)} 条）"
        ]
        if ents:
            lines.append("\n## 标准业务实体")
            for e in ents[:30]:
                b_cnt = len(e.get("bindings") or [])
                lines.append(f"- **`{e['key']}`**（{e['label']}，ID：`{e['id']}`，表列绑定 {b_cnt} 处）")
        if rels:
            lines.append("\n## 对象间拓扑关系（`relations`）")
            for r in rels[:40]:
                pe = r.get("probe_evidence") or {}
                p_badge = ""
                if pe.get("probed"):
                    p_badge = f" · 探针命中率 `{float(pe.get('join_hit_rate') or 0.0) * 100:.0f}%` / 实测 `{pe.get('empirical_cardinality')}`"
                    if pe.get("fanout_risk"):
                        p_badge += " [扇出风险]"
                lines.append(
                    f"- [{r.get('status')}] ID=`{r.get('id')}`：`{r.get('from_entity_key')}` --[`{r.get('relation_type')}` ({r.get('cardinality')})]--> `{r.get('target_entity_key')}`"
                    f"（经 `{r.get('join_source_name')}.{r.get('join_table')}`：`{r.get('from_column')} -> {r.get('to_column')}`）{p_badge}"
                )
        if evts:
            lines.append("\n## 离散异常事件流绑定（`event_bindings`）")
            for ev in evts[:40]:
                pe = ev.get("probe_evidence") or {}
                p_badge = f" · 记录 `{pe.get('total_rows')}` 行 / 类型 `{pe.get('distinct_event_types')}` 种" if pe.get("probed") else ""
                lines.append(
                    f"- [{ev.get('status')}] ID=`{ev.get('id')}`：实体 `{ev.get('entity_key')}` -> `{ev.get('source_name')}.{ev.get('table_name')}`"
                    f"（关联列 `{ev.get('entity_column')}`，时间列 `{ev.get('timestamp_column')}`，类型列 `{ev.get('event_type_column')}`）{p_badge}"
                )
        if mlinks:
            lines.append("\n## 语义指标因子与上游驱动关系（`links`）")
            for lk in mlinks[:40]:
                extra = f"role={lk.get('role')}" if lk.get("kind") == "factor" else f"entity={lk.get('entity_key')}, lag={lk.get('lag_periods')}"
                lines.append(
                    f"- [{lk.get('status')}] ID=`{lk.get('id')}`：`{lk.get('from_metric_key')}` --[`{lk.get('kind')}` ({extra})]--> `{lk.get('target_metric_key')}`"
                )
        return "\n".join(lines)

    async def _ontology_discover(datasource: str | None = None, note: str = "", dry_run: bool = False) -> str:
        from app.data import entity_discovery

        _, is_restr, _ = _tool_access()
        if is_restr:
            raise PermissionDeniedError("ontology_propose", "ontology_discover", "受限账号或访问密钥无权执行本体自动发现")
        await ctx.permissions.check_or_ask(
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            category="ontology_propose",
            tool_name="ontology_discover",
            summary="自动扫描候选对象关系拓扑、离散事件流绑定与指标因子并执行只读数据探针",
            arguments={"datasource": datasource, "note": note, "dry_run": dry_run},
            mode=ctx.mode,
            config=ctx.config,
            always_allowed=ctx.always_allowed,
            interactive_wait=ctx.interactive_permissions,
        )
        async with SessionLocal() as db:
            src_ids: list[str] | None = None
            if datasource:
                ds = await _find_datasource(db, datasource)
                src_ids = [ds.id]
            res = await entity_discovery.discover_ontology_candidates(
                db,
                source_ids=src_ids,
                note=note,
                use_llm=True,
                auto_apply_proposed=not dry_run,
                actor="harness_discovery",
            )
        ctx.bus.publish(
            "ontology.discovered",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data=res,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    async def _ontology_review(
        subject_kind: str,
        subject_key: str,
        target_kind: str,
        item_id: str,
        status: str,
        reason: str = "",
    ) -> str:
        from app.data.entities import entity_to_dict, get_entity, get_entity_by_key, review_entity_item
        from app.data.semantic_metrics import review_metric_link

        _, is_restr, _ = _tool_access()
        if is_restr:
            raise PermissionDeniedError("ontology_confirm", "ontology_review", "受限账号或访问密钥无权审阅修改本体图谱")
        await ctx.permissions.check_or_ask(
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            category="ontology_confirm",
            tool_name="ontology_review",
            summary=f"审阅本体关系项 `{subject_kind}:{subject_key}/{target_kind}/{item_id}` -> `{status}`",
            arguments={
                "subject_kind": subject_kind,
                "subject_key": subject_key,
                "target_kind": target_kind,
                "item_id": item_id,
                "status": status,
                "reason": reason,
            },
            mode=ctx.mode,
            config=ctx.config,
            always_allowed=ctx.always_allowed,
            interactive_wait=ctx.interactive_permissions,
        )
        async with SessionLocal() as db:
            if subject_kind == "metric" or target_kind == "link":
                mrow = await review_metric_link(
                    db,
                    subject_key,
                    link_id=item_id,
                    status=status,
                    reason=reason,
                    actor="harness_reviewer",
                )
                await db.commit()
                out = {"subject_kind": "metric", "metric": metric_to_dict(mrow)}
            else:
                ent = await get_entity_by_key(db, subject_key) or await get_entity(db, subject_key)
                if ent is None:
                    raise ValueError(f"找不到标准业务实体 `{subject_key}`")
                erow = await review_entity_item(
                    db,
                    ent.id,
                    target_kind=target_kind,
                    item_id=item_id,
                    status=status,
                    reason=reason,
                    actor="harness_reviewer",
                )
                await db.commit()
                out = {"subject_kind": "entity", "entity": entity_to_dict(erow)}
        ctx.bus.publish(
            "ontology.reviewed",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"subject_kind": subject_kind, "subject_key": subject_key, "item_id": item_id, "status": status},
        )
        return json.dumps(out, ensure_ascii=False, indent=2)

    async def _attribution_investigate(
        metric_key: str,
        target_period: str | None = None,
        base_period: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        time_grain: str | None = None,
        max_object_hops: int | None = None,
        force_drill: bool = False,
    ) -> str:
        from agentlab_harness.attribution import format_attribution_markdown, run_autonomous_attribution

        tree = await run_autonomous_attribution(
            ctx,
            metric_key=metric_key,
            target_period=target_period,
            base_period=base_period,
            date_from=date_from,
            date_to=date_to,
            time_grain=time_grain,
            max_object_hops=max_object_hops,
            force_drill=force_drill,
        )
        return format_attribution_markdown(tree)

    async def _decision_list_methods(domain: str | None = None) -> str:
        from agentlab_harness.decision import get_active_decision_engine

        methods = get_active_decision_engine().registry.list_methods(domain=domain)
        return json.dumps({"count": len(methods), "methods": methods}, ensure_ascii=False, indent=2)

    async def _decision_evaluate(
        decision_domain: str = "",
        method_id: str | None = None,
        autonomy_level: str | None = None,
        trigger_event: str = "",
        facts: dict[str, Any] | None = None,
        policy_overrides: dict[str, Any] | None = None,
        assumptions_override: dict[str, Any] | None = None,
        hard_constraints: list[str] | None = None,
        simulation_config: dict[str, Any] | None = None,
        shadow: bool = False,
    ) -> str:
        from agentlab_harness.decision import DecisionRequest, get_active_decision_engine

        owner, _, _ = _tool_access()
        req = DecisionRequest.model_validate(
            {
                "decision_domain": decision_domain,
                "method_id": method_id,
                "autonomy_level": autonomy_level,
                "trigger_event": trigger_event,
                "facts": dict(facts or {}),
                "policy_overrides": dict(policy_overrides or {}),
                "assumptions_override": dict(assumptions_override or {}),
                "hard_constraints": list(hard_constraints or []),
                "simulation_config": dict(simulation_config or {}),
                "shadow": shadow,
                "session_id": ctx.session_id,
                "owner": owner,
            }
        )
        out = await get_active_decision_engine().evaluate(req, persist=True, seal=True)
        return json.dumps(out.model_dump(), ensure_ascii=False, indent=2)

    async def _decision_simulate(
        decision_id: str,
        assumptions_override: dict[str, Any] | None = None,
        policy_overrides: dict[str, Any] | None = None,
        hard_constraints: list[str] | None = None,
        facts_override: dict[str, Any] | None = None,
    ) -> str:
        from agentlab_harness.decision import get_active_decision_engine

        owner, is_restr, _ = _tool_access()
        eng = get_active_decision_engine()
        if is_restr:
            rec = await eng.get_record(decision_id)
            if rec is None:
                raise PermissionDeniedError("datasource_read", "decision_simulate", f"决策 `{decision_id}` 不存在或无权访问")
            if not owner or rec.get("owner") not in (owner, None, "") and rec.get("owner_key") != owner:
                raise PermissionDeniedError("datasource_read", "decision_simulate", "没有权限推演其他账号或密钥的决策记录")
        out = await eng.simulate(
            decision_id,
            assumptions_override=dict(assumptions_override or {}),
            policy_overrides=dict(policy_overrides or {}),
            hard_constraints=hard_constraints,
            facts_override=dict(facts_override or {}),
        )
        return json.dumps(out.model_dump(), ensure_ascii=False, indent=2)

    async def _decision_execute(
        decision_id: str,
        option_id: str | None = None,
        shadow: bool = True,
        environment: str = "simulated",
        override_reason_code: str | None = None,
        override_note: str = "",
    ) -> str:
        from agentlab_harness.decision import get_active_decision_engine

        owner, is_restr, _ = _tool_access()
        eng = get_active_decision_engine()
        if is_restr:
            rec = await eng.get_record(decision_id)
            if rec is None:
                raise PermissionDeniedError("decision_execute", "decision_execute", f"决策 `{decision_id}` 不存在或无权访问")
            if not owner or (rec.get("owner") != owner and rec.get("owner_key") != owner):
                raise PermissionDeniedError("decision_execute", "decision_execute", "没有权限执行其他账号或密钥的决策记录")
            if environment in ("prod", "test"):
                raise PermissionDeniedError("decision_execute", "decision_execute", "受限账号或访问密钥仅允许在 simulated 环境中调用决策执行工具")
        if not shadow:
            await ctx.permissions.check_or_ask(
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                category="decision_execute",
                tool_name="decision_execute",
                summary=f"为企业决策 `{decision_id}` 方案 `{option_id or '推荐方案'}` 提交审批",
                arguments={
                    "decision_id": decision_id,
                    "option_id": option_id,
                    "environment": environment,
                    "shadow": shadow,
                },
                mode=ctx.mode,
                config=ctx.config,
                always_allowed=ctx.always_allowed,
                interactive_wait=ctx.interactive_permissions,
            )
        # Agent 工具调用始终提交待办收件箱审批，严禁跳过人工签批
        res = await eng.submit_approval(
            decision_id,
            option_id=option_id,
            actor=owner or "agent",
            override_reason_code=override_reason_code,
            override_reason_note=override_note,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    async def _decision_replay_policy(
        method_id: str | None = None,
        decision_domain: str | None = None,
        policy_overrides: dict[str, Any] | None = None,
        hard_constraints_override: list[str] | None = None,
        limit: int = 100,
    ) -> str:
        from agentlab_harness.decision import get_active_decision_engine
        from agentlab_harness.decision.experimental.replay import run_policy_replay
        from agentlab_harness.decision.schema import PolicyReplayRequest

        owner, is_restr, _ = _tool_access()
        eng = get_active_decision_engine()
        if not eng.experimental_enabled:
            raise PermissionDeniedError("datasource_read", "decision_replay_policy", "策略回放属于 experimental 功能，请设置 AGENTLAB_DECISION_EXPERIMENTAL=1 后启用")
        rows = await eng.list_records(owner_key=owner if is_restr else None, method_id=method_id, decision_domain=decision_domain, limit=limit)
        rep = await run_policy_replay(
            rows,
            PolicyReplayRequest(
                method_id=method_id,
                decision_domain=decision_domain,
                policy_overrides=dict(policy_overrides or {}),
                hard_constraints_override=hard_constraints_override,
                limit=limit,
            ),
            lambda r: eng.evaluate(r, persist=False, seal=False),
        )
        return json.dumps(rep.model_dump(), ensure_ascii=False, indent=2)

    tools: list[BaseTool] = [
        StructuredTool.from_function(
            coroutine=_datasource_list,
            name="datasource_list",
            description="列出当前工作区已接入的全部数据库与导入表格数据源、表数量、数据目录覆盖率与只读/遮罩状态。",
            args_schema=EmptyArgs,
        ),
        StructuredTool.from_function(
            coroutine=_datasource_schema,
            name="datasource_schema",
            description="查看数据源的表结构、字段类型以及绑定的【数据目录防错事实】（粒度、业务日期、有效记录过滤条件、度量可加性、码值）。写 SQL 前必须查看。",
            args_schema=SchemaArgs,
        ),
        StructuredTool.from_function(
            coroutine=_datasource_query,
            name="datasource_query",
            description="在指定数据源上执行受只读守卫保护的 SQL 查询，自动生成内容寻址快照【证据 Qn】、运行数据目录 7 类 SQL 语义检查与口径等价证明。",
            args_schema=QueryArgs,
        ),
        StructuredTool.from_function(
            coroutine=_catalog_inspect,
            name="catalog_inspect",
            description="查看数据源或单张物理表的数据目录审阅状态（推断/已验证/已确认）、粒度、有效记录条件与字段语义。",
            args_schema=CatalogInspectArgs,
        ),
        StructuredTool.from_function(
            coroutine=_catalog_check_sql,
            name="catalog_check_sql",
            description="不执行查询，按数据目录对 SQL 做 7 类算错数静态语义检查及受管口径等价预检。",
            args_schema=CatalogCheckSqlArgs,
        ),
        StructuredTool.from_function(
            coroutine=_catalog_propose_fact,
            name="catalog_propose_fact",
            description="向数据目录提议或确认表级/列级事实（粒度 grain、业务日期 business_date、有效过滤 valid_filter、度量类型 stock/ratio/additive）。",
            args_schema=CatalogProposeFactArgs,
        ),
        StructuredTool.from_function(
            coroutine=_catalog_entities,
            name="catalog_entities",
            description="查询跨数据源标准业务实体与底层物理表编码的映射桥。",
            args_schema=EmptyArgs,
        ),
        StructuredTool.from_function(
            coroutine=_caliber_list,
            name="caliber_list",
            description="列出工作区所有启用态受管语义指标（SemanticMetric）与已发布口径卡工作流。",
            args_schema=EmptyArgs,
        ),
        StructuredTool.from_function(
            coroutine=_caliber_query,
            name="caliber_query",
            description="按已发布的标准语义指标口径查询数值、时间趋势或维度下钻，自动生成【证据 Qn】并标记口径直接命中。",
            args_schema=CaliberQueryArgs,
        ),
        StructuredTool.from_function(
            coroutine=_caliber_prove_sql,
            name="caliber_prove_sql",
            description="形式化证明一条 SQL 与受管语义指标口径是否在 AST 语义上等价，若不等价则精确列出过滤/时间/聚合差异。",
            args_schema=CaliberProveArgs,
        ),
        StructuredTool.from_function(
            coroutine=_caliber_interchange,
            name="caliber_interchange",
            description="导出 OSI (Open Semantic Interchange) JSON、dbt MetricFlow YAML，或将语义指标晋升为四节点受管口径卡工作流。",
            args_schema=CaliberInterchangeArgs,
        ),
        StructuredTool.from_function(
            coroutine=_workflow_list,
            name="workflow_list",
            description="列出所有可视化 DAG 工作流、发布版本与图指纹哈希。",
            args_schema=EmptyArgs,
        ),
        StructuredTool.from_function(
            coroutine=_workflow_inspect,
            name="workflow_inspect",
            description="查看指定工作流的节点拓扑、受控口径卡与出具契约配置。",
            args_schema=WorkflowInspectArgs,
        ),
        StructuredTool.from_function(
            coroutine=_workflow_lint,
            name="workflow_lint",
            description="对指定工作流运行 G1–G5 受管发布与证据门禁检查。",
            args_schema=WorkflowLintArgs,
        ),
        StructuredTool.from_function(
            coroutine=_workflow_solidify,
            name="workflow_solidify",
            description="将当前 Harness 会话中已查实入账的查询（Q1..Qn）编译固化为带受控口径卡与三档出具契约的 DAG 工作流。",
            args_schema=WorkflowSolidifyArgs,
        ),
        StructuredTool.from_function(
            coroutine=_ontology_inspect,
            name="ontology_inspect",
            description="查看对象—关系—事件本体图谱：标准业务实体、对象间拓扑边（含探针命中率与扇出风险）、离散事件表绑定及指标因子关系。",
            args_schema=OntologyInspectArgs,
        ),
        StructuredTool.from_function(
            coroutine=_ontology_discover,
            name="ontology_discover",
            description="自动扫描数据源与语义指标，发现候选对象拓扑关系、离散事件表绑定与指标因子，执行只读 SQL 实测探针并存为待确认（proposed）提案。",
            args_schema=OntologyDiscoverArgs,
        ),
        StructuredTool.from_function(
            coroutine=_ontology_review,
            name="ontology_review",
            description="人工审阅确认（confirmed）或驳回（rejected）单条对象拓扑关系、离散事件表绑定、表列绑定或指标因子关系。",
            args_schema=OntologyReviewArgs,
        ),
        StructuredTool.from_function(
            coroutine=_attribution_investigate,
            name="attribution_investigate",
            description="对指定语义指标执行四步漏斗自主异动归因（L0 MAD 门禁 -> L1 构成因子拆解 -> L2 异动对象队列定位 -> L3 跨源多跳拓扑穿透与对照组事件富集剪除），自动封存【归因树 ATn】。",
            args_schema=AttributionInvestigateArgs,
        ),
        StructuredTool.from_function(
            coroutine=_decision_list_methods,
            name="decision_list_methods",
            description="列出所有已注册的企业决策智能确定性求解方法（DecisionMethodSpec）、适用领域、硬约束与自动化等级。",
            args_schema=DecisionMethodsArgs,
        ),
        StructuredTool.from_function(
            coroutine=_decision_evaluate,
            name="decision_evaluate",
            description="调用确定性求解器执行 7 阶段企业决策评估（Stage 1–5）、有界反事实仿真与 SHA-256 封存，输出带权衡对比与证据链的 DecisionOutput（禁止模型心算）。",
            args_schema=DecisionEvaluateArgs,
        ),
        StructuredTool.from_function(
            coroutine=_decision_simulate,
            name="decision_simulate",
            description="对已有决策单调整业务假设或策略红线并执行确定性 What-If 反事实重算。",
            args_schema=DecisionSimulateArgs,
        ),
        StructuredTool.from_function(
            coroutine=_decision_execute,
            name="decision_execute",
            description="进入企业决策 Stage 6 分级授权执行（默认影子演练；L2 发起审批待办，L3 按护栏自动执行或升级人工）。",
            args_schema=DecisionExecuteArgs,
        ),
        StructuredTool.from_function(
            coroutine=_decision_replay_policy,
            name="decision_replay_policy",
            description="基于历史封存决策日志执行确定性策略回放（Policy Replay），量化候选新规的翻转率与拦截亏损单收益。",
            args_schema=DecisionReplayArgs,
        ),
    ]

    # 挂载平台内置的确定性分析算子工具集（analysis_decompose / baseline / trend / differ / comparable / rca / cohort / funnel / forecast ...）
    try:
        t_ctx = ToolContext(
            run_id=ctx.run_id,
            node_id="agent1",
            data_versions=Versions.CURRENT,
            force_readonly=(ctx.mode == "governed"),
            run_class="formal" if ctx.mode == "governed" else "exploratory",
            extra={SCOPE_KEY: ctx.analysis_scope},
        )
        builtin_analysis_tools = await build_tools(sorted(ANALYSIS_TOOLS), t_ctx)
        for a_tool in builtin_analysis_tools:
            tools.append(_wrap_analysis_tool(a_tool, ctx, load_artifact))
    except Exception:  # noqa: BLE001
        pass

    # 挂载全局与实例级自定义插件工具（实例级同名覆盖全局）
    from agentlab_harness.plugin import tool_registry

    custom_by_name: dict[str, BaseTool] = {}
    for ct in tool_registry.to_langchain_tools(ctx):
        custom_by_name[ct.name] = ct
    if ctx.extra_tools is not None and ctx.extra_tools is not tool_registry:
        for ct in ctx.extra_tools.to_langchain_tools(ctx):
            custom_by_name[ct.name] = ct

    existing_names = {t.name for t in tools}
    for cname, ctool in custom_by_name.items():
        if cname in existing_names:
            tools = [ctool if t.name == cname else t for t in tools]
        else:
            tools.append(ctool)

    return tools


_BUILTIN_TOOL_CATEGORIES: dict[str, str] = {
    "datasource_list": "datasource_read",
    "datasource_schema": "datasource_read",
    "datasource_query": "datasource_read",
    "catalog_inspect": "datasource_read",
    "catalog_check_sql": "datasource_read",
    "catalog_propose_fact": "catalog_propose",
    "catalog_entities": "datasource_read",
    "caliber_list": "datasource_read",
    "caliber_query": "datasource_read",
    "caliber_prove_sql": "datasource_read",
    "caliber_interchange": "caliber_promote",
    "workflow_list": "workflow_run",
    "workflow_inspect": "workflow_run",
    "workflow_lint": "workflow_run",
    "workflow_solidify": "workflow_run",
    "ontology_inspect": "datasource_read",
    "ontology_discover": "ontology_propose",
    "ontology_review": "ontology_confirm",
    "attribution_investigate": "datasource_read",
    "decision_list_methods": "datasource_read",
    "decision_evaluate": "datasource_read",
    "decision_simulate": "datasource_read",
    "decision_execute": "decision_execute",
    "decision_replay_policy": "datasource_read",
}


def _tool_parameters_schema(tool: BaseTool) -> dict[str, Any]:
    schema = getattr(tool, "args_schema", None)
    if schema is not None and hasattr(schema, "model_json_schema"):
        try:
            return schema.model_json_schema()
        except Exception:  # noqa: BLE001
            pass
    return {"type": "object", "properties": {}}


async def list_tool_descriptors(
    ctx: HarnessToolContext | None = None,
    *,
    extra_tools: Any = None,
) -> list[dict[str, Any]]:
    """列出当前 Harness 运行时可用工具的统一元数据（内置工具 + 分析算子 + 自定义/HTTP 插件工具）。"""
    from agentlab_harness.plugin import tool_registry

    if ctx is None:
        eff_ctx = HarnessToolContext(
            session_id="inspect",
            turn_id="inspect",
            run_id="inspect",
            mode="governed",
            config=HarnessConfig(),
            extra_tools=extra_tools,
        )
    else:
        eff_ctx = ctx

    tools = await build_harness_tools(eff_ctx)
    custom_meta: dict[str, dict[str, Any]] = {
        rt.name: rt.to_descriptor() for rt in tool_registry.list_tools()
    }
    if eff_ctx.extra_tools is not None and eff_ctx.extra_tools is not tool_registry:
        for rt in eff_ctx.extra_tools.list_tools():
            custom_meta[rt.name] = rt.to_descriptor()

    descriptors: list[dict[str, Any]] = []
    for t in tools:
        if t.name in custom_meta:
            descriptors.append(custom_meta[t.name])
            continue
        is_analysis = t.name.startswith("analysis_")
        descriptors.append(
            {
                "name": t.name,
                "description": t.description,
                "category": "datasource_read" if is_analysis else _BUILTIN_TOOL_CATEGORIES.get(t.name, "custom_tool"),
                "source": "analysis" if is_analysis else "builtin",
                "parameters": _tool_parameters_schema(t),
            }
        )
    return descriptors


async def invoke_harness_tool(
    ctx: HarnessToolContext,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在指定会话上下文中直接执行任意 Harness 工具（完整走权限、Hook、事件总线与证据入账）。"""
    import uuid as _uuid
    from agentlab_harness.plugin import emit_hooks

    tools = await build_harness_tools(ctx)
    tool_map = {t.name: t for t in tools}
    target = tool_map.get(tool_name)
    if target is None:
        raise KeyError(f"工具 `{tool_name}` 不存在。可用工具：{', '.join(sorted(tool_map))}")

    call_id = f"direct_{_uuid.uuid4().hex[:10]}"
    args_dict = dict(arguments or {})
    before_keys = set(ctx.evidence_catalog.keys())

    hook_in = await emit_hooks(
        "before_tool",
        {
            "session_id": ctx.session_id,
            "turn_id": ctx.turn_id,
            "run_id": ctx.run_id,
            "tool": tool_name,
            "args": args_dict,
        },
        local_hooks=ctx.hooks,
    )
    eff_args = hook_in.get("args") if isinstance(hook_in.get("args"), dict) else args_dict

    ctx.bus.publish(
        "tool.called",
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        run_id=ctx.run_id,
        data={"call_id": call_id, "tool": tool_name, "args": eff_args},
    )
    try:
        call_kwargs = dict(eff_args)
        schema = getattr(target, "args_schema", None)
        if schema is not None and hasattr(schema, "model_validate"):
            validated = schema.model_validate(eff_args)
            call_kwargs = {k: getattr(validated, k) for k in type(validated).model_fields}
        if target.coroutine is not None:
            raw_out = await target.coroutine(**call_kwargs)
        else:
            raw_out = await target.ainvoke(call_kwargs)
        out_str = raw_out if isinstance(raw_out, str) else json.dumps(raw_out, ensure_ascii=False, default=str)
        hook_out = await emit_hooks(
            "after_tool",
            {
                "session_id": ctx.session_id,
                "turn_id": ctx.turn_id,
                "run_id": ctx.run_id,
                "tool": tool_name,
                "args": eff_args,
                "result": out_str,
                "ok": True,
            },
            local_hooks=ctx.hooks,
        )
        final_out = str(hook_out.get("result") if "result" in hook_out else out_str)
        ctx.bus.publish(
            "tool.completed",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"call_id": call_id, "tool": tool_name, "preview": final_out[:500]},
        )
        added = [k for k in ctx.evidence_catalog if k not in before_keys]
        return {
            "ok": True,
            "call_id": call_id,
            "tool": tool_name,
            "output": final_out,
            "evidence_added": added,
        }
    except Exception as exc:
        ctx.bus.publish(
            "tool.failed",
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            run_id=ctx.run_id,
            data={"call_id": call_id, "tool": tool_name, "error": str(exc)},
        )
        raise


def _wrap_analysis_tool(tool: BaseTool, ctx: HarnessToolContext, loader: Any) -> BaseTool:
    """包装内置分析工具：解析返回的 `analysis_artifact + result`，登记 `A1..An` 至 `AnalysisScope` 与 `evidence_catalog` 并返回标准 `【分析 An】` 摘要。"""
    from app.analysis import contract
    from app.tools.analysis import reply_text

    orig_coro = tool.coroutine
    _ = loader

    async def _wrapped(**kwargs: Any) -> Any:
        if orig_coro is not None:
            out = await orig_coro(**kwargs)
        else:
            out = await tool.ainvoke(kwargs)

        parsed: Any = out
        if isinstance(out, str) and out.lstrip().startswith("{"):
            try:
                parsed = json.loads(out)
            except Exception:  # noqa: BLE001
                parsed = out

        if isinstance(parsed, dict) and parsed.get("analysis_artifact") and isinstance(parsed.get("result"), dict):
            art_id = str(parsed["analysis_artifact"])
            res_dict = parsed["result"]
            if ctx.analysis_scope is not None:
                a_alias = ctx.analysis_scope.add_result(res_dict, art_id)
            else:
                a_alias = "A1"
            base_entry = contract.ledger_entry(
                res_dict,
                node_id="agent1",
                exec_no=len(ctx.evidence_catalog) + 1,
                artifact=art_id,
            )
            entry = {
                **base_entry,
                "alias": a_alias,
                "phrase": res_dict.get("phrase") or "",
            }
            ctx.evidence_catalog[a_alias] = entry
            ctx.bus.publish(
                "evidence.recorded",
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                run_id=ctx.run_id,
                data={"alias": a_alias, "entry": entry},
            )
            return reply_text(a_alias, res_dict)
        return out

    return StructuredTool(
        name=tool.name,
        description=tool.description,
        args_schema=tool.args_schema,  # type: ignore[arg-type]
        coroutine=_wrapped,
    )
