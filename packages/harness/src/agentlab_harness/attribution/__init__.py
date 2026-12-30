"""对象—关系—事件四步漏斗自主异动归因引擎（`agentlab_harness.attribution`）。

确定性四步漏斗（L0 → L3）+ L4 归因证据树封存（`AT1..ATn`）：
1. **L0 异动门禁（Anomaly Gate）**：按受管指标编译时间序列查询 `Q1`，调用 `analysis_baseline`（1.4826·MAD 稳健基线 + 未完结整期拦截）；常规波动立即早停，拒绝过度归因。
2. **L1 指标构成因子拆解（Factor DAG）**：沿已确认（或 `explore` 模式下显式允许的候选）`factor` 有向无环边执行 `analysis_decompose`（乘积 LMDI / 比率中点对称拆解 / 加总贡献），剪除低贡献健康分支，锁定核心恶化叶指标。
3. **L2 多维实体定位（Adtributor / Ratio Entity Localization）**：在核心恶化指标上按标准业务实体维度切片，调用 `analysis_rca` 或 `analysis_decompose(mode="ratio")`，确定性划分异动实体组 $S_{\\text{anom}}$ 与正常对照组 $S_{\\text{ctrl}}$（严格不相交）。
4. **L3 对象关系多跳穿透与对照组事件富集下钻（Object Topology & Event Enrichment）**：
   - 同源关系跳采用单条只读内联 CTE，跨源关系跳经 `CanonicalEntity.translate_entity_value` 有界集合（$\\le 200$）翻译下推；
   - 对上游滞后驱动指标（`upstream_driver`）执行 `analysis_cochange` 伴随波动检验；
   - 对关联离散事件流执行 `COUNT(DISTINCT entity_col)` 去重列联统计，通过 Fisher 精确检验 / 合并比例 z 检验 + Holm 逐步校正（单实体队列采用空间特异度 Lift + 自身历史突发双重门禁）筛出富集事件，**自动剪除全量背景噪声事件（`pruned_background_events`）**，仅对富集事件拉取遮罩脱敏后的明细样本。
5. **L4 归因证据树封存（`ATn`）**：落盘 `kind="attribution_tree"` SHA-256 工件，供认知 LSP 拦截伪因果断言并支持一键固化为受管 DAG 工作流。
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
import re
from statistics import median
from typing import Any

import sqlglot
from sqlglot import exp

from agentlab_harness.tool import HarnessToolContext, execute_and_record_query

MAD_SCALE_FLOAT = 1.4826


@dataclass(slots=True)
class AttributionOntology:
    """运行期归因本体快照（按会话模式过滤已确认态与候选态）。"""

    sources_by_id: dict[str, Any] = field(default_factory=dict)
    sources_by_name: dict[str, Any] = field(default_factory=dict)
    metrics_by_key: dict[str, Any] = field(default_factory=dict)
    metric_links: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    entities_by_key: dict[str, Any] = field(default_factory=dict)
    entity_relations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    entity_events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pending_proposed_count: int = 0


def _q_ident(ident: str, kind: str | None) -> str:
    clean = str(ident or "").strip()
    k = (kind or "").strip().lower()
    q = "`" if k in ("mysql", "mariadb", "starrocks", "doris") else '"'
    parts = [p.strip() for p in clean.split(".") if p.strip()]
    return ".".join(f"{q}{p.replace(q, q + q)}{q}" for p in parts)


def _sql_lit(val: Any, kind: str | None = None) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return str(val)
    text = str(val if val is not None else "")
    k = (kind or "").strip().lower()
    escaped = text.replace("\\", "\\\\").replace("'", "''") if k in ("mysql", "mariadb", "starrocks", "doris") else text.replace("'", "''")
    return f"'{escaped}'"


def _unwrap_round_sql(expr_sql: str, dialect: str | None = None) -> str:
    """剥离最外层 ROUND(x, d)，用于多因子乘积 LMDI 拆解查询以消除四舍五入截断误差。"""
    read_d = "postgres" if dialect in ("postgres", "postgresql") else (dialect or "sqlite")
    try:
        node = sqlglot.parse_one(expr_sql, read=read_d)
    except Exception:  # noqa: BLE001
        return expr_sql
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Round) and node.this is not None:
        return node.this.sql(dialect=read_d)
    if isinstance(node, exp.Anonymous) and str(node.name or "").upper() == "ROUND" and node.expressions:
        return node.expressions[0].sql(dialect=read_d)
    return expr_sql


def _split_ratio_sql(expr_sql: str, dialect: str | None = None) -> tuple[str, str] | None:
    """从比率聚合 SQL（如 ROUND(SUM(a) * 1.0 / NULLIF(SUM(b), 0), 4)）中提取分子与分母 SQL。"""
    read_d = "postgres" if dialect in ("postgres", "postgresql") else (dialect or "sqlite")
    unwrapped = _unwrap_round_sql(expr_sql, dialect=dialect)
    try:
        node = sqlglot.parse_one(unwrapped, read=read_d)
    except Exception:  # noqa: BLE001
        return None
    while isinstance(node, exp.Paren):
        node = node.this
    if not isinstance(node, exp.Div):
        # 兼容 A / B * 100.0 形态
        if isinstance(node, exp.Mul):
            if isinstance(node.this, exp.Div):
                node = node.this
            elif isinstance(node.expression, exp.Div):
                node = node.expression
            else:
                return None
        else:
            return None
    num_node = node.this
    den_node = node.expression
    while isinstance(den_node, exp.Paren):
        den_node = den_node.this
    if isinstance(den_node, exp.Nullif) and den_node.this is not None:
        den_node = den_node.this
    elif isinstance(den_node, exp.Anonymous) and str(den_node.name or "").upper() == "NULLIF" and den_node.expressions:
        den_node = den_node.expressions[0]
    if num_node is None or den_node is None:
        return None
    return num_node.sql(dialect=read_d), den_node.sql(dialect=read_d)


def quick_l0_anomaly_check(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    z_threshold: float = 3.0,
) -> dict[str, Any]:
    """对单指标时间序列（至少 7 期）执行零额外查询的轻量稳健 MAD 异动筛查。"""
    if len(columns) < 2 or len(rows) < 7:
        return {"is_anomaly": False, "reason": "insufficient_points"}

    pts: list[tuple[str, float]] = []
    for r in rows:
        if not r or len(r) < 2 or r[0] is None or r[-1] is None:
            continue
        try:
            fv = float(r[-1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(fv):
            pts.append((str(r[0]), fv))

    if len(pts) < 7:
        return {"is_anomaly": False, "reason": "insufficient_numeric_points"}

    # 同时检查最后一期的水平值稳健 z 与环比变化率稳健 z
    target_p, target_v = pts[-1]
    prev_p, prev_v = pts[-2]
    hist_levels = [v for _, v in pts[:-1]]
    med_lvl = float(median(hist_levels))
    mad_lvl = float(median([abs(v - med_lvl) for v in hist_levels]))
    sigma_lvl = MAD_SCALE_FLOAT * mad_lvl
    if sigma_lvl > 1e-12:
        z_lvl = (target_v - med_lvl) / sigma_lvl
    else:
        z_lvl = 0.0 if abs(target_v - med_lvl) <= 1e-12 else (10.0 if target_v > med_lvl else -10.0)

    changes: list[float] = []
    for i in range(1, len(pts) - 1):
        pv = pts[i - 1][1]
        cv = pts[i][1]
        if abs(pv) > 1e-12:
            changes.append((cv - pv) / abs(pv))
    z_chg = 0.0
    pct_chg = ((target_v - prev_v) / abs(prev_v)) if abs(prev_v) > 1e-12 else None
    if pct_chg is not None and len(changes) >= 5:
        med_c = float(median(changes))
        mad_c = float(median([abs(c - med_c) for c in changes]))
        sigma_c = MAD_SCALE_FLOAT * mad_c
        if sigma_c > 1e-12:
            z_chg = (pct_chg - med_c) / sigma_c
        else:
            z_chg = 0.0 if abs(pct_chg - med_c) <= 1e-12 else (10.0 if pct_chg > med_c else -10.0)

    best_z = z_chg if abs(z_chg) >= abs(z_lvl) else z_lvl
    is_anom = abs(best_z) >= z_threshold
    return {
        "is_anomaly": is_anom,
        "period": target_p,
        "value": round(target_v, 6),
        "prev_period": prev_p,
        "prev_value": round(prev_v, 6),
        "pct_change": round(pct_chg, 6) if pct_chg is not None else None,
        "z_mad": round(best_z, 3),
        "direction": "down" if (target_v - prev_v) < 0 else "up",
    }


async def build_attribution_ontology(
    db: Any,
    *,
    allow_proposed: bool = False,
) -> AttributionOntology:
    """从运行库装载已启用数据源、语义指标因子网、标准业务实体、对象拓扑边与离散事件表绑定。"""
    from sqlalchemy import select

    from app.data.entities import confirmed_event_bindings, confirmed_relations, list_entities
    from app.data.semantic_metrics import confirmed_metric_links, list_metrics
    from app.db.models import DataSource

    ont = AttributionOntology()
    ds_rows = list((await db.execute(select(DataSource).where(DataSource.enabled.is_(True)))).scalars())
    for ds in ds_rows:
        db.expunge(ds)
        ont.sources_by_id[ds.id] = ds
        ont.sources_by_name[ds.name.strip().lower()] = ds

    m_rows = await list_metrics(db, status="enabled")
    pending_cnt = 0
    for m in m_rows:
        db.expunge(m)
        mkey = m.key.strip().lower()
        ont.metrics_by_key[mkey] = m
        raw_lks = [lk for lk in (getattr(m, "links", None) or []) if isinstance(lk, Mapping)]
        pending_cnt += sum(1 for lk in raw_lks if lk.get("status") == "proposed")
        ont.metric_links[mkey] = confirmed_metric_links(m, include_proposed=allow_proposed)

    ent_rows = await list_entities(db)
    for ent in ent_rows:
        db.expunge(ent)
        ekey = ent.key.strip().lower()
        ont.entities_by_key[ekey] = ent
        raw_rels = [r for r in (getattr(ent, "relations", None) or []) if isinstance(r, Mapping)]
        raw_evts = [e for e in (getattr(ent, "event_bindings", None) or []) if isinstance(e, Mapping)]
        pending_cnt += sum(1 for r in raw_rels if r.get("status") == "proposed")
        pending_cnt += sum(1 for e in raw_evts if e.get("status") == "proposed")
        ont.entity_relations[ekey] = confirmed_relations(ent, include_proposed=allow_proposed)
        ont.entity_events[ekey] = confirmed_event_bindings(ent, include_proposed=allow_proposed)

    ont.pending_proposed_count = pending_cnt
    return ont


def _next_attribution_alias(ctx: HarnessToolContext) -> str:
    existing = [
        int(k[2:])
        for k in ctx.evidence_catalog
        if k.startswith("AT") and k[2:].isdigit()
    ]
    nxt = (max(existing) + 1) if existing else 1
    return f"AT{nxt}"


async def _build_analysis_callers(ctx: HarnessToolContext) -> dict[str, Any]:
    from app.core.artifact_store import load as load_artifact
    from app.tools.analysis import ANALYSIS_TOOLS, SCOPE_KEY
    from app.tools.registry import ToolContext, Versions, build_tools
    from agentlab_harness.tool import _wrap_analysis_tool

    t_ctx = ToolContext(
        run_id=ctx.run_id,
        node_id="agent1",
        data_versions=Versions.CURRENT,
        force_readonly=(ctx.mode == "governed"),
        run_class="formal" if ctx.mode == "governed" else "exploratory",
        extra={SCOPE_KEY: ctx.analysis_scope},
    )
    builtin = await build_tools(sorted(ANALYSIS_TOOLS), t_ctx)
    wrapped = [_wrap_analysis_tool(t, ctx, load_artifact) for t in builtin]
    return {t.name: t for t in wrapped}


async def _invoke_analysis(
    ctx: HarnessToolContext,
    tool_map: Mapping[str, Any],
    tool_name: str,
    **kwargs: Any,
) -> tuple[str | None, dict[str, Any] | None, str]:
    """调用包装后的平台确定性分析工具，返回 `(alias, result_dict, reply_text)`。"""
    tool = tool_map.get(tool_name)
    if tool is None:
        return None, None, f"未挂载分析工具 {tool_name}"
    before_keys = set(ctx.analysis_scope.results.keys()) if ctx.analysis_scope is not None else set()
    try:
        clean_kwargs = {k: v for k, v in kwargs.items() if v is not None}
        if tool.coroutine is not None:
            reply = await tool.coroutine(**clean_kwargs)
        else:
            reply = await tool.ainvoke(clean_kwargs)
    except Exception as exc:  # noqa: BLE001
        return None, None, str(exc)

    if ctx.analysis_scope is not None:
        added = [k for k in ctx.analysis_scope.results.keys() if k not in before_keys]
        if added:
            alias = added[-1]
            return alias, dict(ctx.analysis_scope.results[alias]), str(reply)
    return None, None, str(reply)


def _match_entity_for_metric(
    metric: Any,
    ds: Any,
    ont: AttributionOntology,
    *,
    allow_proposed: bool,
) -> tuple[str, str, list[dict[str, Any]]]:
    """识别指标上的主业务实体维度 `(entity_key, dim_column, all_dims)`。"""
    from app.data.entities import ACTIVE_ENTITY_STATUSES

    dims = [dict(d) for d in (metric.dimensions or []) if isinstance(d, Mapping) and d.get("column")]
    allowed_b_statuses = (*ACTIVE_ENTITY_STATUSES, "proposed") if allow_proposed else ACTIVE_ENTITY_STATUSES

    for d in dims:
        ek = str(d.get("entity_key") or "").strip().lower()
        if ek and ek in ont.entities_by_key:
            return ek, str(d["column"]), dims

    for d in dims:
        col_low = str(d["column"]).rsplit(".", 1)[-1].lower()
        for ekey, ent in ont.entities_by_key.items():
            for b in ent.bindings or []:
                if not isinstance(b, Mapping) or b.get("status") not in allowed_b_statuses:
                    continue
                if (
                    str(b.get("source_name") or "").lower() == ds.name.lower()
                    and str(b.get("table_name") or "").lower() == str(metric.table_name or "").lower()
                    and str(b.get("column_name") or "").lower() == col_low
                ):
                    return ekey, str(d["column"]), dims
            stem = re.sub(r"_(id|code|key)$", "", col_low)
            if ekey in (col_low, stem):
                return ekey, str(d["column"]), dims

    if dims:
        return str(dims[0].get("key") or dims[0]["column"]).lower(), str(dims[0]["column"]), dims
    return "", "", []


def _translate_cohort(
    ent: Any | None,
    values: Sequence[str],
    *,
    from_source: str,
    to_source: str,
    allow_proposed: bool,
    max_items: int = 200,
) -> list[str]:
    """跨源确定性翻译有界实体编码集合（同源直接去重透传）。"""
    from app.data.entities import translate_entity_value

    if not values:
        return []
    if from_source.strip().lower() == to_source.strip().lower() or ent is None:
        return list(dict.fromkeys(str(v).strip() for v in values if str(v).strip()))[:max_items]

    out: list[str] = []
    seen: set[str] = set()
    for raw_v in values:
        tr = translate_entity_value(ent, raw_v, from_source=from_source, to_source=to_source)
        target_v: str | None = str(tr["target_value"]).strip() if isinstance(tr, Mapping) and tr.get("target_value") else None
        if target_v is None and allow_proposed and not (ent.members or []):
            target_v = str(raw_v).strip()
        if target_v and target_v not in seen:
            seen.add(target_v)
            out.append(target_v)
            if len(out) >= max_items:
                break
    return out


def _event_window_predicate(
    ts_col_quoted: str,
    *,
    base_period: str,
    target_period: str,
    grain: str,
    dialect: str | None,
) -> str:
    """构造兼容日期与时间戳文本/原生的事件查询窗口条件。"""
    from app.data.semantic_metrics import _date_bucket_expr

    b_lit = _sql_lit(base_period, dialect)
    t_lit = _sql_lit(target_period, dialect)
    bucket = _date_bucket_expr(ts_col_quoted, grain or "day", dialect, temporal_kind="text")
    if base_period <= target_period:
        return f"{bucket} >= {b_lit} AND {bucket} <= {t_lit}"
    return f"{bucket} IN ({b_lit}, {t_lit})"


def _target_only_window_predicate(
    ts_col_quoted: str,
    *,
    target_period: str,
    grain: str,
    dialect: str | None,
) -> str:
    from app.data.semantic_metrics import _date_bucket_expr

    t_lit = _sql_lit(target_period, dialect)
    bucket = _date_bucket_expr(ts_col_quoted, grain or "day", dialect, temporal_kind="text")
    return f"{bucket} = {t_lit}"


async def run_autonomous_attribution(
    ctx: HarnessToolContext,
    *,
    metric_key: str,
    target_period: str | None = None,
    base_period: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    time_grain: str | None = None,
    max_object_hops: int | None = None,
    force_drill: bool = False,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """执行 L0→L3 确定性四步漏斗异动归因并封存 `ATn` 归因证据树。"""
    from agentlab_harness.attribution.diagnostics import (
        evaluate_daily_seasonality,
        extract_scope_filters_for_metric,
        find_unmapped_explicit_filters,
        format_period_with_weekday,
        inspect_series_data_quality,
        period_weekday_label,
    )
    from app.analysis import stats as a_stats
    from app.analysis.decompose import lmdi as calc_lmdi
    from app.core.artifact_store import put_json
    from app.data.engine import masked_columns as get_masked_columns
    from app.data.names import name_key
    from app.data.semantic_metrics import (
        _date_bucket_expr,
        compile_metric_sql,
        infer_aggregation_type,
    )
    from app.db.base import SessionLocal
    from app.tally.contracts import Refusal
    from app.tally.host.cutover import enforce_object_cutover_any_scope

    allow_proposed = ctx.mode == "explore"
    attr_cfg = ctx.config.attribution
    eff_max_hops = attr_cfg.max_object_hops if max_object_hops is None else max(0, min(int(max_object_hops), 3))
    cohort_cap = int(attr_cfg.cohort_max_entities)
    min_share = float(attr_cfg.min_factor_share)
    alpha = float(attr_cfg.event_alpha)

    async with SessionLocal() as db:
        ont = await build_attribution_ontology(db, allow_proposed=allow_proposed)

    clean_mkey = str(metric_key or "").strip().lower()
    root_metric = ont.metrics_by_key.get(clean_mkey)
    if root_metric is None:
        # 支持按名称模糊精确匹配
        root_metric = next(
            (m for m in ont.metrics_by_key.values() if (m.name or "").strip().lower() == clean_mkey),
            None,
        )
    if root_metric is None:
        avail = ", ".join(sorted(ont.metrics_by_key.keys())[:20]) or "无已启用指标"
        raise ValueError(f"找不到受管语义指标 `{metric_key}`（可用指标：{avail}）")

    root_ds = ont.sources_by_id.get(root_metric.source_id)
    if root_ds is None:
        raise ValueError(f"指标 `{root_metric.key}` 关联的数据源未启用或不存在")

    unmapped = find_unmapped_explicit_filters(root_metric, filters)
    async with SessionLocal() as db:
        try:
            await enforce_object_cutover_any_scope(
                db, surface="harness_diagnostics", object_id=root_metric.key,
                purpose="attribution", unmapped_filters=unmapped or None,
            )
        except Refusal as exc:
            if exc.code != "unmapped_filter_dropped":
                raise
            # Preserve the diagnostics ValueError only for an entirely unregistered legacy metric.
            from sqlalchemy import select
            from app.db.models_tally_v5 import TallyCutoverRoute

            registered = await db.scalar(select(TallyCutoverRoute.id).where(
                TallyCutoverRoute.object_id == root_metric.key, TallyCutoverRoute.purpose == "attribution",
            ).limit(1))
            if registered is not None:
                raise
            raise ValueError(f"unmapped_filter_dropped 未映射的显式筛选键 {unmapped!r}") from exc

    tool_map = await _build_analysis_callers(ctx)
    evidence_refs: list[str] = []
    unconfirmed_items: list[str] = []

    def _track_ref(alias: str | None) -> None:
        if alias and alias not in evidence_refs:
            evidence_refs.append(alias)

    # =========================================================================
    # Stage L0: Anomaly Gate (Q1 + A1 baseline)
    # =========================================================================
    eff_grain = (time_grain or root_metric.default_time_grain or "day").strip().lower()
    if eff_grain in ("", "none", "hour", "year"):
        eff_grain = "day"
    all_ents = list(ont.entities_by_key.values())
    eff_filters, scope_label = extract_scope_filters_for_metric(
        metric=root_metric,
        source_name=root_ds.name,
        explicit_filters=filters,
        use_turn_scope=False,
        dialect=root_ds.kind,
    )
    q1_sql, _ = compile_metric_sql(
        root_metric,
        source=root_ds,
        entities=all_ents,
        date_from=date_from,
        date_to=date_to,
        group_by_date=True,
        time_grain=eff_grain,
        filters=eff_filters or None,
        limit=365,
    )
    q1_alias, q1_snap, _ = await execute_and_record_query(
        ctx,
        datasource_name=root_ds.name,
        sql=q1_sql,
        direct_metric_key=root_metric.key,
    )
    _track_ref(q1_alias)
    q1_cols = list(q1_snap.get("columns") or [])
    q1_rows = list(q1_snap.get("rows") or [])
    if len(q1_cols) < 2 or len(q1_rows) < 2:
        raise ValueError(f"指标 `{root_metric.key}` 时间序列仅有 {len(q1_rows)} 期，无法开展异动对比与归因")

    p_col = str(q1_cols[0])
    m_col = str(q1_cols[-1])
    period_vals: list[tuple[str, float]] = []
    for r in q1_rows:
        if r and r[0] is not None and r[-1] is not None:
            try:
                period_vals.append((str(r[0]), float(r[-1])))
            except (TypeError, ValueError):
                continue
    if len(period_vals) < 2:
        raise ValueError(f"指标 `{root_metric.key}` 缺少有效的数值期次序列")

    if target_period:
        t_idx = next((i for i, (p, _) in enumerate(period_vals) if p == target_period), None)
        if t_idx is None:
            raise ValueError(f"指标 `{root_metric.key}` 序列中不存在目标期次 `{target_period}`")
    else:
        t_idx = len(period_vals) - 1
    eff_target, target_val = period_vals[t_idx]

    seasonality = (
        evaluate_daily_seasonality(period_vals, t_idx)
        if eff_grain == "day"
        else {"applicable": False}
    )
    data_quality_warnings = inspect_series_data_quality(
        period_vals,
        metric_name=root_metric.name or root_metric.key,
        metric_key=root_metric.key,
        unit=str(getattr(root_metric, "unit", "") or ""),
        sql_expression=str(getattr(root_metric, "sql_expression", "") or ""),
        sql_template=str(getattr(root_metric, "sql_template", "") or ""),
    )
    # 若存在超 100% 峰值日期，记下其在 Q1 中的行号以便合规报告直接引用 [[v:Q1.r...]]
    period_to_row_idx = {p: idx for idx, (p, _) in enumerate(period_vals)}
    for dq in data_quality_warnings:
        pk = dq.get("peak_period")
        if pk and pk in period_to_row_idx:
            dq["peak_row_index"] = period_to_row_idx[pk]

    comparison_mode = "dod"
    if base_period:
        b_idx = next((i for i, (p, _) in enumerate(period_vals) if p == base_period), None)
        if b_idx is None:
            raise ValueError(f"指标 `{root_metric.key}` 序列中不存在对比基期 `{base_period}`")
        comparison_mode = "custom"
    elif (
        eff_grain == "day"
        and seasonality.get("wow_base_idx") is not None
        and t_idx >= 14
    ):
        # 日粒度历史 >= 2 周时默认对齐上周同星期（lag=7），避免周日比周六制造伪异动
        b_idx = int(seasonality["wow_base_idx"])
        comparison_mode = "wow_same_weekday"
    else:
        b_idx = max(0, t_idx - 1)
        comparison_mode = "dod_fallback" if eff_grain == "day" else "prev_period"
    eff_base, base_val = period_vals[b_idx]

    agg_kind = infer_aggregation_type(root_metric.sql_expression)
    pref_basis = "level" if agg_kind == "ratio" else "change"
    lag_dist = 7 if comparison_mode == "wow_same_weekday" else max(1, t_idx - b_idx)
    a1_alias, a1_res, a1_text = await _invoke_analysis(
        ctx,
        tool_map,
        "analysis_baseline",
        query=q1_alias,
        period=p_col,
        measure=m_col,
        target=eff_target,
        basis=pref_basis,
        lag=lag_dist,
        label=root_metric.name,
        hypothesis=f"检验 {root_metric.name} 在 {eff_target} 是否超出历史常规波动带",
    )
    if a1_res is not None and a1_res.get("status") == "refused" and a1_res.get("reason_code") in ("zero_base", "target_gap") and pref_basis == "change":
        a1_alias, a1_res, a1_text = await _invoke_analysis(
            ctx,
            tool_map,
            "analysis_baseline",
            query=q1_alias,
            period=p_col,
            measure=m_col,
            target=eff_target,
            basis="level",
            lag=1,
            label=root_metric.name,
            hypothesis=f"按水平值检验 {root_metric.name} 在 {eff_target} 是否超出历史常规波动带",
        )
    _track_ref(a1_alias)

    quick_l0 = quick_l0_anomaly_check(
        q1_cols,
        q1_rows[: t_idx + 1],
        z_threshold=float(attr_cfg.mad_z_threshold),
    )
    delta_root = target_val - base_val
    pct_root = (delta_root / abs(base_val)) if abs(base_val) > 1e-12 else None
    direction = "down" if delta_root < 0 else "up"

    a1_status = str((a1_res or {}).get("status") or "")
    a1_reason = str((a1_res or {}).get("reason_code") or "")
    a1_verdict_code = str(((a1_res or {}).get("verdict") or {}).get("code") or "")
    a1_caveats = list((a1_res or {}).get("caveats") or [])
    comparability_warning = next(
        (str(c.get("text") or "").strip() for c in a1_caveats if isinstance(c, Mapping) and c.get("code") == "comparability"),
        "",
    )

    is_partial_halt = a1_status == "refused" and a1_reason == "partial_target"
    use_sw_gate = bool(seasonality.get("use_same_weekday_gate") and not base_period)
    sw_verdict = str(seasonality.get("same_weekday_verdict") or "")
    if use_sw_gate and sw_verdict:
        # 存在强周末周期且同星期样本充足（>=6周）时，以同星期稳健水平基线为准，消除周末拉宽工作日带宽及周日误报
        is_anomaly = sw_verdict in ("outside_band", "far_outside_band")
        effective_verdict_code = sw_verdict
    elif a1_status == "ok":
        is_anomaly = a1_verdict_code in ("outside_band", "far_outside_band") or bool(quick_l0.get("is_anomaly"))
        effective_verdict_code = a1_verdict_code or ("outside_band" if is_anomaly else "within_band")
    else:
        is_anomaly = bool(quick_l0.get("is_anomaly"))
        effective_verdict_code = "outside_band" if is_anomaly else "within_band"

    prev_day_idx = (t_idx - 1) if (eff_grain == "day" and t_idx >= 1) else None
    l0_stage: dict[str, Any] = {
        "query_ref": q1_alias,
        "analysis_ref": a1_alias,
        "is_anomaly": is_anomaly and not is_partial_halt,
        "verdict_code": a1_reason if is_partial_halt else effective_verdict_code,
        "raw_baseline_verdict": a1_verdict_code,
        "comparison_mode": comparison_mode,
        "base_period": eff_base,
        "base_weekday": period_weekday_label(eff_base),
        "target_period": eff_target,
        "target_weekday": period_weekday_label(eff_target),
        "base_row_index": b_idx,
        "target_row_index": t_idx,
        "prev_day_row_index": prev_day_idx,
        "base_value": round(base_val, 6),
        "target_value": round(target_val, 6),
        "unit": str(getattr(root_metric, "unit", "") or ""),
        "delta": round(delta_root, 6),
        "pct_change": round(pct_root, 6) if pct_root is not None else None,
        "z_mad": seasonality.get("same_weekday_z") if use_sw_gate else quick_l0.get("z_mad"),
        "direction": direction,
        "phrase": (a1_res or {}).get("phrase") or a1_text,
        "comparability_warning": comparability_warning,
        "seasonality": seasonality if seasonality.get("applicable") else None,
        "scope_filters": dict(eff_filters),
        "scope_label": scope_label,
        "force_drilled": bool(force_drill and not is_anomaly and not is_partial_halt),
        "period_display": f"{format_period_with_weekday(eff_base)} → {format_period_with_weekday(eff_target)}",
    }

    if (is_partial_halt or not is_anomaly) and not force_drill:
        # 早停时若有已确认构成因子，附带只读的本期/基期因子快照（不做异动归因定性，防止隐藏对冲）
        early_factor_snapshot: list[dict[str, Any]] = []
        if not is_partial_halt:
            early_links = [
                lk for lk in ont.metric_links.get(root_metric.key.lower(), [])
                if lk.get("kind") == "factor" and lk.get("target_metric_key") in ont.metrics_by_key
            ]
            for lk in early_links[:4]:
                cm = ont.metrics_by_key[lk["target_metric_key"]]
                cm_ds = ont.sources_by_id.get(cm.source_id)
                if cm_ds is None:
                    continue
                cm_filters, _ = extract_scope_filters_for_metric(
                    metric=cm,
                    source_name=cm_ds.name,
                    explicit_filters=eff_filters,
                    use_turn_scope=False,
                    dialect=cm_ds.kind,
                )
                try:
                    cm_sql, _ = compile_metric_sql(
                        cm,
                        source=cm_ds,
                        entities=all_ents,
                        date_from=min(eff_base, eff_target),
                        date_to=max(eff_base, eff_target),
                        group_by_date=True,
                        time_grain=eff_grain,
                        filters=cm_filters or None,
                        limit=30,
                    )
                    qcm_alias, qcm_snap, _ = await execute_and_record_query(
                        ctx,
                        datasource_name=cm_ds.name,
                        sql=cm_sql,
                        direct_metric_key=cm.key,
                    )
                    _track_ref(qcm_alias)
                    val_by_p = {
                        str(r[0]): float(r[-1])
                        for r in (qcm_snap.get("rows") or [])
                        if r and r[0] is not None and r[-1] is not None
                    }
                    if eff_base in val_by_p or eff_target in val_by_p:
                        early_factor_snapshot.append({
                            "metric_key": cm.key,
                            "metric_name": cm.name,
                            "unit": str(getattr(cm, "unit", "") or ""),
                            "base_value": round(val_by_p[eff_base], 6) if eff_base in val_by_p else None,
                            "target_value": round(val_by_p[eff_target], 6) if eff_target in val_by_p else None,
                            "query_ref": qcm_alias,
                        })
                except Exception:  # noqa: BLE001
                    continue

        verdict_top = "partial_target_halted" if is_partial_halt else "normal_fluctuation"
        tree = await _seal_attribution_tree(
            ctx,
            root_metric=root_metric,
            root_ds=root_ds,
            base_period=eff_base,
            target_period=eff_target,
            time_grain=eff_grain,
            verdict=verdict_top,
            l0_gate=l0_stage,
            l1_factors={
                "performed": False,
                "focal_metric_key": root_metric.key,
                "focal_metric_name": root_metric.name,
                "factors": [],
                "dominant_factors": [],
                "pruned_factors": [],
                "snapshot": early_factor_snapshot,
            },
            l2_entities={"performed": False, "anomalous_cohort": [], "control_cohort": [], "top_slices": []},
            l3_topology_events={"performed": False, "max_hops": eff_max_hops, "hops_traversed": [], "cochange_drivers": [], "enriched_events": [], "pruned_background_events": []},
            evidence_refs=evidence_refs,
            unconfirmed_items=unconfirmed_items,
            pending_proposed_count=ont.pending_proposed_count,
            scope_filters=eff_filters,
            scope_label=scope_label,
            data_quality_warnings=data_quality_warnings,
        )
        return tree

    # =========================================================================
    # Stage L1: Metric Factor DAG Decomposition (Q_fac + A_fac)
    # =========================================================================
    focal_metric = root_metric
    focal_ds = root_ds
    focal_direction = direction
    l1_steps: list[dict[str, Any]] = []
    l1_query_ref: str | None = None
    l1_analysis_ref: str | None = None
    l1_factors_summary: list[dict[str, Any]] = []
    l1_dominant: list[str] = []
    l1_pruned: list[str] = []
    l1_formula_mode = "none"

    for _depth in range(2):
        cur_links = [
            lk for lk in ont.metric_links.get(focal_metric.key.lower(), [])
            if lk.get("kind") == "factor" and lk.get("target_metric_key") in ont.metrics_by_key
        ]
        if len(cur_links) < 2:
            break
        for lk in cur_links:
            if lk.get("status") == "proposed":
                tag = f"metric_link:{focal_metric.key}->{lk['target_metric_key']}"
                if tag not in unconfirmed_items:
                    unconfirmed_items.append(tag)

        child_metrics = [ont.metrics_by_key[lk["target_metric_key"]] for lk in cur_links]
        roles = [str(lk.get("role") or "multiplier") for lk in cur_links]
        same_single_table = (
            (focal_metric.calc_mode or "expression") == "expression"
            and bool(focal_metric.table_name)
            and bool(focal_metric.date_column)
            and all(
                m.source_id == focal_metric.source_id
                and (m.calc_mode or "expression") == "expression"
                and (m.table_name or "").lower() == (focal_metric.table_name or "").lower()
                and (m.filter_sql or "").strip() == (focal_metric.filter_sql or "").strip()
                for m in child_metrics
            )
        )

        factor_rows_by_period: dict[str, dict[str, float]] = {}
        q_fac_alias: str | None = None
        a_fac_alias: str | None = None

        if same_single_table and set(roles) <= {"multiplier"} and 2 <= len(child_metrics) <= 4:
            l1_formula_mode = "factor"
            q_tbl = _q_ident(focal_metric.table_name, focal_ds.kind)
            q_dcol = _q_ident(focal_metric.date_column, focal_ds.kind)
            d_bucket = _date_bucket_expr(q_dcol, eff_grain, focal_ds.kind, temporal_kind="text")
            p_alias = _q_ident("period", focal_ds.kind)
            parent_expr = _unwrap_round_sql(focal_metric.sql_expression, dialect=focal_ds.kind)
            select_parts = [
                f"{d_bucket} AS {p_alias}",
                f"({parent_expr}) AS {_q_ident(focal_metric.key, focal_ds.kind)}",
            ]
            for cm in child_metrics:
                c_expr = _unwrap_round_sql(cm.sql_expression, dialect=focal_ds.kind)
                select_parts.append(f"({c_expr}) AS {_q_ident(cm.key, focal_ds.kind)}")
            where_parts = [f"{d_bucket} IN ({_sql_lit(eff_base, focal_ds.kind)}, {_sql_lit(eff_target, focal_ds.kind)})"]
            if (focal_metric.filter_sql or "").strip():
                where_parts.append(f"({focal_metric.filter_sql})")
            if eff_filters:
                for d_item in (focal_metric.dimensions or []):
                    if not isinstance(d_item, Mapping):
                        continue
                    dk = str(d_item.get("key") or "")
                    if dk in eff_filters:
                        fv = eff_filters[dk]
                        fcol = _q_ident(str(d_item.get("column") or dk).rsplit(".", 1)[-1], focal_ds.kind)
                        if isinstance(fv, (list, tuple, set)):
                            in_s = ", ".join(_sql_lit(x, focal_ds.kind) for x in fv)
                            where_parts.append(f"{fcol} IN ({in_s})")
                        else:
                            where_parts.append(f"{fcol} = {_sql_lit(fv, focal_ds.kind)}")
            fac_sql = (
                f"SELECT {', '.join(select_parts)} FROM {q_tbl} "
                f"WHERE {' AND '.join(where_parts)} GROUP BY {d_bucket} ORDER BY {d_bucket} ASC"
            )
            q_fac_alias, q_fac_snap, _ = await execute_and_record_query(
                ctx,
                datasource_name=focal_ds.name,
                sql=fac_sql,
            )
            _track_ref(q_fac_alias)
            f_cols = [str(c) for c in (q_fac_snap.get("columns") or [])]
            for r in q_fac_snap.get("rows") or []:
                if not r or r[0] is None:
                    continue
                p_str = str(r[0])
                factor_rows_by_period[p_str] = {
                    f_cols[i]: float(r[i])
                    for i in range(1, len(f_cols))
                    if i < len(r) and r[i] is not None
                }

            a_fac_alias, a_fac_res, _ = await _invoke_analysis(
                ctx,
                tool_map,
                "analysis_decompose",
                mode="factor",
                query=q_fac_alias,
                period="period",
                base=eff_base,
                target=eff_target,
                product=focal_metric.key,
                factors=[cm.key for cm in child_metrics],
                label=focal_metric.name,
                hypothesis=f"按乘积因子拆解 {focal_metric.name} 从 {eff_base} 到 {eff_target} 的变化来源",
            )
            _track_ref(a_fac_alias)
        else:
            # 跨表或比率/加总因子：逐指标编译两期查询，统一登记证据台账
            l1_formula_mode = (
                "factor"
                if set(roles) <= {"multiplier"}
                else ("ratio" if "numerator" in roles and "denominator" in roles else "additive")
            )
            for m_item in [focal_metric, *child_metrics]:
                m_ds = ont.sources_by_id.get(m_item.source_id)
                if m_ds is None:
                    continue
                m_filters, _ = extract_scope_filters_for_metric(
                    metric=m_item,
                    source_name=m_ds.name,
                    explicit_filters=eff_filters,
                    use_turn_scope=False,
                    dialect=m_ds.kind,
                )
                m_sql, _ = compile_metric_sql(
                    m_item,
                    source=m_ds,
                    entities=all_ents,
                    date_from=min(eff_base, eff_target),
                    date_to=max(eff_base, eff_target),
                    group_by_date=True,
                    time_grain=eff_grain,
                    filters=m_filters or None,
                    limit=60,
                )
                qm_alias, qm_snap, _ = await execute_and_record_query(
                    ctx,
                    datasource_name=m_ds.name,
                    sql=m_sql,
                    direct_metric_key=m_item.key,
                )
                _track_ref(qm_alias)
                if q_fac_alias is None:
                    q_fac_alias = qm_alias
                for r in qm_snap.get("rows") or []:
                    if r and r[0] is not None and r[-1] is not None:
                        factor_rows_by_period.setdefault(str(r[0]), {})[m_item.key] = float(r[-1])

        b_map = factor_rows_by_period.get(eff_base, {})
        t_map = factor_rows_by_period.get(eff_target, {})
        m_b = b_map.get(focal_metric.key)
        m_t = t_map.get(focal_metric.key)
        if m_b is None or m_t is None or abs(m_t - m_b) <= 1e-12:
            break
        m_delta = m_t - m_b

        contribs: list[float] = []
        valid_children: list[tuple[Any, str, float, float]] = []
        for cm, role in zip(child_metrics, roles):
            cb = b_map.get(cm.key)
            ct = t_map.get(cm.key)
            if cb is None or ct is None:
                valid_children = []
                break
            valid_children.append((cm, role, cb, ct))
        if not valid_children:
            break

        if l1_formula_mode == "factor" and all(cb > 0 and ct > 0 for _, _, cb, ct in valid_children) and m_b > 0 and m_t > 0:
            contribs = calc_lmdi(
                [cb for _, _, cb, _ in valid_children],
                [ct for _, _, _, ct in valid_children],
                m_b,
                m_t,
            )
        elif l1_formula_mode == "ratio":
            num_item = next((x for x in valid_children if x[1] == "numerator"), valid_children[0])
            den_item = next((x for x in valid_children if x[1] == "denominator"), valid_children[-1])
            _, _, nb, nt = num_item
            _, _, db_v, dt_v = den_item
            if db_v > 0 and dt_v > 0:
                # 对数比率贡献：ln(R'/R) = ln(N'/N) - ln(D'/D)
                w = m_delta / (math.log(max(m_t, 1e-12)) - math.log(max(m_b, 1e-12))) if abs(m_t - m_b) > 1e-12 and m_t > 0 and m_b > 0 else 1.0
                for _, role, cb, ct in valid_children:
                    if cb > 0 and ct > 0:
                        sign_r = -1.0 if role == "denominator" else 1.0
                        contribs.append(sign_r * w * math.log(ct / cb))
                    else:
                        contribs.append(0.0)
            else:
                contribs = [0.0 for _ in valid_children]
        else:
            for _, role, cb, ct in valid_children:
                sign_r = -1.0 if role == "subtrahend" else 1.0
                contribs.append(sign_r * (ct - cb))

        step_factors: list[dict[str, Any]] = []
        for (cm, role, cb, ct), c_val in zip(valid_children, contribs):
            share = c_val / m_delta if abs(m_delta) > 1e-12 else 0.0
            pct_c = ((ct - cb) / abs(cb)) if abs(cb) > 1e-12 else None
            is_dom = share >= min_share
            step_factors.append({
                "metric_key": cm.key,
                "metric_name": cm.name,
                "role": role,
                "base_value": round(cb, 6),
                "target_value": round(ct, 6),
                "pct_change": round(pct_c, 6) if pct_c is not None else None,
                "contribution": round(c_val, 6),
                "share": round(share, 4),
                "pruned": not is_dom,
            })

        step_factors.sort(key=lambda x: float(x["share"]), reverse=True)
        l1_query_ref = l1_query_ref or q_fac_alias
        l1_analysis_ref = l1_analysis_ref or a_fac_alias
        l1_factors_summary = step_factors
        l1_dominant = [f["metric_key"] for f in step_factors if not f["pruned"]]
        l1_pruned = [f["metric_key"] for f in step_factors if f["pruned"]]
        l1_steps.append({
            "parent_metric_key": focal_metric.key,
            "query_ref": q_fac_alias,
            "analysis_ref": a_fac_alias,
            "factors": step_factors,
        })

        if not step_factors:
            break
        top_fac = step_factors[0]
        next_m = ont.metrics_by_key.get(top_fac["metric_key"])
        if next_m is None or float(top_fac["share"]) < min_share:
            break
        focal_metric = next_m
        focal_ds = ont.sources_by_id.get(focal_metric.source_id, root_ds)
        focal_direction = "down" if (float(top_fac["target_value"]) - float(top_fac["base_value"])) < 0 else "up"

    l1_stage: dict[str, Any] = {
        "performed": bool(l1_steps),
        "query_ref": l1_query_ref,
        "analysis_ref": l1_analysis_ref,
        "formula_mode": l1_formula_mode,
        "factors": l1_factors_summary,
        "dominant_factors": l1_dominant,
        "pruned_factors": l1_pruned,
        "focal_metric_key": focal_metric.key,
        "focal_metric_name": focal_metric.name,
        "steps": l1_steps,
    }

    # =========================================================================
    # Stage L2: Multi-Dimensional Entity Localization (Q_dim + A_dim)
    # =========================================================================
    entity_key, entity_col, metric_dims = _match_entity_for_metric(
        focal_metric,
        focal_ds,
        ont,
        allow_proposed=allow_proposed,
    )
    if not entity_col and root_metric.key != focal_metric.key and root_metric.source_id == focal_metric.source_id:
        entity_key, entity_col, metric_dims = _match_entity_for_metric(
            root_metric,
            root_ds,
            ont,
            allow_proposed=allow_proposed,
        )

    anomalous_cohort: list[str] = []
    control_cohort: list[str] = []
    top_slices: list[dict[str, Any]] = []
    l2_query_ref: str | None = None
    l2_analysis_ref: str | None = None
    concentration_share = 0.0
    entity_obj = ont.entities_by_key.get(entity_key)
    entity_label = entity_obj.label if entity_obj is not None else (entity_key or "业务对象")

    l2_skipped_reason = ""
    locked_entity_single_val: str | None = None
    if eff_filters and entity_col:
        ent_bare_check = entity_col.rsplit(".", 1)[-1].lower()
        for d_item in (focal_metric.dimensions or []):
            if not isinstance(d_item, Mapping):
                continue
            dk = str(d_item.get("key") or "")
            d_col = str(d_item.get("column") or "").rsplit(".", 1)[-1].lower()
            d_ek = str(d_item.get("entity_key") or "").lower()
            if dk in eff_filters and (d_col == ent_bare_check or (entity_key and d_ek == entity_key.lower())):
                fv = eff_filters[dk]
                if not isinstance(fv, (list, tuple, set)):
                    locked_entity_single_val = str(fv).strip()
                elif len(fv) == 1:
                    locked_entity_single_val = str(next(iter(fv))).strip()
                break

    if locked_entity_single_val:
        # 作用域已锁定单一实体（如单条产线）：直接作为 1 元素异动队列穿透至 L3（避免拿 1 条记录做无意义的跨对象分群）
        anomalous_cohort = [locked_entity_single_val]
        l2_skipped_reason = f"已按作用域锁定单一{entity_label}（{locked_entity_single_val}），跳过跨对象分群并直接用于下游事件排查"
    elif entity_col and focal_metric.table_name and focal_metric.date_column:
        focal_agg = infer_aggregation_type(focal_metric.sql_expression)
        masked_set = {name_key(c) for c in get_masked_columns(focal_ds.options)}
        dim_cols: list[str] = []
        for d in metric_dims:
            col_c = str(d.get("column") or "").rsplit(".", 1)[-1].strip()
            if col_c and name_key(col_c) not in masked_set and col_c not in dim_cols:
                dim_cols.append(col_c)
        if entity_col.rsplit(".", 1)[-1] not in dim_cols:
            dim_cols.insert(0, entity_col.rsplit(".", 1)[-1])
        dim_cols = dim_cols[:6]
        ent_bare_col = entity_col.rsplit(".", 1)[-1]

        q_tbl = _q_ident(focal_metric.table_name, focal_ds.kind)
        q_dcol = _q_ident(focal_metric.date_column, focal_ds.kind)
        d_bucket = _date_bucket_expr(q_dcol, eff_grain, focal_ds.kind, temporal_kind="text")
        p_alias = _q_ident("period", focal_ds.kind)
        q_dims_sql = [_q_ident(c, focal_ds.kind) for c in dim_cols]
        where_parts = [f"{d_bucket} IN ({_sql_lit(eff_base, focal_ds.kind)}, {_sql_lit(eff_target, focal_ds.kind)})"]
        if (focal_metric.filter_sql or "").strip():
            where_parts.append(f"({focal_metric.filter_sql})")
        if eff_filters:
            for d_item in (focal_metric.dimensions or []):
                if not isinstance(d_item, Mapping):
                    continue
                dk = str(d_item.get("key") or "")
                if dk in eff_filters:
                    fv = eff_filters[dk]
                    fcol = _q_ident(str(d_item.get("column") or dk).rsplit(".", 1)[-1], focal_ds.kind)
                    if isinstance(fv, (list, tuple, set)):
                        in_s = ", ".join(_sql_lit(x, focal_ds.kind) for x in fv)
                        where_parts.append(f"{fcol} IN ({in_s})")
                    else:
                        where_parts.append(f"{fcol} = {_sql_lit(fv, focal_ds.kind)}")

        ratio_parts = _split_ratio_sql(focal_metric.sql_expression, dialect=focal_ds.kind) if focal_agg == "ratio" else None
        if ratio_parts is not None:
            num_sql, den_sql = ratio_parts
            dim_sql = (
                f"SELECT {d_bucket} AS {p_alias}, {', '.join(q_dims_sql)}, "
                f"({num_sql}) AS {_q_ident('metric_num', focal_ds.kind)}, "
                f"({den_sql}) AS {_q_ident('metric_den', focal_ds.kind)}, "
                f"({focal_metric.sql_expression}) AS {_q_ident(focal_metric.key, focal_ds.kind)} "
                f"FROM {q_tbl} WHERE {' AND '.join(where_parts)} "
                f"GROUP BY {d_bucket}, {', '.join(q_dims_sql)} "
                f"ORDER BY {d_bucket} ASC"
            )
            l2_query_ref, q_dim_snap, _ = await execute_and_record_query(
                ctx,
                datasource_name=focal_ds.name,
                sql=dim_sql,
            )
            _track_ref(l2_query_ref)
            # 先按实体列做单维对称比率拆解
            if len(dim_cols) == 1:
                q_ent_ref = l2_query_ref
            else:
                q_ent_col = _q_ident(ent_bare_col, focal_ds.kind)
                ent_ratio_sql = (
                    f"SELECT {d_bucket} AS {p_alias}, {q_ent_col}, "
                    f"({num_sql}) AS {_q_ident('metric_num', focal_ds.kind)}, "
                    f"({den_sql}) AS {_q_ident('metric_den', focal_ds.kind)} "
                    f"FROM {q_tbl} WHERE {' AND '.join(where_parts)} "
                    f"GROUP BY {d_bucket}, {q_ent_col} ORDER BY {d_bucket} ASC"
                )
                q_ent_ref, _, _ = await execute_and_record_query(
                    ctx,
                    datasource_name=focal_ds.name,
                    sql=ent_ratio_sql,
                )
                _track_ref(q_ent_ref)

            l2_analysis_ref, a_ratio_res, _ = await _invoke_analysis(
                ctx,
                tool_map,
                "analysis_decompose",
                mode="ratio",
                query=q_ent_ref,
                period="period",
                base=eff_base,
                target=eff_target,
                by=[ent_bare_col],
                numerator="metric_num",
                denominator="metric_den",
                label=focal_metric.name,
                hypothesis=f"定位导致 {focal_metric.name} 变化的异动{entity_label}队列",
            )
            _track_ref(l2_analysis_ref)
            if len(dim_cols) >= 2:
                a_rca_ref, a_rca_res, _ = await _invoke_analysis(
                    ctx,
                    tool_map,
                    "analysis_rca",
                    query=l2_query_ref,
                    period="period",
                    base=eff_base,
                    target=eff_target,
                    dimensions=dim_cols,
                    measure="metric_num",
                    label=f"{focal_metric.name}分子项",
                    hypothesis=f"多维交叉扫描 {focal_metric.name} 恶化集中的区域或渠道切片",
                )
                _track_ref(a_rca_ref)
                if isinstance(a_rca_res, Mapping) and isinstance(a_rca_res.get("table"), Mapping):
                    for r in (a_rca_res["table"].get("rows") or [])[:5]:
                        if len(r) >= 11 and r[10] == "保留":
                            top_slices.append({
                                "dimensions": str(r[1]),
                                "slice": str(r[2]),
                                "delta": r[5],
                                "ep": r[7],
                                "surprise": r[8],
                                "score": r[9],
                            })

            # 按实体自身效应（rate + mix）确定性划分异动组 S_anom 与正常对照组 S_ctrl
            d_cols = [str(c) for c in (q_dim_snap.get("columns") or [])]
            p_i = d_cols.index("period")
            e_i = d_cols.index(ent_bare_col)
            n_i = d_cols.index("metric_num")
            d_i = d_cols.index("metric_den")
            ent_agg: dict[str, list[float]] = {}  # e -> [nb, db, nt, dt]
            for r in q_dim_snap.get("rows") or []:
                if not r or r[e_i] is None:
                    continue
                ek_val = str(r[e_i]).strip()
                vec = ent_agg.setdefault(ek_val, [0.0, 0.0, 0.0, 0.0])
                if str(r[p_i]) == eff_base:
                    vec[0] += float(r[n_i] or 0.0)
                    vec[1] += float(r[d_i] or 0.0)
                elif str(r[p_i]) == eff_target:
                    vec[2] += float(r[n_i] or 0.0)
                    vec[3] += float(r[d_i] or 0.0)

            tot_db = sum(v[1] for v in ent_agg.values()) or 1.0
            tot_dt = sum(v[3] for v in ent_agg.values()) or 1.0
            scored_ents: list[tuple[str, float, float, float]] = []
            for ek_val, (nb, db_v, nt, dt_v) in ent_agg.items():
                if db_v <= 0 and dt_v <= 0:
                    continue
                rb = (nb / db_v) if db_v > 0 else (nt / max(dt_v, 1.0))
                rt = (nt / dt_v) if dt_v > 0 else rb
                w_mid = 0.5 * ((db_v / tot_db) + (dt_v / tot_dt))
                rate_eff = (rt - rb) * w_mid
                # 朝着恶化方向的正向贡献量
                signed_bad = -rate_eff if focal_direction == "down" else rate_eff
                scored_ents.append((ek_val, signed_bad, rb, rt))

            anomalous_cohort, control_cohort, concentration_share, ent_slices = _partition_entity_cohorts(
                scored_ents,
                entity_col=ent_bare_col,
                cohort_cap=cohort_cap,
            )
            if not top_slices:
                top_slices = ent_slices
        else:
            # 可加型指标：直接按维度聚合调用 analysis_rca（>=2 维）或 analysis_decompose(mode="additive")
            dim_sql = (
                f"SELECT {d_bucket} AS {p_alias}, {', '.join(q_dims_sql)}, "
                f"({focal_metric.sql_expression}) AS {_q_ident(focal_metric.key, focal_ds.kind)} "
                f"FROM {q_tbl} WHERE {' AND '.join(where_parts)} "
                f"GROUP BY {d_bucket}, {', '.join(q_dims_sql)} "
                f"ORDER BY {d_bucket} ASC"
            )
            l2_query_ref, q_dim_snap, _ = await execute_and_record_query(
                ctx,
                datasource_name=focal_ds.name,
                sql=dim_sql,
            )
            _track_ref(l2_query_ref)
            if len(dim_cols) >= 2:
                l2_analysis_ref, a_rca_res, _ = await _invoke_analysis(
                    ctx,
                    tool_map,
                    "analysis_rca",
                    query=l2_query_ref,
                    period="period",
                    base=eff_base,
                    target=eff_target,
                    dimensions=dim_cols,
                    measure=focal_metric.key,
                    label=focal_metric.name,
                    hypothesis=f"多维 Adtributor 根因扫描定位导致 {focal_metric.name} 变化的异动切片",
                )
                _track_ref(l2_analysis_ref)
                if isinstance(a_rca_res, Mapping) and isinstance(a_rca_res.get("table"), Mapping):
                    for r in (a_rca_res["table"].get("rows") or [])[:5]:
                        if len(r) >= 11 and r[10] == "保留":
                            top_slices.append({
                                "dimensions": str(r[1]),
                                "slice": str(r[2]),
                                "delta": r[5],
                                "ep": r[7],
                                "surprise": r[8],
                                "score": r[9],
                            })
            else:
                l2_analysis_ref, _, _ = await _invoke_analysis(
                    ctx,
                    tool_map,
                    "analysis_decompose",
                    mode="additive",
                    query=l2_query_ref,
                    period="period",
                    base=eff_base,
                    target=eff_target,
                    by=[ent_bare_col],
                    measure=focal_metric.key,
                    label=focal_metric.name,
                    hypothesis=f"按 {entity_label} 拆解 {focal_metric.name} 变化贡献",
                )
                _track_ref(l2_analysis_ref)

            d_cols = [str(c) for c in (q_dim_snap.get("columns") or [])]
            p_i = d_cols.index("period")
            e_i = d_cols.index(ent_bare_col)
            m_i = d_cols.index(focal_metric.key)
            ent_vals: dict[str, list[float]] = {}
            for r in q_dim_snap.get("rows") or []:
                if not r or r[e_i] is None:
                    continue
                ek_val = str(r[e_i]).strip()
                vec = ent_vals.setdefault(ek_val, [0.0, 0.0])
                if str(r[p_i]) == eff_base:
                    vec[0] += float(r[m_i] or 0.0)
                elif str(r[p_i]) == eff_target:
                    vec[1] += float(r[m_i] or 0.0)

            scored_add: list[tuple[str, float, float, float]] = []
            for ek_val, (vb, vt) in ent_vals.items():
                if vb == 0.0 and vt == 0.0:
                    continue
                d_v = vt - vb
                signed_bad = -d_v if focal_direction == "down" else d_v
                scored_add.append((ek_val, signed_bad, vb, vt))

            anomalous_cohort, control_cohort, concentration_share, ent_slices = _partition_entity_cohorts(
                scored_add,
                entity_col=ent_bare_col,
                cohort_cap=cohort_cap,
            )
            if not top_slices:
                top_slices = ent_slices

    l2_stage: dict[str, Any] = {
        "performed": bool(l2_query_ref),
        "skipped_reason": l2_skipped_reason,
        "query_ref": l2_query_ref,
        "analysis_ref": l2_analysis_ref,
        "entity_key": entity_key,
        "entity_label": entity_label,
        "anomalous_cohort": anomalous_cohort,
        "control_cohort": control_cohort,
        "anomalous_count": len(anomalous_cohort),
        "control_count": len(control_cohort),
        "concentration_share": round(concentration_share, 4),
        "top_slices": top_slices[:6],
    }

    # =========================================================================
    # Stage L3: 1–2 Hop Object Traversal, Upstream Cochange & Event Enrichment
    # =========================================================================
    hops_traversed: list[dict[str, Any]] = []
    cochange_drivers: list[dict[str, Any]] = []
    enriched_events: list[dict[str, Any]] = []
    pruned_background_events: list[dict[str, Any]] = []

    if entity_key and anomalous_cohort:
        upstream_links: list[dict[str, Any]] = []
        seen_up_ids: set[str] = set()
        for m_k in dict.fromkeys([root_metric.key.lower(), focal_metric.key.lower()]):
            for lk in ont.metric_links.get(m_k, []):
                if lk.get("kind") == "upstream_driver" and lk.get("id") not in seen_up_ids:
                    seen_up_ids.add(str(lk.get("id")))
                    upstream_links.append(lk)
                    if lk.get("status") == "proposed":
                        tag = f"metric_link:{m_k}->{lk.get('target_metric_key')}"
                        if tag not in unconfirmed_items:
                            unconfirmed_items.append(tag)

        visited_hop_entities: set[str] = {entity_key}
        queue: deque[tuple[int, str, list[str], list[str], str, list[str]]] = deque([
            (0, entity_key, anomalous_cohort, control_cohort, focal_ds.name, [entity_key])
        ])

        while queue:
            hop_idx, cur_ekey, cur_anom, cur_ctrl, cur_src_name, cur_path = queue.popleft()
            cur_ent = ont.entities_by_key.get(cur_ekey)
            cur_elabel = cur_ent.label if cur_ent is not None else cur_ekey

            # 3A. 检验对齐在当前实体上的上游滞后驱动指标（upstream_driver -> analysis_cochange）
            for up_lk in upstream_links:
                lk_ek = str(up_lk.get("entity_key") or "").strip().lower()
                if lk_ek and lk_ek != cur_ekey:
                    continue
                drv_metric = ont.metrics_by_key.get(str(up_lk.get("target_metric_key") or "").lower())
                if drv_metric is None:
                    continue
                drv_ds = ont.sources_by_id.get(drv_metric.source_id)
                if drv_ds is None:
                    continue
                tr_anom = _translate_cohort(
                    cur_ent,
                    cur_anom,
                    from_source=cur_src_name,
                    to_source=drv_ds.name,
                    allow_proposed=allow_proposed,
                    max_items=cohort_cap,
                )
                drv_filters: dict[str, Any] = {}
                if tr_anom and any(
                    isinstance(d, Mapping) and (
                        str(d.get("entity_key") or "").lower() == cur_ekey
                        or str(d.get("key") or "").lower() in (cur_ekey, f"{cur_ekey}_id", f"{cur_ekey}_code")
                    )
                    for d in (drv_metric.dimensions or [])
                ):
                    matched_d = next(
                        d for d in (drv_metric.dimensions or [])
                        if isinstance(d, Mapping) and (
                            str(d.get("entity_key") or "").lower() == cur_ekey
                            or str(d.get("key") or "").lower() in (cur_ekey, f"{cur_ekey}_id", f"{cur_ekey}_code")
                        )
                    )
                    drv_filters[str(matched_d["key"])] = tr_anom if len(tr_anom) > 1 else tr_anom[0]

                try:
                    drv_sql, _ = compile_metric_sql(
                        drv_metric,
                        source=drv_ds,
                        entities=all_ents,
                        date_from=date_from,
                        date_to=date_to,
                        group_by_date=True,
                        time_grain=eff_grain,
                        filters=drv_filters or None,
                        limit=365,
                    )
                    q_drv_alias, q_drv_snap, _ = await execute_and_record_query(
                        ctx,
                        datasource_name=drv_ds.name,
                        sql=drv_sql,
                        direct_metric_key=drv_metric.key,
                    )
                    _track_ref(q_drv_alias)
                    drv_cols = list(q_drv_snap.get("columns") or [])
                    if len(drv_cols) >= 2:
                        lag_p = int(up_lk.get("lag_periods") or 0)
                        a_cc_alias, a_cc_res, a_cc_txt = await _invoke_analysis(
                            ctx,
                            tool_map,
                            "analysis_cochange",
                            base_query=q1_alias,
                            target_query=q_drv_alias,
                            period=p_col,
                            target_period=str(drv_cols[0]),
                            measure=m_col,
                            driver_measure=str(drv_cols[-1]),
                            target=eff_target,
                            lag=lag_p,
                            basis="level",
                            label=root_metric.name,
                            hypothesis=f"检验上游驱动指标 {drv_metric.name}（领先 {lag_p} 期）是否发生伴随异动",
                        )
                        _track_ref(a_cc_alias)
                        cc_verdict = str(((a_cc_res or {}).get("verdict") or {}).get("code") or "")
                        cochange_drivers.append({
                            "driver_metric_key": drv_metric.key,
                            "driver_metric_name": drv_metric.name,
                            "datasource": drv_ds.name,
                            "entity_key": cur_ekey,
                            "hop": hop_idx,
                            "lag_periods": lag_p,
                            "query_ref": q_drv_alias,
                            "analysis_ref": a_cc_alias,
                            "verdict_code": cc_verdict or str((a_cc_res or {}).get("status") or ""),
                            "cochanged": cc_verdict in ("co_anomalous", "cochange", "cochanged", "synchronized", "both_outside"),
                            "phrase": (a_cc_res or {}).get("phrase") or a_cc_txt,
                        })
                except Exception:  # noqa: BLE001
                    pass

            # 3B. 离散事件流对照组富集检验（EventBinding -> Fisher/Holm + 背景噪声剪除）
            for eb in ont.entity_events.get(cur_ekey, []):
                if eb.get("status") == "proposed":
                    tag = f"event_binding:{cur_ekey}:{eb.get('source_name')}.{eb.get('table_name')}"
                    if tag not in unconfirmed_items:
                        unconfirmed_items.append(tag)
                eb_ds = (
                    ont.sources_by_id.get(str(eb.get("source_id") or ""))
                    or ont.sources_by_name.get(str(eb.get("source_name") or "").strip().lower())
                )
                if eb_ds is None:
                    continue
                tr_anom = _translate_cohort(
                    cur_ent,
                    cur_anom,
                    from_source=cur_src_name,
                    to_source=eb_ds.name,
                    allow_proposed=allow_proposed,
                    max_items=cohort_cap,
                )
                tr_ctrl_raw = _translate_cohort(
                    cur_ent,
                    cur_ctrl,
                    from_source=cur_src_name,
                    to_source=eb_ds.name,
                    allow_proposed=allow_proposed,
                    max_items=cohort_cap,
                )
                tr_anom_set = set(tr_anom)
                tr_ctrl = [v for v in tr_ctrl_raw if v not in tr_anom_set]
                if not tr_anom:
                    continue

                eb_tbl = _q_ident(str(eb["table_name"]), eb_ds.kind)
                eb_ecol = _q_ident(str(eb["entity_column"]), eb_ds.kind)
                eb_tcol = _q_ident(str(eb["timestamp_column"]), eb_ds.kind)
                eb_kcol = _q_ident(str(eb["event_type_column"]), eb_ds.kind)

                anom_in = ", ".join(_sql_lit(v, eb_ds.kind) for v in tr_anom)
                all_in_vals = [*tr_anom, *tr_ctrl]
                all_in = ", ".join(_sql_lit(v, eb_ds.kind) for v in all_in_vals)
                ctrl_case = (
                    f"COUNT(DISTINCT CASE WHEN {eb_ecol} IN ({', '.join(_sql_lit(v, eb_ds.kind) for v in tr_ctrl)}) THEN {eb_ecol} END)"
                    if tr_ctrl
                    else "0"
                )
                # 优先聚焦本期（或领先 1 期至本期）发生的异常事件，避免基期正常例行事件干扰
                win_pred = _event_window_predicate(
                    eb_tcol,
                    base_period=eff_base,
                    target_period=eff_target,
                    grain=eff_grain,
                    dialect=eb_ds.kind,
                )
                target_only_pred = _target_only_window_predicate(
                    eb_tcol,
                    target_period=eff_target,
                    grain=eff_grain,
                    dialect=eb_ds.kind,
                )
                # 若存在上游滞后（hop >= 1），允许包含 eff_base..eff_target；0 跳直接聚焦 eff_target（无命中时回退双期窗口）
                chosen_pred = target_only_pred if hop_idx == 0 else win_pred
                extra_f = f" AND ({eb['filter_sql']})" if str(eb.get("filter_sql") or "").strip() else ""

                stat_sql = (
                    f"SELECT {eb_kcol} AS event_type, "
                    f"COUNT(DISTINCT CASE WHEN {eb_ecol} IN ({anom_in}) THEN {eb_ecol} END) AS anom_hit_entities, "
                    f"{ctrl_case} AS ctrl_hit_entities, "
                    f"SUM(CASE WHEN {eb_ecol} IN ({anom_in}) THEN 1 ELSE 0 END) AS anom_events, "
                    f"COUNT(*) AS total_events "
                    f"FROM {eb_tbl} "
                    f"WHERE ({chosen_pred}) AND {eb_ecol} IN ({all_in}) AND {eb_kcol} IS NOT NULL{extra_f} "
                    f"GROUP BY {eb_kcol} "
                    f"ORDER BY anom_hit_entities DESC, anom_events DESC"
                )
                q_ev_alias, q_ev_snap, _ = await execute_and_record_query(
                    ctx,
                    datasource_name=eb_ds.name,
                    sql=stat_sql,
                )
                _track_ref(q_ev_alias)
                ev_rows = list(q_ev_snap.get("rows") or [])
                if not ev_rows and chosen_pred != win_pred:
                    stat_sql = (
                        f"SELECT {eb_kcol} AS event_type, "
                        f"COUNT(DISTINCT CASE WHEN {eb_ecol} IN ({anom_in}) THEN {eb_ecol} END) AS anom_hit_entities, "
                        f"{ctrl_case} AS ctrl_hit_entities, "
                        f"SUM(CASE WHEN {eb_ecol} IN ({anom_in}) THEN 1 ELSE 0 END) AS anom_events, "
                        f"COUNT(*) AS total_events "
                        f"FROM {eb_tbl} "
                        f"WHERE ({win_pred}) AND {eb_ecol} IN ({all_in}) AND {eb_kcol} IS NOT NULL{extra_f} "
                        f"GROUP BY {eb_kcol} "
                        f"ORDER BY anom_hit_entities DESC, anom_events DESC"
                    )
                    q_ev_alias, q_ev_snap, _ = await execute_and_record_query(
                        ctx,
                        datasource_name=eb_ds.name,
                        sql=stat_sql,
                    )
                    _track_ref(q_ev_alias)
                    ev_rows = list(q_ev_snap.get("rows") or [])
                    chosen_pred = win_pred

                if not ev_rows:
                    continue

                n_anom = len(tr_anom)
                n_ctrl = len(tr_ctrl)
                raw_ps: list[float | None] = []
                parsed_ev: list[tuple[str, int, int, int, int, float, float]] = []
                for r in ev_rows:
                    ev_type = str(r[0])
                    ka = min(int(r[1] or 0), n_anom)
                    kc = min(int(r[2] or 0), n_ctrl)
                    ae_cnt = int(r[3] or 0)
                    tot_cnt = int(r[4] or 0)
                    pa = ka / max(n_anom, 1)
                    pc = kc / max(n_ctrl, 1) if n_ctrl > 0 else 0.0
                    if n_anom >= 1 and n_ctrl >= 1:
                        p_val = float(a_stats.fisher_exact(ka, n_anom - ka, kc, n_ctrl - kc))
                    else:
                        p_val = None
                    raw_ps.append(p_val)
                    parsed_ev.append((ev_type, ka, kc, ae_cnt, tot_cnt, pa, pc))

                adj_ps = a_stats.holm(raw_ps)
                top_differ_logged = False

                for (ev_type, ka, kc, ae_cnt, tot_cnt, pa, pc), p_raw, p_adj in zip(parsed_ev, raw_ps, adj_ps):
                    if ka == 0:
                        continue
                    lift = round(pa / max(pc, 0.01), 2)
                    is_enriched = False
                    prune_reason = ""
                    differ_ref: str | None = None

                    if n_anom >= 2 and n_ctrl >= 2:
                        is_enriched = (pa > pc) and (p_adj is not None and float(p_adj) < alpha)
                        if not is_enriched:
                            p_disp = f"{float(p_adj):.4f}" if p_adj is not None else "N/A"
                            prune_reason = (
                                f"正常对照组命中率 {pc * 100:.1f}%（{kc}/{n_ctrl}）与异动组 {pa * 100:.1f}%（{ka}/{n_anom}）"
                                f"无统计显著差异（Holm 校正 p={p_disp} >= {alpha}），判定为全局背景噪声并剪除"
                            )
                    elif n_anom == 1:
                        # 单实体队列（如二跳汇聚到单一问题履约仓）：空间特异度 Lift + 自身历史突发双重门禁
                        spatial_ok = (ka == 1) and (n_ctrl == 0 or pc <= 0.15)
                        temporal_ok = False
                        hist_rate = 1.0
                        if spatial_ok:
                            from app.data.semantic_metrics import _date_bucket_expr as _dbe

                            b_expr = _dbe(eb_tcol, eff_grain, eb_ds.kind, temporal_kind="text")
                            hist_sql = (
                                f"SELECT COUNT(DISTINCT CASE WHEN {eb_kcol} = {_sql_lit(ev_type, eb_ds.kind)} THEN {b_expr} END) AS hit_periods, "
                                f"COUNT(DISTINCT {b_expr}) AS total_periods "
                                f"FROM {eb_tbl} "
                                f"WHERE {b_expr} < {_sql_lit(eff_base, eb_ds.kind)} AND {eb_ecol} = {_sql_lit(tr_anom[0], eb_ds.kind)}"
                            )
                            qh_alias, qh_snap, _ = await execute_and_record_query(
                                ctx,
                                datasource_name=eb_ds.name,
                                sql=hist_sql,
                            )
                            _track_ref(qh_alias)
                            if qh_snap.get("rows") and qh_snap["rows"][0]:
                                hp = int(qh_snap["rows"][0][0] or 0)
                                tp = int(qh_snap["rows"][0][1] or 0)
                                hist_rate = (hp / tp) if tp > 0 else 0.0
                                temporal_ok = hist_rate <= 0.20
                        is_enriched = spatial_ok and temporal_ok
                        if not is_enriched:
                            if not spatial_ok:
                                prune_reason = (
                                    f"对照组同样高频出现（{kc}/{n_ctrl}，{pc * 100:.1f}%），缺乏空间排他特异度，判定为全局背景事件并剪除"
                                )
                            else:
                                prune_reason = (
                                    f"该单实体在历史常规期出现率达 {hist_rate * 100:.1f}%，属常态例行事件而非本期突发异动，已剪除"
                                )
                    else:
                        is_enriched = pa >= 0.5

                    # 为首个多实体事件对（优先富集项）登记正式 analysis_differ(mode="rate") 工件
                    if not top_differ_logged and n_anom >= 1 and n_ctrl >= 1 and (is_enriched or ev_type == parsed_ev[0][0]):
                        cmp_sql = (
                            f"SELECT '异动组' AS cohort, {ka} AS hit_entities, {n_anom} AS cohort_entities "
                            f"UNION ALL "
                            f"SELECT '正常对照组' AS cohort, {kc} AS hit_entities, {n_ctrl} AS cohort_entities"
                        )
                        q_cmp_alias, _, _ = await execute_and_record_query(
                            ctx,
                            datasource_name=eb_ds.name,
                            sql=cmp_sql,
                        )
                        _track_ref(q_cmp_alias)
                        differ_ref, _, _ = await _invoke_analysis(
                            ctx,
                            tool_map,
                            "analysis_differ",
                            mode="rate",
                            query=q_cmp_alias,
                            by=["cohort"],
                            reference="正常对照组",
                            numerator="hit_entities",
                            denominator="cohort_entities",
                            label=f"事件 {ev_type} 覆盖率",
                            hypothesis=f"检验事件 {ev_type} 在异动{cur_elabel}组是否显著高于正常对照组",
                        )
                        _track_ref(differ_ref)
                        if is_enriched:
                            top_differ_logged = True

                    if is_enriched:
                        # 拉取脱敏遮罩后的富集事件明细样本（LIMIT 15）
                        sample_cols = [
                            str(eb["timestamp_column"]),
                            str(eb["entity_column"]),
                            str(eb["event_type_column"]),
                        ]
                        if str(eb.get("severity_column") or "").strip():
                            sample_cols.append(str(eb["severity_column"]))
                        for dc in eb.get("detail_columns") or []:
                            if str(dc).strip() and str(dc) not in sample_cols:
                                sample_cols.append(str(dc))
                        # 同时若事件表存在敏感遮罩列但误被选入，execute_and_record_query 也会强制替换为「已遮罩」
                        q_scols = ", ".join(_q_ident(c, eb_ds.kind) for c in sample_cols)
                        lim_s = "AND ROWNUM <= 15" if (eb_ds.kind or "").lower() == "oracle" else "LIMIT 15"
                        sample_sql = (
                            f"SELECT {q_scols} FROM {eb_tbl} "
                            f"WHERE ({chosen_pred}) AND {eb_ecol} IN ({anom_in}) "
                            f"AND {eb_kcol} = {_sql_lit(ev_type, eb_ds.kind)}"
                            + (f" {lim_s}" if "ROWNUM" in lim_s else f" ORDER BY {eb_tcol} DESC {lim_s}")
                        )
                        q_smp_alias, q_smp_snap, _ = await execute_and_record_query(
                            ctx,
                            datasource_name=eb_ds.name,
                            sql=sample_sql,
                        )
                        _track_ref(q_smp_alias)
                        smp_cols = list(q_smp_snap.get("columns") or [])
                        sample_records = [
                            dict(zip(smp_cols, row))
                            for row in (q_smp_snap.get("rows") or [])[:5]
                        ]
                        enriched_events.append({
                            "hop": hop_idx,
                            "hop_path": list(cur_path),
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "datasource": eb_ds.name,
                            "table_name": str(eb["table_name"]),
                            "event_binding_name": str(eb.get("name") or eb["table_name"]),
                            "binding_status": str(eb.get("status") or "confirmed"),
                            "event_type": ev_type,
                            "anom_hit_entities": ka,
                            "anom_cohort_size": n_anom,
                            "anom_rate": round(pa, 4),
                            "ctrl_hit_entities": kc,
                            "ctrl_cohort_size": n_ctrl,
                            "ctrl_rate": round(pc, 4),
                            "lift": lift,
                            "anom_event_rows": ae_cnt,
                            "total_event_rows": tot_cnt,
                            "p_raw": round(float(p_raw), 6) if p_raw is not None else None,
                            "p_adj": round(float(p_adj), 6) if p_adj is not None else None,
                            "stat_query_ref": q_ev_alias,
                            "sample_query_ref": q_smp_alias,
                            "differ_analysis_ref": differ_ref,
                            "sample_rows": sample_records,
                        })
                    else:
                        pruned_background_events.append({
                            "hop": hop_idx,
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "datasource": eb_ds.name,
                            "table_name": str(eb["table_name"]),
                            "event_type": ev_type,
                            "anom_hit_entities": ka,
                            "anom_cohort_size": n_anom,
                            "anom_rate": round(pa, 4),
                            "ctrl_hit_entities": kc,
                            "ctrl_cohort_size": n_ctrl,
                            "ctrl_rate": round(pc, 4),
                            "p_raw": round(float(p_raw), 6) if p_raw is not None else None,
                            "p_adj": round(float(p_adj), 6) if p_adj is not None else None,
                            "stat_query_ref": q_ev_alias,
                            "differ_analysis_ref": differ_ref,
                            "reason": prune_reason,
                        })

            # 3C. 沿已确认的对象拓扑边跳往下一层实体（同源内联 CTE / 跨源翻译集合下推）
            if hop_idx >= eff_max_hops:
                continue
            for rel in ont.entity_relations.get(cur_ekey, []):
                if rel.get("status") == "proposed":
                    tag = f"relation:{cur_ekey}-[{rel.get('relation_type')}]->{rel.get('target_entity_key')}"
                    if tag not in unconfirmed_items:
                        unconfirmed_items.append(tag)
                next_ekey = str(rel.get("target_entity_key") or "").strip().lower()
                if not next_ekey or next_ekey in visited_hop_entities:
                    continue
                bridge_ds = (
                    ont.sources_by_id.get(str(rel.get("join_source_id") or ""))
                    or ont.sources_by_name.get(str(rel.get("join_source_name") or "").strip().lower())
                )
                if bridge_ds is None:
                    continue

                b_anom = _translate_cohort(
                    cur_ent,
                    cur_anom,
                    from_source=cur_src_name,
                    to_source=bridge_ds.name,
                    allow_proposed=allow_proposed,
                    max_items=cohort_cap,
                )
                b_ctrl = _translate_cohort(
                    cur_ent,
                    cur_ctrl,
                    from_source=cur_src_name,
                    to_source=bridge_ds.name,
                    allow_proposed=allow_proposed,
                    max_items=cohort_cap,
                )
                if not b_anom:
                    continue

                b_tbl = _q_ident(str(rel["join_table"]), bridge_ds.kind)
                f_col = _q_ident(str(rel["from_column"]), bridge_ds.kind)
                t_col = _q_ident(str(rel["to_column"]), bridge_ds.kind)
                anom_lits = ", ".join(_sql_lit(v, bridge_ds.kind) for v in b_anom)
                union_vals = list(dict.fromkeys([*b_anom, *b_ctrl]))
                union_lits = ", ".join(_sql_lit(v, bridge_ds.kind) for v in union_vals)
                rel_filter = f" AND ({rel['filter_sql']})" if str(rel.get("filter_sql") or "").strip() else ""

                # 同源使用内联只读 WITH CTE 一次性完成对象队列映射与去重基数统计
                hop_sql = (
                    f"WITH cohort_bridge AS ("
                    f"SELECT {t_col} AS target_entity, "
                    f"CASE WHEN {f_col} IN ({anom_lits}) THEN 'anomalous' ELSE 'control' END AS cohort_role, "
                    f"{f_col} AS source_entity "
                    f"FROM {b_tbl} "
                    f"WHERE {f_col} IN ({union_lits}) AND {t_col} IS NOT NULL{rel_filter}"
                    f") "
                    f"SELECT target_entity, "
                    f"COUNT(DISTINCT CASE WHEN cohort_role = 'anomalous' THEN source_entity END) AS anom_children, "
                    f"COUNT(DISTINCT CASE WHEN cohort_role = 'control' THEN source_entity END) AS ctrl_children "
                    f"FROM cohort_bridge "
                    f"GROUP BY target_entity "
                    f"ORDER BY anom_children DESC, target_entity ASC"
                )
                q_hop_alias, q_hop_snap, _ = await execute_and_record_query(
                    ctx,
                    datasource_name=bridge_ds.name,
                    sql=hop_sql,
                )
                _track_ref(q_hop_alias)

                next_anom: list[str] = []
                next_ctrl: list[str] = []
                for r in q_hop_snap.get("rows") or []:
                    if not r or r[0] is None:
                        continue
                    t_val = str(r[0]).strip()
                    ac = int(r[1] or 0)
                    cc = int(r[2] or 0)
                    if ac > 0:
                        next_anom.append(t_val)
                    elif cc > 0:
                        next_ctrl.append(t_val)

                next_anom = next_anom[:cohort_cap]
                next_ctrl = next_ctrl[:cohort_cap]
                if not next_anom:
                    continue

                visited_hop_entities.add(next_ekey)
                next_path = [*cur_path, f"{rel['relation_type']}->{next_ekey}"]
                hops_traversed.append({
                    "hop": hop_idx + 1,
                    "from_entity_key": cur_ekey,
                    "relation_type": str(rel["relation_type"]),
                    "target_entity_key": next_ekey,
                    "cardinality": str(rel.get("cardinality") or "N:1"),
                    "relation_status": str(rel.get("status") or "confirmed"),
                    "bridge_datasource": bridge_ds.name,
                    "bridge_table": str(rel["join_table"]),
                    "query_ref": q_hop_alias,
                    "mapped_anomalous_entities": next_anom,
                    "mapped_control_count": len(next_ctrl),
                })
                queue.append((hop_idx + 1, next_ekey, next_anom, next_ctrl, bridge_ds.name, next_path))

    l3_stage: dict[str, Any] = {
        "performed": bool(entity_key and anomalous_cohort),
        "max_hops": eff_max_hops,
        "hops_traversed": hops_traversed,
        "cochange_drivers": cochange_drivers,
        "enriched_events": enriched_events,
        "pruned_background_events": pruned_background_events,
    }

    verdict_final = (
        "attributed"
        if (enriched_events or any(d.get("cochanged") for d in cochange_drivers))
        else "localized_without_events"
    )
    return await _seal_attribution_tree(
        ctx,
        root_metric=root_metric,
        root_ds=root_ds,
        base_period=eff_base,
        target_period=eff_target,
        time_grain=eff_grain,
        verdict=verdict_final,
        l0_gate=l0_stage,
        l1_factors=l1_stage,
        l2_entities=l2_stage,
        l3_topology_events=l3_stage,
        evidence_refs=evidence_refs,
        unconfirmed_items=unconfirmed_items,
        pending_proposed_count=ont.pending_proposed_count,
        scope_filters=eff_filters,
        scope_label=scope_label,
        data_quality_warnings=data_quality_warnings,
    )


def _partition_entity_cohorts(
    scored_entities: Sequence[tuple[str, float, float, float]],
    *,
    entity_col: str,
    cohort_cap: int,
) -> tuple[list[str], list[str], float, list[dict[str, Any]]]:
    """根据各实体朝异动方向的正向恶化贡献量确定性划分异动组 S_anom 与正常对照组 S_ctrl。"""
    if not scored_entities:
        return [], [], 0.0, []

    ordered = sorted(scored_entities, key=lambda x: x[1], reverse=True)
    pos_total = sum(max(0.0, x[1]) for x in ordered)
    if pos_total <= 1e-12:
        return [ordered[0][0]], [x[0] for x in ordered[1 : cohort_cap + 1]], 0.0, []

    shares = [(ek, max(0.0, val) / pos_total, val, b_v, t_v) for ek, val, b_v, t_v in ordered]
    med_share = float(median([s for _, s, _, _, _ in shares])) if shares else 0.0

    anom: list[str] = []
    ctrl: list[str] = []
    cum_share = 0.0
    slices: list[dict[str, Any]] = []

    for ek, sh, raw_c, b_v, t_v in shares:
        is_strong_outlier = sh >= max(0.08, med_share * 2.5)
        if len(anom) < cohort_cap and (not anom or (is_strong_outlier and cum_share < 0.92)):
            anom.append(ek)
            cum_share += sh
            if len(slices) < 5:
                slices.append({
                    "dimensions": entity_col,
                    "slice": ek,
                    "base": round(b_v, 6),
                    "target": round(t_v, 6),
                    "contribution": round(raw_c, 6),
                    "ep": round(sh, 4),
                })
        elif sh < max(0.04, med_share * 1.5) and len(ctrl) < cohort_cap:
            ctrl.append(ek)

    # 若全部非异动实体均落入中间带导致对照组为空，取贡献最平缓的尾部实体作为对照组
    if not ctrl and len(shares) > len(anom):
        anom_set = set(anom)
        tail = [ek for ek, _, _, _, _ in reversed(shares) if ek not in anom_set]
        ctrl = tail[:cohort_cap]

    return anom, ctrl, min(1.0, cum_share), slices


async def _seal_attribution_tree(
    ctx: HarnessToolContext,
    *,
    root_metric: Any,
    root_ds: Any,
    base_period: str,
    target_period: str,
    time_grain: str,
    verdict: str,
    l0_gate: dict[str, Any],
    l1_factors: dict[str, Any],
    l2_entities: dict[str, Any],
    l3_topology_events: dict[str, Any],
    evidence_refs: list[str],
    unconfirmed_items: list[str],
    pending_proposed_count: int,
    scope_filters: Mapping[str, Any] | None = None,
    scope_label: str = "",
    data_quality_warnings: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    from app.core.artifact_store import put_json

    at_alias = _next_attribution_alias(ctx)
    payload: dict[str, Any] = {
        "alias": at_alias,
        "kind": "attribution_tree",
        "mode": ctx.mode,
        "metric_key": root_metric.key,
        "metric_name": root_metric.name,
        "unit": str(getattr(root_metric, "unit", "") or ""),
        "datasource": root_ds.name,
        "scope_filters": dict(scope_filters or {}),
        "scope_label": scope_label or "全量口径（未限定单个对象）",
        "base_period": base_period,
        "target_period": target_period,
        "time_grain": time_grain,
        "verdict": verdict,
        "data_quality_warnings": [dict(w) for w in data_quality_warnings],
        "epistemic_tier": "statistical_association",
        "epistemic_notice": (
            "本归因树提供可复算的统计共变、队列富集与时间对齐线索（第二档统计关联），不等同于反事实因果干预证明。"
        ),
        "used_unconfirmed_topology": bool(unconfirmed_items),
        "unconfirmed_items": list(unconfirmed_items),
        "pending_proposed_count": int(pending_proposed_count),
        "stages": {
            "l0_gate": l0_gate,
            "l1_factors": l1_factors,
            "l2_entities": l2_entities,
            "l3_topology_events": l3_topology_events,
        },
        "evidence_refs": list(evidence_refs),
    }
    art_id = await put_json(
        payload,
        kind="attribution_tree",
        run_id=ctx.run_id,
        node_id="agent1",
        meta={"alias": at_alias, "metric_key": root_metric.key, "verdict": verdict},
    )
    entry = {
        "alias": at_alias,
        "kind": "attribution_tree",
        "node_id": "agent1",
        "artifact": art_id,
        "metric_key": root_metric.key,
        "metric_name": root_metric.name,
        "datasource": root_ds.name,
        "base_period": base_period,
        "target_period": target_period,
        "verdict": verdict,
        "used_unconfirmed_topology": bool(unconfirmed_items),
        "unconfirmed_items": list(unconfirmed_items),
        "enriched_events": [e["event_type"] for e in (l3_topology_events.get("enriched_events") or [])],
        "pruned_background_events": [e["event_type"] for e in (l3_topology_events.get("pruned_background_events") or [])],
        "evidence_refs": list(evidence_refs),
    }
    ctx.evidence_catalog[at_alias] = entry
    result = {**payload, "artifact": art_id}
    ctx.bus.publish(
        "evidence.recorded",
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        run_id=ctx.run_id,
        data={"alias": at_alias, "entry": entry},
    )
    ctx.bus.publish(
        "attribution.completed",
        session_id=ctx.session_id,
        turn_id=ctx.turn_id,
        run_id=ctx.run_id,
        data={
            "alias": at_alias,
            "artifact": art_id,
            "metric_key": root_metric.key,
            "verdict": verdict,
            "tree": result,
        },
    )
    return result


def format_attribution_markdown(tree: Mapping[str, Any]) -> str:
    """将 `ATn` 归因证据树渲染为带精确证据编号引用的结构化 Markdown 调查简报。"""
    alias = str(tree.get("alias") or "AT1")
    mname = str(tree.get("metric_name") or tree.get("metric_key") or "")
    mkey = str(tree.get("metric_key") or "")
    verdict = str(tree.get("verdict") or "")
    stages = tree.get("stages") if isinstance(tree.get("stages"), Mapping) else {}
    l0 = stages.get("l0_gate") if isinstance(stages.get("l0_gate"), Mapping) else {}
    l1 = stages.get("l1_factors") if isinstance(stages.get("l1_factors"), Mapping) else {}
    l2 = stages.get("l2_entities") if isinstance(stages.get("l2_entities"), Mapping) else {}
    l3 = stages.get("l3_topology_events") if isinstance(stages.get("l3_topology_events"), Mapping) else {}

    lines: list[str] = [
        f"### 【归因树 {alias}】指标「{mname}（`{mkey}`）」四步漏斗调查结论",
    ]
    if tree.get("used_unconfirmed_topology"):
        unconf = "、".join(f"`{u}`" for u in (tree.get("unconfirmed_items") or [])[:6])
        lines.append(f"> **[未确认候选拓扑提醒]** 当前处于探索模式，穿透使用了尚未人工确认的候选关系或事件绑定：{unconf}。")
    elif int(tree.get("pending_proposed_count") or 0) > 0:
        lines.append(
            f"> 提示：工作区另有 {int(tree['pending_proposed_count'])} 项候选对象关系或事件绑定处于 `proposed` 待确认态（受管模式下默认隔离未参与穿透）。"
        )

    q0 = l0.get("query_ref") or "Q1"
    a0 = l0.get("analysis_ref") or ""
    a0_tag = f" / `【分析 {a0}】`" if a0 else ""
    pct_txt = f"（变化率 `{float(l0['pct_change']) * 100:.2f}%`）" if l0.get("pct_change") is not None else ""
    lines.append(
        f"1. **L0 异动门禁**（`【证据 {q0}】`{a0_tag}）：对比基期 `{l0.get('base_period')}`（`{l0.get('base_value')}`）"
        f"与目标期 `{l0.get('target_period')}`（`{l0.get('target_value')}`）{pct_txt}，"
        f"判定为 `{l0.get('verdict_code')}`。"
    )
    if verdict == "normal_fluctuation":
        lines.append("   - **早停结论**：当前波动位于历史稳健常规波动带内，已按归因纪律停止下钻，拒绝强行归因。")
        return "\n".join(lines)
    if verdict == "partial_target_halted":
        lines.append("   - **早停结论**：目标期次数据尚未完结（`partial_target`），已拦截下钻以防半期假异动误报。")
        return "\n".join(lines)

    if l1.get("performed"):
        q1_r = l1.get("query_ref") or ""
        a1_r = l1.get("analysis_ref") or ""
        refs1 = " / ".join(x for x in (f"`【证据 {q1_r}】`" if q1_r else "", f"`【分析 {a1_r}】`" if a1_r else "") if x)
        dom_parts = [
            f"`{f['metric_name']}({f['metric_key']})`（贡献占比 `{float(f['share']) * 100:.1f}%`）"
            for f in (l1.get("factors") or [])
            if not f.get("pruned")
        ]
        pruned_parts = [f"`{f['metric_key']}`" for f in (l1.get("factors") or []) if f.get("pruned")]
        lines.append(
            f"2. **L1 构成因子拆解**（{refs1}）：主恶化因子锁定为 {'、'.join(dom_parts) or focal_label(l1)}"
            + (f"；已剪除低贡献健康分支 {'、'.join(pruned_parts)}。" if pruned_parts else "。")
        )
    else:
        lines.append(f"2. **L1 构成因子拆解**：指标 `{mkey}` 无已确认子因子，直接以自身作为叶指标进入实体定位。")

    if l2.get("performed"):
        q2_r = l2.get("query_ref") or ""
        a2_r = l2.get("analysis_ref") or ""
        refs2 = " / ".join(x for x in (f"`【证据 {q2_r}】`" if q2_r else "", f"`【分析 {a2_r}】`" if a2_r else "") if x)
        anom_preview = "、".join(f"`{x}`" for x in (l2.get("anomalous_cohort") or [])[:8])
        lines.append(
            f"3. **L2 异动对象队列定位**（{refs2}）：在 `{l2.get('entity_label')}` 维度定位出异动队列 "
            f"$S_{{\\text{{anom}}}}$ 共 `{l2.get('anomalous_count')}` 个对象（{anom_preview}，"
            f"累计解释占比 `{float(l2.get('concentration_share') or 0.0) * 100:.1f}%`），"
            f"以及正常对照组 $S_{{\\text{{ctrl}}}}$ 共 `{l2.get('control_count')}` 个对象。"
        )

    if l3.get("performed"):
        lines.append("4. **L3 对象关系多跳穿透与事件富集检验**：")
        for hop in l3.get("hops_traversed") or []:
            m_ents = "、".join(f"`{x}`" for x in (hop.get("mapped_anomalous_entities") or [])[:6])
            lines.append(
                f"   - **第 {hop['hop']} 跳拓扑穿透**（`【证据 {hop['query_ref']}】`）："
                f"`{hop['from_entity_key']}` --[`{hop['relation_type']}`]--> `{hop['target_entity_key']}`"
                f"（经 `{hop['bridge_datasource']}.{hop['bridge_table']}`），命中上游异动对象：{m_ents}。"
            )
        for cc in l3.get("cochange_drivers") or []:
            cc_ref = f" / `【分析 {cc['analysis_ref']}】`" if cc.get("analysis_ref") else ""
            lines.append(
                f"   - **上游驱动伴随波动**（`【证据 {cc['query_ref']}】`{cc_ref}）："
                f"指标 `{cc['driver_metric_name']}({cc['driver_metric_key']})`（领先 `{cc['lag_periods']}` 期）— {cc.get('phrase') or cc.get('verdict_code')}。"
            )
        for ev in l3.get("enriched_events") or []:
            d_ref = f" / `【分析 {ev['differ_analysis_ref']}】`" if ev.get("differ_analysis_ref") else ""
            s_ref = f" / 样本 `【证据 {ev['sample_query_ref']}】`" if ev.get("sample_query_ref") else ""
            p_txt = f"，Holm 校正 `p={ev['p_adj']}`" if ev.get("p_adj") is not None else ""
            lines.append(
                f"   - **显著富集异常事件** `{ev['event_type']}`（第 `{ev['hop']}` 跳 `{ev['datasource']}.{ev['table_name']}`，"
                f"`【证据 {ev['stat_query_ref']}】`{d_ref}{s_ref}）：异动组命中 `{ev['anom_hit_entities']}/{ev['anom_cohort_size']}` "
                f"（`{float(ev['anom_rate']) * 100:.1f}%`） vs 对照组 `{ev['ctrl_hit_entities']}/{ev['ctrl_cohort_size']}` "
                f"（`{float(ev['ctrl_rate']) * 100:.1f}%`），富集倍数 `{ev['lift']}x`{p_txt}。"
            )
        for pev in l3.get("pruned_background_events") or []:
            lines.append(
                f"   - **已剪除背景噪声事件** `{pev['event_type']}`（`【证据 {pev['stat_query_ref']}】`）：{pev['reason']}（严禁将其表述为异动根因）。"
            )

    lines.append(f"\n*{tree.get('epistemic_notice')}*")
    return "\n".join(lines)


def focal_label(l1: Mapping[str, Any]) -> str:
    return f"`{l1.get('focal_metric_name') or l1.get('focal_metric_key')}`"
