"""独立语义指标库内置只读工具：metric_query。

设计原则：
1. 只执行 status="enabled" 的已启用指标卡片（SemanticMetric），确定性编译为单条只读 SELECT 语句。
2. 底层委托对应数据源的 `db_query__<源名>` 工具执行：自动继承上传快照版本锁定（data_versions）、
   普通使用者结果遮罩（MASK_RESULTS_OPTION）、只读守卫（READ_ONLY_OPTION）、数据目录 SQL 检查（SqlChecker）
   以及内容寻址查询快照落盘（query_snapshot），运行证据链与 `db_query__` 完全一致。
3. 支持按日期区间（date_from / date_to）、时间序列趋势（group_by_date / time_grain）、业务维度下钻（group_by）
   与标准业务实体值过滤（filters，自动把业务别名翻译为目标源底层编码）。
4. 当单日查询返回空或全 NULL 且配置了业务时间列时，在同一次调用结果内附带底表最新可用日期 `latest_available_date`，
   消除 Agent 多轮探查开销。
"""
from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.api import deps
from app.data import catalog
from app.data.engine import masked_columns
from app.data.entities import list_entities
from app.data.names import name_key
from app.data.semantic_metrics import (
    MetricInvalid,
    authorized_metric_source_ids,
    compile_metric_sql,
    find_companion_lookup_tables,
    is_empty_metric_result,
    probe_latest_metric_date,
)
from app.db.base import SessionLocal
from app.semantics.execution import BINDINGS, RECEIPT, bind_scope, execution_access, live_metrics
from app.tools.datasource import QUERY_PREFIX
from app.tools.registry import ToolContext, ToolGuide, Versions, build_tools, register

METRIC_QUERY = "metric_query"

METRIC_GUIDE = ToolGuide(
    id="semantic_metric.method@1",
    text=(
        "【语义指标查询纪律】\n"
        "当用户提问命中已启用的独立语义指标（metric_key）时，优先调用 `metric_query` 获取标准口径结果：\n"
        "- 查某一天传 `date_from` 与 `date_to` 为同一日期；查趋势或近 N 日明细传区间并设 `group_by_date=true`，"
        "可选 `time_grain`（`day` / `week` / `month` / `quarter` / `year` / `hour`）；\n"
        "- 需要原生计算环比、同比或各项占比时，直接传 `compare_mode`（`prev_period` 环比 / `yoy` 同比 / `pct_of_total` 占比），避免手工心算；\n"
        "- 按业务维度拆分传 `group_by`（填指标声明的维度 key）；按实体或维度筛选传 `filters`（可直接传业务名称，系统自动翻译底层编码）；\n"
        "- 若返回结果附带 `latest_available_date`（例如当日 T+1 尚未入库），可据此说明当日暂无数据或按需再查最新日期。"
    ),
)


class MetricQueryArgs(BaseModel):
    """按已启用的语义指标卡片（SemanticMetric）执行确定性聚合取数。"""

    metric: str = Field(description="要查询的语义指标 key、指标 id 或唯一指标名称")
    date_from: str | None = Field(default=None, description="可选：起始业务日期 YYYY-MM-DD（闭区间）")
    date_to: str | None = Field(default=None, description="可选：结束业务日期 YYYY-MM-DD（闭区间）")
    group_by_date: bool = Field(default=False, description="是否按时间序列分组输出趋势（如逐日、逐周、逐月、逐季、逐年）")
    time_grain: str | None = Field(
        default=None,
        description="可选：时间分组粒度 day | week | month | quarter | year | hour（配合 group_by_date=true 使用，默认按指标设定）",
    )
    group_by: list[str] = Field(
        default_factory=list,
        description="可选：按指标声明的维度 key 分组下钻，例如 ['area', 'store']",
    )
    filters: dict[str, Any] = Field(
        default_factory=dict,
        description="可选：按指标声明的维度过滤，例如 {'area': '西区'}（关联了标准业务实体的维度会自动翻译物理编码）",
    )
    compare_mode: Literal["none", "prev_period", "yoy", "pct_of_total"] = Field(
        default="none",
        description="可选：时间对比与占比计算模式 none | prev_period（环比）| yoy（同比）| pct_of_total（占总计百分比）",
    )
    limit: int = Field(default=200, ge=1, le=1000, description="分组查询最多返回行数，默认 200")

    @model_validator(mode="before")
    @classmethod
    def _accept_metric_key_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict) and "metric" not in data:
            for alt in ("metric_key", "key", "metric_id"):
                if alt in data and data[alt] is not None:
                    copied = dict(data)
                    copied["metric"] = copied.pop(alt)
                    return copied
        return data


@register(
    name=METRIC_QUERY,
    description="按已启用的独立语义指标卡片查询标准口径数值、时间趋势或维度拆解明细（自动应用有效记录过滤与标准业务实体编码转换）",
    category="data",
    args_schema=MetricQueryArgs,
    dangerous=False,
    needs_context=True,
    guide=METRIC_GUIDE,
)
async def run_metric_query(
    ctx: ToolContext,
    metric: str,
    date_from: str | None = None,
    date_to: str | None = None,
    group_by_date: bool = False,
    time_grain: str | None = None,
    group_by: list[str] | None = None,
    filters: dict[str, Any] | None = None,
    compare_mode: str = "none",
    limit: int = 200,
) -> str:
    from dataclasses import replace

    from app.chat import meaning

    requested = scope = ctx.run_options.get(meaning.OPTION)
    if scope:
        scope = meaning.member_scope(scope, metric)
        if scope is None or scope.get("metric_key") and metric != scope["metric_key"]:
            return "查询失败：只能查询本次已确认的指标。"
        params = meaning.metric_parameters(scope)
        date_from, date_to = params["date_from"], params["date_to"]
        if scope.get("grain"):
            group_by_date, time_grain = params["group_by_date"], params["time_grain"]
            group_by, compare_mode = params["group_by"], params["compare_mode"]
            limit = params.get("limit", limit)
            if group_by_date:
                from app.chat.query_period import period_count
                from datetime import date

                if period_count(date.fromisoformat(date_from), date.fromisoformat(date_to), time_grain) > limit:
                    return "查询失败：时间分组过多，请缩短查询范围或改用更粗的统计粒度。"
    async with SessionLocal() as session:
        actor = deps.current_principal() if deps.restricted() else ctx.started_by
        try:
            _, is_user_restricted, permitted_source_ids = await execution_access(
                session, actor, require_explicit=False, source_grants=authorized_metric_source_ids,
            )
            if requested and meaning.bound(requested):
                group = await bind_scope(session, requested, permitted_source_ids=permitted_source_ids,
                                         expected=ctx.run_options.get(BINDINGS))
                binding = group[metric]
            else:
                group = await live_metrics(session, [metric], permitted_source_ids=permitted_source_ids,
                                           allow_identifier=True)
                binding = next(iter(group.values()))
        except (PermissionError, ValueError) as exc:
            return f"查询失败：{exc}"
        row, ds = binding.metric, binding.source
        if scope and scope.get("metric_id") and scope.get("grain"):
            if dict(filters or {}) != dict(scope.get("metric_filters") or {}):
                return "查询失败：实际筛选条件与已确认的业务范围不一致。"
            filters = dict(sorted((filters or {}).items()))
        elif scope and scope.get("metric_id") and filters:
            from app.chat.metric_choice import unrequested_filter

            if unrequested_filter(filters, ctx.run_options.get("metric_question", "")):
                return "查询失败：请勿添加用户没有指定的筛选条件。需要按业务名称筛选时请使用用户原话。"
        check_template = bool(scope and row.calc_mode == "sql_template")
        if check_template:
            from app.chat.query_period import template_filters_problem

            if issue := template_filters_problem(row, filters):
                return f"查询失败：{issue}"
        entities = await list_entities(session)

        def compile_window(first, last):
            predicates: list[str] = []
            query, matches = compile_metric_sql(
                row,
                source=ds,
                entities=entities,
                include_text_timestamps=bool(scope),
                local_filter_codes=bool(scope and scope.get("metric_filters")),
                excluded_dimensions=(scope or {}).get("metric_exclusions", ()),
                date_from=first,
                date_to=last,
                group_by_date=group_by_date,
                time_grain=time_grain,
                group_by=group_by or [],
                filters=filters or {},
                filter_predicates=predicates if check_template else None,
                compare_mode=compare_mode,
                limit=limit,
            )
            if check_template:
                # Each bucket must independently prove its time and dimension predicates.
                from app.chat.query_period import period_mismatch

                issue = period_mismatch(query, dialect=ds.kind, date_column=row.date_column, registered_template=True,
                                        schema_cache=ds.schema_cache or {}, filter_predicates=predicates,
                                        start=first, end=last, grain=scope["grain"])
                if issue:
                    raise MetricInvalid(f"无法验证指标模板的业务范围。{issue}")
            return query, matches

        target_sql = None
        try:
            if scope and scope.get("comparison_kind"):
                from app.chat.intent_comparison import windows

                buckets = windows(scope)
                if len(buckets) != 2:
                    return "查询失败：无法确认这两个比较期间。"
                (a, b), (c, d) = buckets
                sql, alignments = compile_window(a.isoformat(), b.isoformat())
                target_sql, other = compile_window(c.isoformat(), d.isoformat())
                if alignments != other:
                    return "查询失败：两期的筛选对象不一致。"
            else:
                sql, alignments = compile_window(date_from, date_to)
        except MetricInvalid as exc:
            return f"查询失败：{exc}"

        if scope and scope.get("comparison"):
            from app.chat.intent_comparison import statement

            compared = statement(sql, scope, ds.kind, target_sql=target_sql)
            if not compared:
                return "查询失败：无法确认两期采用同一指标和统计粒度，请分别核对。"
            sql = compared

        sub_ctx = ctx
        if sub_ctx.data_versions is Versions.UNSET and not sub_ctx.run_id:
            # 工具试用等非运行上下文默认读当前版本
            sub_ctx = replace(ctx, data_versions=Versions.CURRENT)
        if scope:
            attest = {RECEIPT: binding.receipt()} if binding.definition_ref else {}
            sub_ctx = replace(sub_ctx, extra={**sub_ctx.extra, **attest, meaning.COMPILED: {
                "metric_id": row.id, "metric_name": row.name, "unit": row.unit or "",
                "metric_version": row.version, "metric_key": row.key,
                # A shared business object can use a different local dimension key per measure.
                **{k: scope[k] for k in ("metric_filters", "metric_filter_labels") if k in scope},
            }})
            if scope.get("metric_group"):
                from app.chat import intent_breakdown

                sub_ctx.extra[intent_breakdown.LABELS] = intent_breakdown.translations(scope, row, ds, entities)

        query_tool_name = f"{QUERY_PREFIX}{ds.name}"
        built = await build_tools([query_tool_name], sub_ctx, session=session)
        if not built:
            return f"查询失败：无法初始化数据源「{ds.name}」的查询工具"

        raw_res = await built[0].ainvoke({"sql": sql, "limit": limit})
        raw_str = raw_res if isinstance(raw_res, str) else json.dumps(raw_res, ensure_ascii=False, default=str)
        if not raw_str.lstrip().startswith("{"):
            return raw_str

        try:
            payload = json.loads(raw_str)
        except ValueError:
            return raw_str

        payload["metric"] = {
            "id": row.id,
            "key": row.key,
            "name": row.name,
            "unit": row.unit or "",
        }
        if is_user_restricted:
            payload.pop("sql", None)
        if alignments and not is_user_restricted:
            payload["entity_alignments"] = alignments
        elif alignments:
            payload["entity_alignments"] = [
                {
                    "dimension": a.get("dimension"),
                    "entity_key": a.get("entity_key"),
                    "entity_label": a.get("entity_label"),
                    "input": a.get("input"),
                    "canonical_label": a.get("canonical_label"),
                }
                for a in alignments
                if isinstance(a, Mapping)
            ]

        has_groups = bool(group_by_date or group_by)
        rows_data = payload.get("rows") if isinstance(payload.get("rows"), list) else []
        cols_data = [str(c).lower() for c in (payload.get("columns") or [])] if isinstance(payload.get("columns"), list) else []
        metric_col_idx = cols_data.index(row.key.lower()) if row.key.lower() in cols_data else -1
        all_metric_null = bool(
            has_groups
            and rows_data
            and all(
                isinstance(r, (list, tuple))
                and len(r) >= 2
                and (r[metric_col_idx] if -len(r) <= metric_col_idx < len(r) else r[-1]) is None
                for r in rows_data
            )
        )
        if all_metric_null:
            payload["all_metric_values_null"] = True
            payload["null_group_row_count"] = len(rows_data)
            if len(rows_data) > 5:
                payload["rows"] = rows_data[:5]

        is_empty_or_null = is_empty_metric_result(rows_data, has_groups=has_groups) or all_metric_null
        cache = ds.schema_cache if isinstance(ds.schema_cache, Mapping) else {}
        tables_map = (cache.get("tables") or {}) if isinstance(cache, Mapping) else {}
        if not scope and not is_user_restricted and is_empty_or_null and isinstance(tables_map, Mapping) and row.table_name:
            resolved_tbl = catalog.resolve_table_name(cache, row.table_name) or row.table_name
            masked_set = {name_key(c) for c in masked_columns(ds.options)}
            entries = await catalog.read_catalog(session, ds.id)
            vis_by_tbl = {t: catalog.visible_notes(e.notes) for t, e in entries.items()}
            v_notes = vis_by_tbl.get(resolved_tbl) or {}
            v_filt = str((v_notes.get("valid_filter") or {}).get("value") or "").strip() if isinstance(v_notes.get("valid_filter"), Mapping) else ""
            v_dedup = str((v_notes.get("dedup") or {}).get("value") or "").strip() if isinstance(v_notes.get("dedup"), Mapping) else ""
            companions = find_companion_lookup_tables(
                tables_map,
                [resolved_tbl],
                visible_by_table=vis_by_tbl,
                masked_set=masked_set,
            )
            hint_bits: list[str] = []
            if v_filt and v_filt.lower() not in (row.filter_sql or "").lower():
                hint_bits.append(f"目录有效过滤 `{v_filt}`")
            if v_dedup:
                hint_bits.append(f"去重与分层提示「{v_dedup}」")
            if companions:
                comp_desc = "、".join(
                    f"`{c['table_name']}`（关联列 `{', '.join(c['source_columns'])}`）"
                    for c in companions[:2]
                )
                hint_bits.append(f"关联维表或配置表 {comp_desc}")
            if hint_bits:
                payload["diagnostic_hint"] = (
                    f"本次指标结果为空或全为 NULL；底表 `{resolved_tbl}` 存在 {'；'.join(hint_bits)}，"
                    "若需排查分类口径或维度映射，请在单轮内并行联查核实。"
                )

        if not scope and is_empty_or_null and row.date_column:
            latest_date = await probe_latest_metric_date(
                ds,
                table_name=row.table_name,
                date_column=row.date_column,
                filter_sql=row.filter_sql or "",
            )
            if latest_date:
                payload["latest_available_date"] = latest_date

        if group_by_date and not group_by and not is_empty_or_null and len(rows_data) >= 7:
            try:
                import app.harness  # noqa: F401
                from agentlab_harness.attribution import quick_l0_anomaly_check

                raw_cols = payload.get("columns") if isinstance(payload.get("columns"), list) else []
                if len(raw_cols) == 2:
                    l0 = quick_l0_anomaly_check(raw_cols, rows_data)
                    if l0.get("is_anomaly"):
                        payload["l0_anomaly_hint"] = {
                            **l0,
                            "metric_key": row.key,
                            "metric_name": row.name,
                        }
            except Exception:  # noqa: BLE001
                pass

        return json.dumps(payload, ensure_ascii=False, default=str)
