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

import calendar
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import math
import re
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import sqlglot
from sqlglot import exp

from agentlab_harness.tool import HarnessToolContext, execute_and_record_query

MAD_SCALE_FLOAT = 1.4826
HISTORY_PERIODS = 365


@dataclass(slots=True)
class AttributionOntology:
    """运行期归因本体快照（按会话模式过滤已确认态与候选态）。"""

    sources_by_id: dict[str, Any] = field(default_factory=dict)
    sources_by_name: dict[str, Any] = field(default_factory=dict)
    unauthorized_source_ids: set[str] = field(default_factory=set)
    unauthorized_source_names: set[str] = field(default_factory=set)
    metrics_by_key: dict[str, Any] = field(default_factory=dict)
    metric_links: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    entities_by_key: dict[str, Any] = field(default_factory=dict)
    entity_relations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    entity_events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pending_proposed_count: int = 0
    unauthorized_source_count: int = 0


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
    allowed_source_ids: set[str] | None = None,
) -> AttributionOntology:
    """从运行库装载已启用数据源、语义指标因子网、标准业务实体、对象拓扑边与离散事件表绑定。"""
    from sqlalchemy import select

    from app.data.entities import confirmed_event_bindings, confirmed_relations, list_entities
    from app.data.semantic_metrics import confirmed_metric_links
    from app.db.models_metrics import SemanticMetric
    from app.db.models import DataSource

    ont = AttributionOntology()
    ds_rows = list((await db.execute(select(DataSource).where(DataSource.enabled.is_(True)))).scalars())
    for ds in ds_rows:
        if allowed_source_ids is not None and ds.id not in allowed_source_ids:
            ont.unauthorized_source_count += 1
            ont.unauthorized_source_ids.add(str(ds.id))
            if getattr(ds, "name", None):
                ont.unauthorized_source_names.add(str(ds.name).strip().lower())
            continue
        db.expunge(ds)
        ont.sources_by_id[ds.id] = ds
        ont.sources_by_name[ds.name.strip().lower()] = ds

    m_rows = await db.scalars(select(SemanticMetric).where(
        SemanticMetric.status == "enabled", SemanticMetric.source_id.in_(ont.sources_by_id),
    ).order_by(SemanticMetric.updated_at.desc(), SemanticMetric.key))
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
    """识别指标上的主业务实体维度 `(entity_key, dim_column, all_dims)`。

    当同一指标同时绑定了父级实体（如工厂/区域）与细粒度对象实体（如产线/仓库）时，
    优先选择已登记有效事件流或对象关系的细粒度实体，避免父级实体遮蔽对象级事件归因。
    """
    from app.data.entities import ACTIVE_ENTITY_STATUSES

    dims = [dict(d) for d in (metric.dimensions or []) if isinstance(d, Mapping) and d.get("column")]
    allowed_b_statuses = (*ACTIVE_ENTITY_STATUSES, "proposed") if allow_proposed else ACTIVE_ENTITY_STATUSES

    explicit_candidates: list[tuple[int, int, str, str]] = []
    for idx, d in enumerate(dims):
        ek = str(d.get("entity_key") or "").strip().lower()
        if ek and ek in ont.entities_by_key:
            has_ev = 1 if ont.entity_events.get(ek) else 0
            has_rel = 1 if ont.entity_relations.get(ek) else 0
            score = has_ev * 4 + has_rel * 2
            explicit_candidates.append((score, idx, ek, str(d["column"])))
    if explicit_candidates:
        explicit_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, best_ek, best_col = explicit_candidates[0]
        return best_ek, best_col, dims

    metric_ws = str(getattr(metric, "owner_workspace_id", "") or "").strip()
    binding_candidates: list[tuple[int, int, str, str]] = []
    for idx, d in enumerate(dims):
        col_low = str(d["column"]).rsplit(".", 1)[-1].lower()
        for ekey, ent in ont.entities_by_key.items():
            ent_ws = str(getattr(ent, "owner_workspace_id", "") or "").strip()
            if metric_ws and ent_ws and ent_ws != metric_ws:
                continue
            matched = False
            for b in ent.bindings or []:
                if not isinstance(b, Mapping) or b.get("status") not in allowed_b_statuses:
                    continue
                if (
                    str(b.get("source_name") or "").lower() == ds.name.lower()
                    and str(b.get("table_name") or "").lower() == str(metric.table_name or "").lower()
                    and str(b.get("column_name") or "").lower() == col_low
                ):
                    matched = True
                    break
            stem = re.sub(r"_(id|code|key)$", "", col_low)
            if matched or ekey in (col_low, stem):
                has_ev = 1 if ont.entity_events.get(ekey) else 0
                has_rel = 1 if ont.entity_relations.get(ekey) else 0
                ws_bonus = 32 if (metric_ws and ent_ws == metric_ws) else 0
                score = ws_bonus + (8 if matched else 0) + has_ev * 4 + has_rel * 2
                binding_candidates.append((score, idx, ekey, str(d["column"])))
    if binding_candidates:
        binding_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, best_ek, best_col = binding_candidates[0]
        return best_ek, best_col, dims

    if dims:
        return str(dims[0].get("key") or dims[0]["column"]).lower(), str(dims[0]["column"]), dims
    return "", "", []


def _compute_enrichment_lift(
    *,
    ka: int,
    n_anom: int,
    kc: int,
    n_ctrl: int,
) -> tuple[float | None, str, str]:
    """Compute principled enrichment lift without fabricating denominator floors (e.g. fake 100x on 0/0)."""
    if n_ctrl <= 0:
        return None, "no_control_cohort", "无有效对照组样本（0/0），无法计算空间富集倍数"
    if kc <= 0:
        return None, "zero_control_hits", f"对照组 {n_ctrl} 个对象中 0 个命中（分母为 0，不展示虚构倍数）"
    pa = ka / max(n_anom, 1)
    pc = kc / n_ctrl
    raw_lift = round(pa / pc, 2)
    if n_anom < 2 or n_ctrl < 2:
        return raw_lift, "small_sample", f"小样本参考倍数 {raw_lift}x（异动组 n={n_anom}，对照组 n={n_ctrl}）"
    return raw_lift, "valid", f"富集倍数 {raw_lift}x"


def _translate_cohort(
    ent: Any | None,
    values: Sequence[str],
    *,
    from_source: str,
    to_source: str,
    allow_proposed: bool,
    confirmed_target_binding: bool = False,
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
        if target_v is None and not (ent.members or []) and (allow_proposed or confirmed_target_binding):
            target_v = str(raw_v).strip()
        if target_v and target_v not in seen:
            seen.add(target_v)
            out.append(target_v)
            if len(out) >= max_items:
                break
    return out


_ISO_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$", re.IGNORECASE)
_ISO_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})(?:-01)?$")
_ISO_QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$", re.IGNORECASE)
_SUBGRAIN_DIM_TOKENS = ("shift", "carrier", "channel", "slot", "batch")
_RECORD_ID_CANDIDATES = ("event_id", "record_id", "log_id", "incident_id", "ticket_id", "id", "seq_id")


def _shift_period(period: str, delta_periods: int, grain: str) -> str:
    """Shift a canonical period string by `delta_periods` across month/year/leap-year/ISO-week boundaries."""
    p = str(period or "").strip()
    if not p or delta_periods == 0:
        return p
    g = str(grain or "day").strip().lower()
    if g == "day":
        try:
            d = date.fromisoformat(p[:10])
            return (d + timedelta(days=delta_periods)).isoformat()
        except ValueError:
            return p
    if g == "week":
        m = _ISO_WEEK_RE.match(p)
        if m:
            d = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1) + timedelta(days=7 * delta_periods)
            iso = d.isocalendar()
            return f"{iso.year:04d}-W{iso.week:02d}"
        try:
            d = date.fromisoformat(p[:10]) + timedelta(days=7 * delta_periods)
            return d.isoformat()
        except ValueError:
            return p
    if g == "month":
        m = _ISO_MONTH_RE.match(p)
        if m:
            total_m = int(m.group(1)) * 12 + (int(m.group(2)) - 1) + delta_periods
            ny, nm = divmod(total_m, 12)
            return f"{ny:04d}-{nm + 1:02d}"
        return p
    if g == "quarter":
        m = _ISO_QUARTER_RE.match(p)
        if m:
            total_q = int(m.group(1)) * 4 + (int(m.group(2)) - 1) + delta_periods
            ny, nq = divmod(total_q, 4)
            return f"{ny:04d}-Q{nq + 1}"
        return p
    return p


def _period_date_bounds(period: str, grain: str) -> tuple[date | None, date | None]:
    """Return inclusive `(start_date, end_date)` for a canonical business period."""
    p = str(period or "").strip()
    g = str(grain or "day").strip().lower()
    if not p:
        return None, None
    if g == "day":
        try:
            d = date.fromisoformat(p[:10])
            return d, d
        except ValueError:
            return None, None
    if g == "week":
        m = _ISO_WEEK_RE.match(p)
        if m:
            d0 = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
            return d0, d0 + timedelta(days=6)
        try:
            d0 = date.fromisoformat(p[:10])
            return d0, d0 + timedelta(days=6)
        except ValueError:
            return None, None
    if g == "month":
        m = _ISO_MONTH_RE.match(p)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            return date(y, mo, 1), date(y, mo, calendar.monthrange(y, mo)[1])
        return None, None
    if g == "quarter":
        m = _ISO_QUARTER_RE.match(p)
        if m:
            y, q = int(m.group(1)), int(m.group(2))
            sm = (q - 1) * 3 + 1
            em = sm + 2
            return date(y, sm, 1), date(y, em, calendar.monthrange(y, em)[1])
        return None, None
    try:
        d = date.fromisoformat(p[:10])
        return d, d
    except ValueError:
        return None, None


def _safe_zoneinfo(tz_name: str | None) -> tuple[ZoneInfo, str]:
    raw = str(tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(raw), raw
    except Exception:  # noqa: BLE001
        return ZoneInfo("Asia/Shanghai"), "Asia/Shanghai"


_PURE_DATE_RE = re.compile(r"^(\d{4})[-/](\d{2})[-/](\d{2})$")
_ISO_DT_RE = re.compile(
    r"^(\d{4})[-/](\d{2})[-/](\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6})\d*)?)?"
    r"(?:([Zz])|([+-])(\d{2})(?::?(\d{2}))?)?$"
)
_UNSAFE_FILTER_SQL_RE = re.compile(
    r"(;|--|/\*|\*/|\b(?:drop|delete|insert|update|alter|create|attach|detach|pragma|truncate|grant|revoke|exec|execute)\b)",
    re.IGNORECASE,
)


def _is_safe_readonly_filter_sql(sql: str) -> bool:
    s = str(sql or "").strip()
    if not s:
        return True
    return _UNSAFE_FILTER_SQL_RE.search(s) is None


@dataclass(slots=True)
class _EventTimeResolution:
    status: str  # "ok" | "unparseable" | "ambiguous_timezone"
    detected_kind: str  # "offset_aware" | "naive_local" | "date_only" | "native_aware" | "native_naive" | "invalid"
    instant_utc: datetime | None
    local_dt: datetime | None
    business_date: date | None
    business_period: str
    applied_tz_basis: str
    error: str = ""


def _bucket_business_date(d_local: date, grain: str) -> str:
    g = str(grain or "day").strip().lower()
    if g == "week":
        iso = d_local.isocalendar()
        return f"{iso.year:04d}-W{iso.week:02d}"
    if g == "month":
        return f"{d_local.year:04d}-{d_local.month:02d}"
    if g == "quarter":
        return f"{d_local.year:04d}-Q{(d_local.month - 1) // 3 + 1}"
    return d_local.isoformat()


def _resolve_event_timestamp(
    raw_ts: Any,
    *,
    grain: str,
    timezone_name: str,
    stored_timezone: str = "",
    business_day_cutoff_hour: int = 0,
    timestamp_kind: str = "",
) -> _EventTimeResolution:
    """Single source of truth for per-record event timestamp parsing and business-period attribution.

    Priority rules:
    1. Native aware `datetime` or explicit string offset (`Z`, `±HH:MM`, `±HHMM`, `±HH`):
       ALWAYS uses the record's own explicit offset -> converts to `timezone_name` -> applies shift cutoff.
    2. Native `date` or pure date string (`YYYY-MM-DD` / `YYYY/MM/DD`):
       Treated as calendar `date_only` without timezone/cutoff distortion.
    3. Naive `datetime` or naive ISO datetime string:
       Uses confirmed `stored_timezone` when provided; refuses if `timestamp_kind == 'require_offset_or_stored_tz'`
       or `stored_timezone` is explicitly marked unknown; otherwise interprets in `timezone_name`.
    4. Unparseable / ambiguous timezone abbreviations (e.g. `EST`, `TBD`):
       Explicitly marked `unparseable` and NEVER guessed or included in hits/counts.
    """
    if raw_ts is None:
        return _EventTimeResolution("unparseable", "invalid", None, None, None, "", "", "null_timestamp")

    biz_zi, biz_tz_name = _safe_zoneinfo(timezone_name)
    stored_clean = str(stored_timezone or "").strip()
    ts_kind_cfg = str(timestamp_kind or "").strip().lower()
    cutoff_h = max(0, min(int(business_day_cutoff_hour or 0), 23))

    def _finish_instant(dt_aware: datetime, det_kind: str, tz_basis: str) -> _EventTimeResolution:
        dt_utc = dt_aware.astimezone(timezone.utc)
        dt_biz = dt_utc.astimezone(biz_zi)
        shifted = (dt_biz - timedelta(hours=cutoff_h)) if cutoff_h > 0 else dt_biz
        b_date = shifted.date()
        return _EventTimeResolution(
            status="ok",
            detected_kind=det_kind,
            instant_utc=dt_utc,
            local_dt=dt_biz,
            business_date=b_date,
            business_period=_bucket_business_date(b_date, grain),
            applied_tz_basis=tz_basis,
        )

    def _resolve_naive_dt(dt_naive: datetime, det_kind: str) -> _EventTimeResolution:
        if stored_clean.upper() in ("UNKNOWN", "UNSPECIFIED") or (
            ts_kind_cfg == "require_offset_or_stored_tz" and not stored_clean
        ):
            return _EventTimeResolution(
                "ambiguous_timezone",
                det_kind,
                None,
                None,
                None,
                "",
                "ambiguous_naive_without_stored_tz",
                "naive_timestamp_requires_explicit_offset_or_stored_timezone",
            )
        if stored_clean:
            st_zi, st_name = _safe_zoneinfo(stored_clean)
            return _finish_instant(
                dt_naive.replace(tzinfo=st_zi),
                det_kind,
                f"stored_timezone({st_name})->{biz_tz_name}",
            )
        return _finish_instant(
            dt_naive.replace(tzinfo=biz_zi),
            det_kind,
            f"business_timezone({biz_tz_name})",
        )

    if isinstance(raw_ts, datetime):
        if raw_ts.tzinfo is not None:
            off_s = raw_ts.tzname() or "offset"
            return _finish_instant(raw_ts, "native_aware", f"native_offset({off_s})->{biz_tz_name}")
        return _resolve_naive_dt(raw_ts, "native_naive")

    if isinstance(raw_ts, date):
        return _EventTimeResolution(
            status="ok",
            detected_kind="date_only",
            instant_utc=None,
            local_dt=None,
            business_date=raw_ts,
            business_period=_bucket_business_date(raw_ts, grain),
            applied_tz_basis="date_only",
        )

    s = str(raw_ts).strip()
    if not s:
        return _EventTimeResolution("unparseable", "invalid", None, None, None, "", "", "empty_timestamp")

    m_date = _PURE_DATE_RE.match(s)
    if m_date:
        try:
            d_only = date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
        except ValueError:
            return _EventTimeResolution("unparseable", "invalid", None, None, None, "", "", "invalid_calendar_date")
        return _EventTimeResolution(
            status="ok",
            detected_kind="date_only",
            instant_utc=None,
            local_dt=None,
            business_date=d_only,
            business_period=_bucket_business_date(d_only, grain),
            applied_tz_basis="date_only",
        )

    m_dt = _ISO_DT_RE.match(s)
    if not m_dt:
        return _EventTimeResolution("unparseable", "invalid", None, None, None, "", "", "unrecognized_timestamp_format")

    yr, mo, dy = int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3))
    hh, mm = int(m_dt.group(4)), int(m_dt.group(5))
    ss = int(m_dt.group(6) or 0)
    frac_raw = m_dt.group(7) or ""
    usec = int(frac_raw.ljust(6, "0")) if frac_raw else 0
    try:
        dt_base = datetime(yr, mo, dy, hh, mm, ss, usec)
    except ValueError:
        return _EventTimeResolution("unparseable", "invalid", None, None, None, "", "", "invalid_datetime_components")

    z_flag = m_dt.group(8)
    off_sign = m_dt.group(9)
    if z_flag:
        return _finish_instant(
            dt_base.replace(tzinfo=timezone.utc),
            "offset_aware",
            f"record_offset(UTC)->{biz_tz_name}",
        )
    if off_sign:
        off_h = int(m_dt.group(10))
        off_m = int(m_dt.group(11) or 0)
        if off_h > 14 or off_m >= 60:
            return _EventTimeResolution("unparseable", "invalid", None, None, None, "", "", "invalid_timezone_offset")
        delta = timedelta(hours=off_h, minutes=off_m)
        if off_sign == "-":
            delta = -delta
        off_label = f"{off_sign}{off_h:02d}:{off_m:02d}"
        return _finish_instant(
            dt_base.replace(tzinfo=timezone(delta)),
            "offset_aware",
            f"record_offset({off_label})->{biz_tz_name}",
        )

    return _resolve_naive_dt(dt_base, "naive_local")


def _is_event_time_in_window(res: _EventTimeResolution, win_spec: Mapping[str, Any]) -> bool:
    """Exact half-open `[local_start, local_end)` membership check shared across counts, cohorts & samples."""
    if res.status != "ok":
        return False
    if res.detected_kind == "date_only":
        sd = win_spec.get("_start_date")
        ed = win_spec.get("_end_date")
        if isinstance(sd, date) and isinstance(ed, date) and res.business_date is not None:
            return sd <= res.business_date <= ed
        return str(win_spec.get("start_period") or "") <= res.business_period <= str(win_spec.get("end_period") or "")
    ls = win_spec.get("_local_start_dt")
    le = win_spec.get("_local_end_dt")
    if isinstance(ls, datetime) and isinstance(le, datetime) and res.local_dt is not None:
        return ls <= res.local_dt < le
    return str(win_spec.get("start_period") or "") <= res.business_period <= str(win_spec.get("end_period") or "")


def _coarse_date_range_sql(
    ts_col_quoted: str,
    *,
    start_d: date | None,
    end_d: date | None,
    dialect: str | None,
    include_malformed_probe: bool = True,
) -> str:
    """Bounded, dialect-portable coarse SQL prefilter (`[start_d - 2d, end_d + 2d]`).

    Wide enough to capture ANY valid timezone offset (`-12:00`..`+14:00`) and shift cutoff (`0..23h`),
    while avoiding full-table scans. Exact half-open instant & business-period membership is then
    enforced identically on every fetched row via `_resolve_event_timestamp`.
    """
    k = (dialect or "").strip().lower()
    txt_expr = f"CAST({ts_col_quoted} AS CHAR)" if k in ("mysql", "mariadb") else f"CAST({ts_col_quoted} AS TEXT)"
    sub_fn = "SUBSTRING" if k in ("mysql", "mariadb") else "SUBSTR"
    d10 = f"REPLACE({sub_fn}(TRIM({txt_expr}), 1, 10), '/', '-')"
    yr4 = f"{sub_fn}(TRIM({txt_expr}), 1, 4)"

    parts: list[str] = []
    if start_d is not None:
        parts.append(f"{d10} >= {_sql_lit((start_d - timedelta(days=2)).isoformat(), dialect)}")
    if end_d is not None:
        parts.append(f"{d10} <= {_sql_lit((end_d + timedelta(days=2)).isoformat(), dialect)}")
    range_pred = " AND ".join(parts) if parts else "1 = 1"
    if include_malformed_probe:
        return f"(({range_pred}) OR {yr4} < '1900' OR {yr4} > '2999')"
    return f"({range_pred})"


def _compute_event_window_spec(
    ts_col_quoted: str,
    *,
    target_period: str,
    grain: str,
    lag_periods: int | None,
    timezone_name: str,
    stored_timezone: str = "",
    timestamp_kind: str = "",
    calendar_ref: str = "",
    business_day_cutoff_hour: int | None = None,
    cross_day_attribution: str = "",
    rule_version: str = "",
    rule_source: str = "",
    require_onsite_confirmation: bool = True,
    dialect: str | None = None,
) -> dict[str, Any]:
    """Build exact, deterministic half-open event-window bounds strictly from `(target_period, grain, lag_periods)`.

    CRITICAL INVARIANTS:
    - `base_period` NEVER determines the current event window!
    - Explicit `lag_periods=0` strictly covers ONLY `target_period` (zero fallback!).
    - Explicit `lag_periods=k > 0` covers the FULL inclusive period window `[target - k, target]` upfront.
    - Exact half-open business instant bounds `[local_start, local_end)` are enforced per-record
      via `_resolve_event_timestamp` + `_is_event_time_in_window`; SQL uses a bounded ±2 day coarse prefilter
      so mixed offsets (`-05:00`, `Z`, `+09:00`) and insertion order NEVER corrupt hits or counts.
    """
    rule_confirmed = lag_periods is not None
    eff_lag = max(0, min(int(lag_periods), 12)) if lag_periods is not None else 0
    win_start = _shift_period(target_period, -eff_lag, grain or "day")
    win_end = str(target_period or "").strip()

    biz_zi, biz_tz_name = _safe_zoneinfo(timezone_name)
    stored_tz_clean = str(stored_timezone or "").strip()
    ts_kind_clean = str(timestamp_kind or "").strip().lower()
    cutoff_h = max(0, min(int(business_day_cutoff_hour), 23)) if business_day_cutoff_hour is not None else 0

    start_d, _ = _period_date_bounds(win_start, grain or "day")
    _, end_d = _period_date_bounds(win_end, grain or "day")

    local_start_dt: datetime | None = None
    local_end_dt: datetime | None = None
    bound_start_iso: str | None = None
    bound_end_iso: str | None = None
    if start_d is not None and end_d is not None:
        local_start_dt = datetime(start_d.year, start_d.month, start_d.day, cutoff_h, 0, 0, tzinfo=biz_zi)
        end_next = end_d + timedelta(days=1)
        local_end_dt = datetime(end_next.year, end_next.month, end_next.day, cutoff_h, 0, 0, tzinfo=biz_zi)
        bound_start_iso = local_start_dt.isoformat()
        bound_end_iso = local_end_dt.isoformat()

    coarse_pred = _coarse_date_range_sql(
        ts_col_quoted,
        start_d=start_d,
        end_d=end_d,
        dialect=dialect,
        include_malformed_probe=True,
    )

    mode_code = (
        "legacy_unconfirmed_conservative"
        if not rule_confirmed
        else ("strict_same_period" if eff_lag == 0 else "target_and_prior_periods")
    )
    return {
        "rule_confirmed": rule_confirmed,
        "mode": mode_code,
        "lag_periods": eff_lag,
        "start_period": win_start,
        "end_period": win_end,
        "grain": grain or "day",
        "timezone": biz_tz_name,
        "stored_timezone": stored_tz_clean or "",
        "timestamp_kind": ts_kind_clean or "auto",
        "calendar_ref": str(calendar_ref or ""),
        "business_day_cutoff_hour": cutoff_h,
        "cross_day_attribution": cross_day_attribution or "",
        "bound_start_iso": bound_start_iso,
        "bound_end_iso": bound_end_iso,
        "boundary_kind": "half_open",
        "rule_version": rule_version or ("unconfirmed_legacy" if not rule_confirmed else "confirmed"),
        "rule_source": rule_source or ("legacy_unconfirmed_conservative" if not rule_confirmed else "confirmed_rule"),
        "require_onsite_confirmation": bool(require_onsite_confirmation),
        "sql_predicate": coarse_pred,
        "_start_date": start_d,
        "_end_date": end_d,
        "_local_start_dt": local_start_dt,
        "_local_end_dt": local_end_dt,
    }


def _compute_event_business_period(
    raw_ts: Any,
    *,
    grain: str,
    timezone_name: str,
    stored_timezone: str = "",
    business_day_cutoff_hour: int = 0,
    timestamp_kind: str = "",
) -> str:
    """Resolve the exact business period of a single event timestamp via `_resolve_event_timestamp`."""
    res = _resolve_event_timestamp(
        raw_ts,
        grain=grain,
        timezone_name=timezone_name,
        stored_timezone=stored_timezone,
        business_day_cutoff_hour=business_day_cutoff_hour,
        timestamp_kind=timestamp_kind,
    )
    return res.business_period if res.status == "ok" else ""


def _tuple_sql_predicate(tuple_vals: Mapping[str, str], dialect: str | None) -> str:
    parts = [
        f"{_q_ident(col, dialect)} = {_sql_lit(val, dialect)}"
        for col, val in tuple_vals.items()
    ]
    return "(" + " AND ".join(parts) + ")" if len(parts) > 1 else parts[0]


def _composite_cohort_pred(tuples_list: Sequence[Mapping[str, str]], dialect: str | None) -> str:
    """Build exact composite-tuple SQL match predicate — NEVER Cartesian `IN (...) AND IN (...)`!"""
    if not tuples_list:
        return "1 = 0"
    if len(tuples_list[0]) == 1:
        col = next(iter(tuples_list[0].keys()))
        lits = ", ".join(_sql_lit(t[col], dialect) for t in tuples_list)
        return f"{_q_ident(col, dialect)} IN ({lits})"
    return "(" + " OR ".join(_tuple_sql_predicate(t, dialect) for t in tuples_list) + ")"


def _composite_distinct_case(tuples_list: Sequence[Mapping[str, str]], dialect: str | None) -> str:
    """Portable SQLite+PostgreSQL+MySQL exact COUNT(DISTINCT composite_object) expression."""
    if not tuples_list:
        return "0"
    if len(tuples_list[0]) == 1:
        col = _q_ident(next(iter(tuples_list[0].keys())), dialect)
        lits = ", ".join(_sql_lit(next(iter(t.values())), dialect) for t in tuples_list)
        return f"COUNT(DISTINCT CASE WHEN {col} IN ({lits}) THEN {col} END)"
    whens = " ".join(
        f"WHEN {_tuple_sql_predicate(t, dialect)} THEN {idx + 1}"
        for idx, t in enumerate(tuples_list)
    )
    return f"COUNT(DISTINCT CASE {whens} END)"


def _format_composite_label(scope_map: Mapping[str, str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in scope_map.items() if str(v).strip())


def _table_columns_from_cache(ds: Any, table_name: str) -> dict[str, str]:
    """Return `{lower_col: actual_col}` from `ds.schema_cache` for `table_name` (unmasked only)."""
    from app.data.engine import masked_columns as get_masked_columns
    from app.data.names import name_key

    masked = {name_key(c) for c in get_masked_columns(getattr(ds, "options", None))}
    tables = (getattr(ds, "schema_cache", None) or {}).get("tables") or {}
    if not isinstance(tables, Mapping):
        return {}
    t_low = str(table_name or "").strip().lower()
    tinfo = None
    for tn, info in tables.items():
        if str(tn).strip().lower() == t_low:
            tinfo = info
            break
    if not isinstance(tinfo, Mapping):
        return {}
    out: dict[str, str] = {}
    for c in tinfo.get("columns") or []:
        cn = str(c.get("name") or "") if isinstance(c, Mapping) else str(c)
        if cn and name_key(cn) not in masked:
            out[cn.lower()] = cn
    return out


async def _resolve_table_columns(ds: Any, table_name: str) -> dict[str, str]:
    """Return unmasked `{lower_col: actual_col}` from cache, falling back to a 0-row live metadata probe when cache is empty."""
    cols = _table_columns_from_cache(ds, table_name)
    if cols:
        return cols
    from app.data.engine import QueryLimits, masked_columns as get_masked_columns, run_query
    from app.data.names import name_key

    masked = {name_key(c) for c in get_masked_columns(getattr(ds, "options", None))}
    try:
        q_tbl = _q_ident(str(table_name), getattr(ds, "kind", None))
        res = await run_query(ds, f"SELECT * FROM {q_tbl} WHERE 1 = 0", limits=QueryLimits(timeout_seconds=4, max_rows=1))
        out: dict[str, str] = {}
        for cn in res.columns or []:
            cs = str(cn or "").strip()
            if cs and name_key(cs) not in masked:
                out[cs.lower()] = cs
        return out
    except Exception:  # noqa: BLE001
        return {}


def _event_window_predicate(
    ts_col_quoted: str,
    *,
    base_period: str,
    target_period: str,
    grain: str,
    dialect: str | None,
) -> str:
    """兼容辅助函数：按明确起止期构造日期桶条件（不再由 `base_period` 隐式扩大事件窗口）。"""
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


def _keyset_after_sql(col_exprs: Sequence[str], cursor_vals: Sequence[Any], dialect: str | None) -> str:
    """Strict lexicographic tuple predicate `(c0, c1, ...) > (v0, v1, ...)` portable across SQL dialects."""
    branches: list[str] = []
    for i in range(len(col_exprs)):
        eq_parts = [f"{col_exprs[j]} = {_sql_lit(cursor_vals[j], dialect)}" for j in range(i)]
        gt_part = f"{col_exprs[i]} > {_sql_lit(cursor_vals[i], dialect)}"
        branches.append(f"({' AND '.join([*eq_parts, gt_part])})")
    return f"({' OR '.join(branches)})"


async def _fetch_grouped_event_pages(
    ctx: HarnessToolContext,
    *,
    datasource: Any,
    table_quoted: str,
    group_cols: Sequence[tuple[str, str]],
    where_sql: str,
    rec_id_col_quoted: str | None,
    page_size: int,
    max_pages: int,
    track_ref: Any,
) -> dict[str, Any]:
    """Bounded, deterministic, insertion-order-invariant grouped scan with verifiable completeness.

    Aggregates narrow key columns (`GROUP BY group_cols`) so identical-timestamp ties and wide
    detail columns never exhaust row/byte caps prematurely, then paginates via strict multi-column
    keyset cursors (`LIMIT page_size + 1` probe). Completeness is verified on EVERY page from BOTH
    `q_snap["truncated"]` (executor row/byte cap) AND `len(rows) > page_size` (SQL probe cap).
    """
    dialect = getattr(datasource, "kind", None)
    is_oracle = (dialect or "").strip().lower() == "oracle"
    eff_page_size = max(10, min(int(page_size or 500), 900))
    eff_max_pages = max(1, min(int(max_pages or 6), 20))
    probe_limit = eff_page_size + 1

    key_names = [c[0] for c in group_cols]
    key_quoted = [c[1] for c in group_cols]
    group_sql = ", ".join(key_quoted)
    if rec_id_col_quoted:
        agg_sql = (
            f"COUNT(DISTINCT {rec_id_col_quoted}) + "
            f"SUM(CASE WHEN {rec_id_col_quoted} IS NULL THEN 1 ELSE 0 END) AS _ev_cnt, "
            f"MAX({rec_id_col_quoted}) AS _rep_rid"
        )
        outer_extra = ", _ev_cnt, _rep_rid"
    else:
        agg_sql = "COUNT(*) AS _ev_cnt"
        outer_extra = ", _ev_cnt"

    order_sql = ", ".join(f"{q} ASC" for q in key_quoted)
    num_keys = len(key_quoted)

    collected_rows: list[list[Any]] = []
    seen_group_keys: set[tuple[Any, ...]] = set()
    query_refs: list[str] = []
    prev_cursor: tuple[Any, ...] | None = None
    pages_fetched = 0
    rows_represented = 0
    complete = False
    truncated_by = "none"

    for page_idx in range(eff_max_pages):
        cursor_where = ""
        if prev_cursor is not None:
            cursor_where = f" WHERE {_keyset_after_sql(key_quoted, prev_cursor, dialect)}"
        base_cte = (
            f"WITH _ev_grp AS ("
            f"SELECT {group_sql}, {agg_sql} "
            f"FROM {table_quoted} "
            f"WHERE {where_sql} "
            f"GROUP BY {group_sql}"
            f") "
        )
        if is_oracle:
            page_sql = (
                f"{base_cte}"
                f"SELECT * FROM ("
                f"SELECT {group_sql}{outer_extra} FROM _ev_grp{cursor_where} ORDER BY {order_sql}"
                f") WHERE ROWNUM <= {probe_limit}"
            )
        else:
            page_sql = (
                f"{base_cte}"
                f"SELECT {group_sql}{outer_extra} FROM _ev_grp{cursor_where} "
                f"ORDER BY {order_sql} LIMIT {probe_limit}"
            )
        try:
            q_alias, q_snap, _ = await execute_and_record_query(
                ctx,
                datasource_name=datasource.name,
                sql=page_sql,
            )
        except Exception:  # noqa: BLE001
            complete = False
            truncated_by = "query_error"
            break

        track_ref(q_alias)
        query_refs.append(q_alias)
        pages_fetched += 1

        raw_rows = list(q_snap.get("rows") or [])
        exec_more = bool(q_snap.get("truncated"))
        sql_probe_more = len(raw_rows) > eff_page_size
        page_has_more = exec_more or sql_probe_more
        kept_rows = raw_rows[:eff_page_size] if sql_probe_more else raw_rows

        for r in kept_rows:
            if not r or len(r) < num_keys + 1:
                continue
            gkey = tuple(r[:num_keys])
            if gkey in seen_group_keys:
                continue
            seen_group_keys.add(gkey)
            collected_rows.append(list(r))
            try:
                rows_represented += max(1, int(r[num_keys] or 0))
            except (TypeError, ValueError):
                rows_represented += 1

        if not page_has_more:
            complete = True
            truncated_by = "none"
            break

        if not kept_rows or len(kept_rows[-1]) < num_keys:
            complete = False
            truncated_by = "unpaginatable_cursor"
            break
        cur_cursor = tuple(kept_rows[-1][:num_keys])
        if any(v is None for v in cur_cursor) or cur_cursor == prev_cursor:
            complete = False
            truncated_by = "unpaginatable_cursor"
            break
        if page_idx + 1 >= eff_max_pages:
            complete = False
            truncated_by = "executor_limit" if exec_more else "sql_probe_budget"
            break
        prev_cursor = cur_cursor

    return {
        "complete": complete,
        "truncated_by": truncated_by,
        "pages_fetched": pages_fetched,
        "max_pages": eff_max_pages,
        "page_size": eff_page_size,
        "groups_scanned": len(collected_rows),
        "rows_represented": rows_represented,
        "key_names": key_names,
        "has_rep_rid": bool(rec_id_col_quoted),
        "rows": collected_rows,
        "query_refs": query_refs,
    }


async def _fetch_event_sample_rows(
    ctx: HarnessToolContext,
    *,
    datasource: Any,
    table_quoted: str,
    sample_cols: Sequence[str],
    anom_pred: str,
    eb_kcol_quoted: str,
    eb_tcol_quoted: str,
    ev_type: str,
    raw_ts_candidates: Sequence[Any],
    extra_f: str,
    rec_id_col: str,
    track_ref: Any,
    limit_n: int = 5,
) -> tuple[str | None, list[str], list[list[Any]], bool]:
    """Step-2 targeted sample fetch: pulls wide detail columns ONLY for the top matched timestamps
    of an already-verified (or already-seen partial) event type, deterministically ordered.
    """
    dialect = getattr(datasource, "kind", None)
    is_oracle = (dialect or "").strip().lower() == "oracle"
    ts_lits = [_sql_lit(v, dialect) for v in list(dict.fromkeys(raw_ts_candidates))[:10] if v is not None]
    if not ts_lits:
        return None, list(sample_cols), [], False
    q_scols = ", ".join(_q_ident(c, dialect) for c in sample_cols)
    order_parts = [f"{eb_tcol_quoted} DESC"]
    if rec_id_col:
        order_parts.append(f"{_q_ident(rec_id_col, dialect)} DESC")
    order_sql = ", ".join(order_parts)
    where_s = (
        f"({anom_pred}) AND {eb_kcol_quoted} = {_sql_lit(ev_type, dialect)} "
        f"AND {eb_tcol_quoted} IN ({', '.join(ts_lits)}){extra_f}"
    )
    if is_oracle:
        sql = f"SELECT * FROM (SELECT {q_scols} FROM {table_quoted} WHERE {where_s} ORDER BY {order_sql}) WHERE ROWNUM <= {limit_n}"
    else:
        sql = f"SELECT {q_scols} FROM {table_quoted} WHERE {where_s} ORDER BY {order_sql} LIMIT {limit_n}"
    try:
        q_alias, q_snap, _ = await execute_and_record_query(
            ctx,
            datasource_name=datasource.name,
            sql=sql,
        )
        track_ref(q_alias)
        return (
            q_alias,
            list(q_snap.get("columns") or sample_cols),
            list(q_snap.get("rows") or []),
            bool(q_snap.get("truncated")),
        )
    except Exception:  # noqa: BLE001
        return None, list(sample_cols), [], True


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
    display_filters: Mapping[str, str] | None = None,
    include_text_timestamps: bool = False,
    allowed_source_ids: set[str] | None = None,
    respect_partial_halt: bool = False,
    frozen_event_policy: Mapping[str, Any] | None = None,
    frozen_event_policy_meta: Mapping[str, Any] | None = None,
    timezone_name: str = "Asia/Shanghai",
    restricted: bool = False,
    on_stage: Callable[[str], None] | None = None,
    validate_inputs: Callable[[Any, AttributionOntology], Awaitable[None]] | None = None,
    factor_queries: dict[tuple[str, str, str], dict[str, float]] | None = None,
    physical_bounds: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """执行 L0→L3 确定性四步漏斗异动归因并封存 `ATn` 归因证据树。"""
    from agentlab_harness.attribution.diagnostics import (
        evaluate_daily_seasonality,
        extract_scope_filters_for_metric,
        format_period_with_weekday,
        format_scope_label,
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

    allow_proposed = ctx.mode == "explore"
    attr_cfg = ctx.config.attribution
    eff_max_hops = attr_cfg.max_object_hops if max_object_hops is None else max(0, min(int(max_object_hops), 3))
    cohort_cap = int(attr_cfg.cohort_max_entities)
    min_share = float(attr_cfg.min_factor_share)
    alpha = float(attr_cfg.event_alpha)

    async with SessionLocal() as db:
        ont = await build_attribution_ontology(
            db,
            allow_proposed=allow_proposed,
            allowed_source_ids=allowed_source_ids,
        )
        if validate_inputs is not None:
            await validate_inputs(db, ont)

    clean_mkey = str(metric_key or "").strip().lower()
    root_metric = ont.metrics_by_key.get(clean_mkey)
    if root_metric is None and validate_inputs is None:
        # Standalone requests may use a unique business name. Formal selections are exact keys.
        matches = [m for m in ont.metrics_by_key.values() if (m.name or "").strip().lower() == clean_mkey]
        root_metric = matches[0] if len(matches) == 1 else None
    if root_metric is None:
        raise ValueError("未能唯一确定可用的归因指标，请重新选择已授权的口径。")

    root_ds = ont.sources_by_id.get(root_metric.source_id)
    if root_ds is None:
        raise ValueError(f"指标 `{root_metric.key}` 关联的数据源未启用或不存在")

    tool_map = await _build_analysis_callers(ctx)
    evidence_refs: list[str] = []
    unconfirmed_items: list[str] = []

    def _track_ref(alias: str | None) -> None:
        if alias and alias not in evidence_refs:
            evidence_refs.append(alias)

    # =========================================================================
    # Stage L0: Anomaly Gate (Q1 + A1 baseline)
    # =========================================================================
    if on_stage:
        on_stage("l0_gate")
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
    shown_filters = eff_filters
    if display_filters is not None:
        if set(display_filters) != set(eff_filters):
            raise ValueError("无法核对本次问数的对象范围。")
        shown_filters = dict(display_filters)
        scope_label = format_scope_label(root_metric, shown_filters)
    q1_sql, _ = compile_metric_sql(
        root_metric,
        source=root_ds,
        include_text_timestamps=include_text_timestamps,
        entities=all_ents,
        date_from=date_from,
        date_to=date_to,
        group_by_date=True,
        time_grain=eff_grain,
        filters=eff_filters or None,
        limit=HISTORY_PERIODS,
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
        physical_bounds=physical_bounds,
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
    # Metric SQL expects ISO calendar dates even when the series uses month
    # buckets. Include the full final bucket for every drill-down query.
    first_day, _ = _period_date_bounds(min(eff_base, eff_target), eff_grain)
    _, last_day = _period_date_bounds(max(eff_base, eff_target), eff_grain)
    window_start = first_day.isoformat() if first_day else min(eff_base, eff_target)
    window_end = last_day.isoformat() if last_day else max(eff_base, eff_target)

    agg_kind = infer_aggregation_type(root_metric.sql_expression)
    pref_basis = "level" if agg_kind == "ratio" else "change"
    lag_dist = 7 if comparison_mode == "wow_same_weekday" else max(1, t_idx - b_idx)
    baseline_grain = eff_grain if eff_grain in ("day", "week", "month", "quarter") else None
    a1_alias, a1_res, a1_text = await _invoke_analysis(
        ctx,
        tool_map,
        "analysis_baseline",
        query=q1_alias,
        period=p_col,
        measure=m_col,
        target=eff_target,
        basis=pref_basis,
        grain=baseline_grain,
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
            grain=baseline_grain,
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
        "scope_filters": dict(shown_filters),
        "scope_label": scope_label,
        "force_drilled": bool(force_drill and not is_anomaly and not is_partial_halt),
        "period_display": f"{format_period_with_weekday(eff_base)} → {format_period_with_weekday(eff_target)}",
    }

    should_halt = (is_partial_halt and (respect_partial_halt or not force_drill)) or (
        not is_anomaly and not force_drill
    )
    if should_halt:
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
                        include_text_timestamps=include_text_timestamps,
                        entities=all_ents,
                        date_from=window_start,
                        date_to=window_end,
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
        if on_stage:
            on_stage("seal")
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
            scope_filters=shown_filters,
            scope_label=scope_label,
            data_quality_warnings=data_quality_warnings,
            unauthorized_source_count=ont.unauthorized_source_count,
        )
        return tree

    # =========================================================================
    # Stage L1: Metric Factor DAG Decomposition (Q_fac + A_fac)
    # =========================================================================
    if on_stage:
        on_stage("l1_factors")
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
            if lk.get("kind") == "factor"
        ]
        if len(cur_links) < 2 or any(lk.get("target_metric_key") not in ont.metrics_by_key for lk in cur_links):
            break
        from app.monitoring.drilldown import check_factor_links_applicable_scope
        from app.monitoring.subjects import resolve_canonical_object_scope

        l1_canon_scope, l1_ambig_parents = await resolve_canonical_object_scope(
            metric=focal_metric,
            source=focal_ds,
            scope=eff_filters,
            entities=all_ents,
            links=cur_links,
        )
        l1_scope_ok, _, _, _ = check_factor_links_applicable_scope(
            cur_links,
            l1_canon_scope,
            ambiguous_parents=l1_ambig_parents,
        )
        if not l1_scope_ok:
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
                    include_text_timestamps=include_text_timestamps,
                    entities=all_ents,
                    date_from=window_start,
                    date_to=window_end,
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
                # Allow the caller's independent closure calculation to reuse
                # these exact child observations, never a different scope.
                if (
                    factor_queries is not None and m_item is not focal_metric
                    and not qm_snap.get("truncated") and not qm_snap.get("masked_columns")
                    and qm_snap.get("sql") == m_sql and qm_snap.get("source") == m_ds.name
                ):
                    factor_queries[(m_ds.id, m_item.key, m_sql)] = {
                        str(r[0]).strip(): float(r[-1]) for r in (qm_snap.get("rows") or [])
                        if r and r[0] is not None and r[-1] is not None
                    }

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
    if on_stage:
        on_stage("l2_entities")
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
    entity_dim_key: str = entity_col.rsplit(".", 1)[-1] if entity_col else ""
    entity_dim_idx: int = -1
    dim_key_to_col: dict[str, str] = {}
    dim_key_to_ekey: dict[str, str] = {}
    for d_idx, d_item in enumerate(metric_dims):
        dk_i = str(d_item.get("key") or "").strip()
        dc_i = str(d_item.get("column") or dk_i).rsplit(".", 1)[-1].strip()
        dek_i = str(d_item.get("entity_key") or "").strip().lower()
        if dk_i and dc_i:
            dim_key_to_col[dk_i] = dc_i
            if dek_i:
                dim_key_to_ekey[dk_i] = dek_i
            if entity_col and (
                dc_i.lower() == entity_col.rsplit(".", 1)[-1].lower()
                or (entity_key and dek_i == entity_key.lower())
            ):
                entity_dim_key = dk_i
                entity_dim_idx = d_idx

    # Parent dimensions declared BEFORE entity_dim (excluding sub-grain like shift/carrier)
    parent_dim_items: list[dict[str, Any]] = []
    for d_idx, d_item in enumerate(metric_dims):
        dk_i = str(d_item.get("key") or "").strip()
        dc_i = str(d_item.get("column") or dk_i).rsplit(".", 1)[-1].strip()
        if not dk_i or dk_i == entity_dim_key:
            continue
        is_subg = any(tok in dk_i.lower() or tok in dc_i.lower() for tok in _SUBGRAIN_DIM_TOKENS)
        if not is_subg and (entity_dim_idx >= 0 and d_idx < entity_dim_idx):
            parent_dim_items.append(d_item)

    # Extract explicit scalar parent/scope filters from eff_filters (excluding entity_dim itself)
    locked_parent_scope: dict[str, str] = {}
    locked_list_scope: dict[str, list[str]] = {}
    if eff_filters and entity_col:
        ent_bare_check = entity_col.rsplit(".", 1)[-1].lower()
        for d_item in (focal_metric.dimensions or []):
            if not isinstance(d_item, Mapping):
                continue
            dk = str(d_item.get("key") or "")
            d_col = str(d_item.get("column") or "").rsplit(".", 1)[-1].lower()
            d_ek = str(d_item.get("entity_key") or "").lower()
            if dk not in eff_filters:
                continue
            fv = eff_filters[dk]
            if d_col == ent_bare_check or (entity_key and d_ek == entity_key.lower()) or dk == entity_dim_key:
                if not isinstance(fv, (list, tuple, set)):
                    locked_entity_single_val = str(fv).strip()
                elif len(fv) == 1:
                    locked_entity_single_val = str(next(iter(fv))).strip()
            else:
                if not isinstance(fv, (list, tuple, set)):
                    sv = str(fv).strip()
                    if sv:
                        locked_parent_scope[dk] = sv
                elif len(fv) == 1:
                    sv = str(next(iter(fv))).strip()
                    if sv:
                        locked_parent_scope[dk] = sv
                elif len(fv) > 1:
                    locked_list_scope[dk] = [str(x).strip() for x in fv if str(x).strip()]

    anomalous_composite: list[dict[str, str]] = []
    control_composite: list[dict[str, str]] = []
    required_scope_keys: list[str] = list(locked_parent_scope.keys())
    inferred_parent_scope: dict[str, str] = {}
    ambiguous_parent_dims: list[dict[str, Any]] = []

    if locked_entity_single_val:
        # 作用域已锁定单一实体：保留全部显式父级约束，并在父级未显式锁定时探查底表验证其是否唯一
        from app.data.engine import QueryLimits, run_query

        if focal_metric.table_name and entity_col:
            q_ftbl_p = _q_ident(focal_metric.table_name, focal_ds.kind)
            q_ecol_p = _q_ident(entity_col.rsplit(".", 1)[-1], focal_ds.kind)
            for p_dim in parent_dim_items:
                pk = str(p_dim.get("key") or "").strip()
                pc = str(p_dim.get("column") or pk).rsplit(".", 1)[-1].strip()
                if not pk or pk in locked_parent_scope:
                    continue
                try:
                    w_p = [f"{q_ecol_p} = {_sql_lit(locked_entity_single_val, focal_ds.kind)}"]
                    for lpk, lpv in locked_parent_scope.items():
                        lpc = dim_key_to_col.get(lpk, lpk)
                        w_p.append(f"{_q_ident(lpc, focal_ds.kind)} = {_sql_lit(lpv, focal_ds.kind)}")
                    if pk in locked_list_scope:
                        lits_lp = ", ".join(_sql_lit(x, focal_ds.kind) for x in locked_list_scope[pk])
                        w_p.append(f"{_q_ident(pc, focal_ds.kind)} IN ({lits_lp})")
                    q_ps = (
                        f"SELECT DISTINCT {_q_ident(pc, focal_ds.kind)} FROM {q_ftbl_p} "
                        f"WHERE {' AND '.join(w_p)} AND {_q_ident(pc, focal_ds.kind)} IS NOT NULL LIMIT 5"
                    )
                    rp = await run_query(focal_ds, q_ps, limits=QueryLimits(timeout_seconds=6, max_rows=5))
                    p_vals = [str(row[0]).strip() for row in (rp.rows or []) if row and row[0] is not None and str(row[0]).strip()]
                    if len(p_vals) == 1:
                        inferred_parent_scope[pk] = p_vals[0]
                    elif len(p_vals) > 1:
                        ambiguous_parent_dims.append({
                            "dim_key": pk,
                            "column": pc,
                            "values": p_vals,
                            "entity_value": locked_entity_single_val,
                        })
                except Exception:  # noqa: BLE001
                    pass
        full_single_scope = {**inferred_parent_scope, **locked_parent_scope, entity_dim_key: locked_entity_single_val}
        anomalous_cohort = [locked_entity_single_val]
        anomalous_composite = [full_single_scope]
        l2_skipped_reason = (
            f"已按作用域锁定单一{entity_label}（{_format_composite_label(full_single_scope)}），跳过跨对象分群并直接用于下游事件排查"
        )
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

            # 按复合业务对象身份（含父级维度，杜绝跨厂/跨区同名对象合并）确定性划分异动组 S_anom 与正常对照组 S_ctrl
            d_cols = [str(c) for c in (q_dim_snap.get("columns") or [])]
            p_i = d_cols.index("period")
            e_i = d_cols.index(ent_bare_col)
            n_i = d_cols.index("metric_num")
            d_i = d_cols.index("metric_den")
            active_parent_cols: list[tuple[str, int]] = []
            for p_dim in parent_dim_items:
                pk_i = str(p_dim.get("key") or "").strip()
                pc_i = str(p_dim.get("column") or pk_i).rsplit(".", 1)[-1].strip()
                if pc_i in d_cols and pk_i not in locked_parent_scope:
                    active_parent_cols.append((pk_i, d_cols.index(pc_i)))

            comp_agg: dict[tuple[tuple[str, str], ...], list[float]] = {}
            for r in q_dim_snap.get("rows") or []:
                if not r or r[e_i] is None:
                    continue
                ek_val = str(r[e_i]).strip()
                c_items: list[tuple[str, str]] = list(locked_parent_scope.items())
                for pk_i, idx_p in active_parent_cols:
                    if idx_p < len(r) and r[idx_p] is not None and str(r[idx_p]).strip():
                        c_items.append((pk_i, str(r[idx_p]).strip()))
                c_items.append((entity_dim_key, ek_val))
                ckey = tuple(c_items)
                vec = comp_agg.setdefault(ckey, [0.0, 0.0, 0.0, 0.0])
                if str(r[p_i]) == eff_base:
                    vec[0] += float(r[n_i] or 0.0)
                    vec[1] += float(r[d_i] or 0.0)
                elif str(r[p_i]) == eff_target:
                    vec[2] += float(r[n_i] or 0.0)
                    vec[3] += float(r[d_i] or 0.0)

            tot_db = sum(v[1] for v in comp_agg.values()) or 1.0
            tot_dt = sum(v[3] for v in comp_agg.values()) or 1.0
            key_to_comp: dict[str, dict[str, str]] = {}
            scored_ents: list[tuple[str, float, float, float]] = []
            has_multi_parent_in_l2 = any(
                len({dict(ck).get(pk_i) for ck in comp_agg.keys() if dict(ck).get(pk_i)}) > 1
                for pk_i, _ in active_parent_cols
            )
            for pk_i, _ in active_parent_cols:
                p_distinct = {dict(ck).get(pk_i) for ck in comp_agg.keys() if dict(ck).get(pk_i)}
                if len(p_distinct) > 1 and pk_i not in required_scope_keys:
                    required_scope_keys.append(pk_i)
                elif len(p_distinct) == 1:
                    inferred_parent_scope[pk_i] = next(iter(p_distinct))
            for ck, (nb, db_v, nt, dt_v) in comp_agg.items():
                if db_v <= 0 and dt_v <= 0:
                    continue
                rb = (nb / db_v) if db_v > 0 else (nt / max(dt_v, 1.0))
                rt = (nt / dt_v) if dt_v > 0 else rb
                w_mid = 0.5 * ((db_v / tot_db) + (dt_v / tot_dt))
                rate_eff = (rt - rb) * w_mid
                signed_bad = -rate_eff if focal_direction == "down" else rate_eff
                cdict = dict(ck)
                label_k = _format_composite_label(cdict) if has_multi_parent_in_l2 else cdict[entity_dim_key]
                key_to_comp[label_k] = cdict
                scored_ents.append((label_k, signed_bad, rb, rt))

            anomalous_cohort, control_cohort, concentration_share, ent_slices = _partition_entity_cohorts(
                scored_ents,
                entity_col=ent_bare_col,
                cohort_cap=cohort_cap,
            )
            anomalous_composite = [key_to_comp[k] for k in anomalous_cohort if k in key_to_comp]
            control_composite = [key_to_comp[k] for k in control_cohort if k in key_to_comp]
            if not top_slices:
                top_slices = ent_slices
        elif (focal_metric.calc_mode or "expression") == "sql_template":
            # 多表 SQL 模板指标：通过受管编译器按完整复合对象键（父级维度 + 主实体维度）切片
            ent_dim_item = next(
                (
                    d for d in metric_dims
                    if str(d.get("column") or "").rsplit(".", 1)[-1].lower() == ent_bare_col.lower()
                    or (entity_key and str(d.get("entity_key") or "").lower() == entity_key.lower())
                ),
                metric_dims[0] if metric_dims else None,
            )
            ent_dim_key = str(ent_dim_item.get("key") or ent_bare_col) if isinstance(ent_dim_item, Mapping) else ent_bare_col
            tpl_parent_keys = [
                str(p_dim.get("key") or "").strip()
                for p_dim in parent_dim_items
                if str(p_dim.get("key") or "").strip() and str(p_dim.get("key") or "").strip() not in locked_parent_scope
            ]
            tpl_group_dims = [*tpl_parent_keys, ent_dim_key]
            tpl_dim_sql, _ = compile_metric_sql(
                focal_metric,
                source=focal_ds,
                include_text_timestamps=include_text_timestamps,
                entities=all_ents,
                date_from=window_start,
                date_to=window_end,
                group_by_date=True,
                time_grain=eff_grain,
                group_by=tpl_group_dims,
                filters=eff_filters or None,
                limit=500,
            )
            l2_query_ref, q_dim_snap, _ = await execute_and_record_query(
                ctx,
                datasource_name=focal_ds.name,
                sql=tpl_dim_sql,
                direct_metric_key=focal_metric.key,
            )
            _track_ref(l2_query_ref)
            d_cols = [str(c) for c in (q_dim_snap.get("columns") or [])]
            n_gdims = len(tpl_group_dims)
            if len(d_cols) >= n_gdims + 2:
                comp_vals_tpl: dict[tuple[tuple[str, str], ...], list[float]] = {}
                for r in q_dim_snap.get("rows") or []:
                    if not r or len(r) < n_gdims + 2 or r[0] is None or r[-1] is None:
                        continue
                    c_items = list(locked_parent_scope.items())
                    valid_row = True
                    for g_i, g_k in enumerate(tpl_group_dims):
                        gv = r[1 + g_i]
                        if gv is None or not str(gv).strip():
                            valid_row = False
                            break
                        c_items.append((g_k, str(gv).strip()))
                    if not valid_row:
                        continue
                    ckey = tuple(c_items)
                    vec = comp_vals_tpl.setdefault(ckey, [0.0, 0.0])
                    if str(r[0]) == eff_base:
                        vec[0] = float(r[-1])
                    elif str(r[0]) == eff_target:
                        vec[1] = float(r[-1])
                has_multi_parent_tpl = any(
                    len({dict(ck).get(pk_i) for ck in comp_vals_tpl.keys() if dict(ck).get(pk_i)}) > 1
                    for pk_i in tpl_parent_keys
                )
                for pk_i in tpl_parent_keys:
                    p_distinct = {dict(ck).get(pk_i) for ck in comp_vals_tpl.keys() if dict(ck).get(pk_i)}
                    if len(p_distinct) > 1 and pk_i not in required_scope_keys:
                        required_scope_keys.append(pk_i)
                    elif len(p_distinct) == 1:
                        inferred_parent_scope[pk_i] = next(iter(p_distinct))
                key_to_comp_tpl: dict[str, dict[str, str]] = {}
                scored_tpl: list[tuple[str, float, float, float]] = []
                for ck, (vb, vt) in comp_vals_tpl.items():
                    if vb == 0.0 and vt == 0.0:
                        continue
                    d_v = vt - vb
                    signed_bad = -d_v if focal_direction == "down" else d_v
                    cdict = dict(ck)
                    label_k = _format_composite_label(cdict) if has_multi_parent_tpl else cdict[ent_dim_key]
                    key_to_comp_tpl[label_k] = cdict
                    scored_tpl.append((label_k, signed_bad, vb, vt))
                anomalous_cohort, control_cohort, concentration_share, ent_slices = _partition_entity_cohorts(
                    scored_tpl,
                    entity_col=ent_dim_key,
                    cohort_cap=cohort_cap,
                )
                anomalous_composite = [key_to_comp_tpl[k] for k in anomalous_cohort if k in key_to_comp_tpl]
                control_composite = [key_to_comp_tpl[k] for k in control_cohort if k in key_to_comp_tpl]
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
            active_parent_cols_add: list[tuple[str, int]] = []
            for p_dim in parent_dim_items:
                pk_i = str(p_dim.get("key") or "").strip()
                pc_i = str(p_dim.get("column") or pk_i).rsplit(".", 1)[-1].strip()
                if pc_i in d_cols and pk_i not in locked_parent_scope:
                    active_parent_cols_add.append((pk_i, d_cols.index(pc_i)))
            comp_vals_add: dict[tuple[tuple[str, str], ...], list[float]] = {}
            for r in q_dim_snap.get("rows") or []:
                if not r or r[e_i] is None:
                    continue
                ek_val = str(r[e_i]).strip()
                c_items = list(locked_parent_scope.items())
                for pk_i, idx_p in active_parent_cols_add:
                    if idx_p < len(r) and r[idx_p] is not None and str(r[idx_p]).strip():
                        c_items.append((pk_i, str(r[idx_p]).strip()))
                c_items.append((entity_dim_key, ek_val))
                ckey = tuple(c_items)
                vec = comp_vals_add.setdefault(ckey, [0.0, 0.0])
                if str(r[p_i]) == eff_base:
                    vec[0] += float(r[m_i] or 0.0)
                elif str(r[p_i]) == eff_target:
                    vec[1] += float(r[m_i] or 0.0)

            has_multi_parent_add = any(
                len({dict(ck).get(pk_i) for ck in comp_vals_add.keys() if dict(ck).get(pk_i)}) > 1
                for pk_i, _ in active_parent_cols_add
            )
            for pk_i, _ in active_parent_cols_add:
                p_distinct = {dict(ck).get(pk_i) for ck in comp_vals_add.keys() if dict(ck).get(pk_i)}
                if len(p_distinct) > 1 and pk_i not in required_scope_keys:
                    required_scope_keys.append(pk_i)
                elif len(p_distinct) == 1:
                    inferred_parent_scope[pk_i] = next(iter(p_distinct))
            key_to_comp_add: dict[str, dict[str, str]] = {}
            scored_add: list[tuple[str, float, float, float]] = []
            for ck, (vb, vt) in comp_vals_add.items():
                if vb == 0.0 and vt == 0.0:
                    continue
                d_v = vt - vb
                signed_bad = -d_v if focal_direction == "down" else d_v
                cdict = dict(ck)
                label_k = _format_composite_label(cdict) if has_multi_parent_add else cdict[entity_dim_key]
                key_to_comp_add[label_k] = cdict
                scored_add.append((label_k, signed_bad, vb, vt))

            anomalous_cohort, control_cohort, concentration_share, ent_slices = _partition_entity_cohorts(
                scored_add,
                entity_col=ent_bare_col,
                cohort_cap=cohort_cap,
            )
            anomalous_composite = [key_to_comp_add[k] for k in anomalous_cohort if k in key_to_comp_add]
            control_composite = [key_to_comp_add[k] for k in control_cohort if k in key_to_comp_add]
            if not top_slices:
                top_slices = ent_slices

    if not anomalous_composite and anomalous_cohort:
        anomalous_composite = [{**inferred_parent_scope, **locked_parent_scope, entity_dim_key: v} for v in anomalous_cohort]
    if not control_composite and control_cohort:
        control_composite = [{**inferred_parent_scope, **locked_parent_scope, entity_dim_key: v} for v in control_cohort]

    l2_stage: dict[str, Any] = {
        "performed": bool(l2_query_ref),
        "skipped_reason": l2_skipped_reason,
        "query_ref": l2_query_ref,
        "analysis_ref": l2_analysis_ref,
        "entity_key": entity_key,
        "entity_label": entity_label,
        "anomalous_cohort": anomalous_cohort,
        "control_cohort": control_cohort,
        "anomalous_composite": anomalous_composite,
        "control_composite": control_composite,
        "required_scope_keys": list(required_scope_keys),
        "ambiguous_parent_dims": list(ambiguous_parent_dims),
        "anomalous_count": len(anomalous_cohort),
        "control_count": len(control_cohort),
        "concentration_share": round(concentration_share, 4),
        "top_slices": top_slices[:6],
    }

    # =========================================================================
    # Stage L3: 1–2 Hop Object Traversal, Upstream Cochange & Event Enrichment
    # =========================================================================
    if on_stage:
        on_stage("l3_topology_events")
    hops_traversed: list[dict[str, Any]] = []
    cochange_drivers: list[dict[str, Any]] = []
    enriched_events: list[dict[str, Any]] = []
    pruned_background_events: list[dict[str, Any]] = []
    unverifiable_event_bindings: list[dict[str, Any]] = []
    unconfirmed_event_rule_bindings: list[dict[str, Any]] = []
    event_windows_checked: list[dict[str, Any]] = []
    event_time_issues: list[dict[str, Any]] = []
    frozen_policy_issues: list[dict[str, Any]] = []
    event_evidence_completeness: list[dict[str, Any]] = []
    event_completeness_issues: list[dict[str, Any]] = []
    partial_observed_events: list[dict[str, Any]] = []
    applied_event_policy: dict[str, dict[str, Any]] = {}
    extra_unauthorized_sources = 0

    _is_v2_frozen = bool(
        (isinstance(frozen_event_policy_meta, Mapping) and frozen_event_policy_meta.get("authoritative") is True)
        or (
            isinstance(frozen_event_policy, Mapping)
            and any(
                isinstance(v, Mapping) and int(v.get("snapshot_schema_version") or 0) >= 2
                for v in frozen_event_policy.values()
            )
        )
    )
    _is_legacy_partial_frozen = (
        not _is_v2_frozen
        and isinstance(frozen_event_policy, Mapping)
        and len(frozen_event_policy) > 0
    )
    frozen_policy_mode = (
        "frozen_v2"
        if _is_v2_frozen
        else ("legacy_incomplete_snapshot" if _is_legacy_partial_frozen else "live_current")
    )

    if entity_key and anomalous_cohort:
        from app.data.engine import QueryLimits, run_query
        from app.data.entities import event_binding_channel_key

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
        queue: deque[
            tuple[int, str, str, list[str], list[str], list[dict[str, str]], list[dict[str, str]], str, list[str]]
        ] = deque([
            (
                0,
                entity_key,
                entity_dim_key,
                [c[entity_dim_key] for c in anomalous_composite] if anomalous_composite else list(anomalous_cohort),
                [c[entity_dim_key] for c in control_composite] if control_composite else list(control_cohort),
                list(anomalous_composite),
                list(control_composite),
                focal_ds.name,
                [entity_key],
            )
        ])

        while queue:
            (
                hop_idx,
                cur_ekey,
                cur_ent_dim_k,
                cur_anom,
                cur_ctrl,
                cur_anom_comp,
                cur_ctrl_comp,
                cur_src_name,
                cur_path,
            ) = queue.popleft()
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
                # Propagate locked parent scope filters to upstream driver metric when supported
                for lpk, lpv in locked_parent_scope.items():
                    if any(
                        isinstance(d, Mapping) and str(d.get("key") or "").lower() == lpk.lower()
                        for d in (drv_metric.dimensions or [])
                    ):
                        drv_filters.setdefault(lpk, lpv)

                try:
                    drv_sql, _ = compile_metric_sql(
                        drv_metric,
                        source=drv_ds,
                        include_text_timestamps=include_text_timestamps,
                        entities=all_ents,
                        date_from=date_from,
                        date_to=date_to,
                        group_by_date=True,
                        time_grain=eff_grain,
                        filters=drv_filters or None,
                        limit=HISTORY_PERIODS,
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

            # 3B. 离散事件流对照组富集检验（完整复合业务对象键 + 权威冻结通道 + 逐条统一时间归属）
            eval_bindings: list[tuple[str, dict[str, Any]]] = []
            if _is_v2_frozen:
                # Authoritative v2 frozen snapshot: iterate ONLY the frozen channel set for `cur_ekey`!
                for fk_raw, f_val in sorted((frozen_event_policy or {}).items(), key=lambda kv: str(kv[0])):
                    if not isinstance(f_val, Mapping):
                        continue
                    f_ek = str(f_val.get("entity_key") or "").strip().lower()
                    if f_ek and f_ek != cur_ekey:
                        continue
                    if not f_ek and "::" in str(fk_raw) and str(fk_raw).split("::", 1)[0].strip().lower() != cur_ekey:
                        continue
                    eff_copy = dict(f_val)
                    ch_k = str(eff_copy.get("channel_key") or fk_raw or event_binding_channel_key(cur_ekey, eff_copy))
                    eval_bindings.append((ch_k, eff_copy))
            elif _is_legacy_partial_frozen:
                # Legacy partial snapshot (lacks `snapshot_schema_version >= 2` / `filter_sql` / channel identity).
                # Refuse to execute whenever live bindings carry unfrozen `filter_sql`, multi-stream collisions
                # on the same table, or drifted `rule_version` — NEVER mislabel live v2 filter results as v1!
                # Only allow backwards-compatible window/cutoff overlay when the matched live table has no
                # unfrozen filter_sql, no stream collision, and no version drift.
                legacy_map = {
                    str(k).strip().lower(): v
                    for k, v in (frozen_event_policy or {}).items()
                    if isinstance(v, Mapping)
                }
                live_for_ent = list(ont.entity_events.get(cur_ekey, []))
                tbl_counts: dict[str, int] = {}
                for l_eb in live_for_ent:
                    tn = str(l_eb.get("table_name") or "").strip().lower()
                    tbl_counts[tn] = tbl_counts.get(tn, 0) + 1
                any_unsafe_legacy = False
                for l_eb in live_for_ent:
                    tn = str(l_eb.get("table_name") or "").strip().lower()
                    f_pol = legacy_map.get(f"{cur_ekey}::{tn}") or legacy_map.get(tn)
                    if not isinstance(f_pol, Mapping):
                        # Newly added table not present in legacy snapshot -> never leak into legacy run!
                        continue
                    live_filter = str(l_eb.get("filter_sql") or "").strip()
                    snap_has_filter = "filter_sql" in f_pol
                    live_ver = str(l_eb.get("rule_version") or "").strip()
                    snap_ver = str(f_pol.get("rule_version") or "").strip()
                    ver_drifted = bool(live_ver and snap_ver and live_ver != snap_ver)
                    multi_stream_collision = tbl_counts.get(tn, 0) > 1
                    if (live_filter and not snap_has_filter) or ver_drifted or multi_stream_collision:
                        any_unsafe_legacy = True
                        continue
                    merged_eb = {**dict(l_eb), **{k: v for k, v in f_pol.items() if k != "frozen_at"}}
                    ch_k = event_binding_channel_key(cur_ekey, merged_eb)
                    eval_bindings.append((ch_k, merged_eb))
                if any_unsafe_legacy or (not eval_bindings and legacy_map):
                    frozen_policy_issues.append({
                        "code": "legacy_incomplete_snapshot",
                        "label": "旧版快照不完整",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "reason": (
                            "历史监控版本使用的是旧格式部分快照，未完整冻结事件来源清单与筛选条件（filter_sql），"
                            "且现行绑定已包含未冻结筛选条件、多通道变更或版本漂移，系统已停止以旧版本名义读取现行配置。"
                        ),
                        "action": "如需使用当前已发布规则重新核查，请显式选择“按当前已发布规则重评”（系统将生成新报告并保留原报告）。",
                    })
            else:
                seen_live_ch: set[str] = set()
                for idx_eb, live_eb in enumerate(ont.entity_events.get(cur_ekey, [])):
                    ch_k = str(live_eb.get("channel_key") or event_binding_channel_key(cur_ekey, live_eb))
                    if ch_k in seen_live_ch:
                        bid_s = str(live_eb.get("id") or f"ch{idx_eb + 1}").strip().lower()
                        ch_k = f"{ch_k}::{bid_s}"
                    seen_live_ch.add(ch_k)
                    eval_bindings.append((ch_k, dict(live_eb)))

            for ch_key, eff_eb in eval_bindings:
                if eff_eb.get("status") == "proposed":
                    tag = f"event_binding:{cur_ekey}:{eff_eb.get('source_name')}.{eff_eb.get('table_name')}"
                    if tag not in unconfirmed_items:
                        unconfirmed_items.append(tag)

                eb_tbl_raw = str(eff_eb.get("table_name") or "").strip()
                if not eb_tbl_raw:
                    continue

                eb_src_id = str(eff_eb.get("source_id") or "").strip()
                eb_src_name = str(eff_eb.get("source_name") or "").strip()
                eb_ds = (
                    (ont.sources_by_id.get(eb_src_id) if eb_src_id else None)
                    or (ont.sources_by_name.get(eb_src_name.lower()) if eb_src_name else None)
                )
                if eb_ds is None:
                    src_disp = "受限数据源" if restricted else (eb_src_name or eb_src_id or "未知数据源")
                    is_revoked = bool(
                        (eb_src_id and eb_src_id in ont.unauthorized_source_ids)
                        or (eb_src_name and eb_src_name.lower() in ont.unauthorized_source_names)
                    )
                    if is_revoked:
                        extra_unauthorized_sources += 1
                        frozen_policy_issues.append({
                            "code": "frozen_source_permission_revoked",
                            "label": "跨源权限已收回",
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "table_name": "" if restricted else eb_tbl_raw,
                            "reason": (
                                f"当前执行主体对事件通道依赖的数据源（{src_disp}）已无访问权限，"
                                "已按最新授权边界停止查询该通道（保留已核验主指标与量化结果）。"
                            ),
                            "action": "如需重现该事件通道证据，请先向管理员申请恢复对应数据源只读权限。",
                        })
                    elif _is_v2_frozen:
                        frozen_policy_issues.append({
                            "code": "frozen_source_unavailable",
                            "label": "历史事件数据源不可用",
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "table_name": "" if restricted else eb_tbl_raw,
                            "reason": (
                                f"该版本冻结的事件通道所依赖的数据源（{src_disp}）已删除或停用，"
                                "无法按原规则读取事件记录（已核验主指标数值保持有效）。"
                            ),
                            "action": "请检查数据源状态，或显式按当前已发布规则重新评估。",
                        })
                    continue

                # Guard 1: If hop 0 had ambiguous parent ownership (same-name object across >1 parents with no parent locked),
                # NEVER guess or relax parent filters!
                if hop_idx == 0 and ambiguous_parent_dims:
                    amb_desc = "、".join(
                        f"{a['dim_key']}({'/'.join(a['values'])})" for a in ambiguous_parent_dims
                    )
                    unverifiable_event_bindings.append({
                        "status": "unverifiable_object_ownership",
                        "code": "event_ownership_unverifiable",
                        "label": "事件归属无法核实",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "table_name": "" if restricted else eb_tbl_raw,
                        "missing_scope_keys": [a["dim_key"] for a in ambiguous_parent_dims],
                        "reason": (
                            f"对象「{cur_anom[0] if cur_anom else cur_elabel}」同时存在于多个上级作用域（{amb_desc}），"
                            "且当前分析范围未指定上级归属，无法证明事件记录归属关系，已按安全边界停止关联（禁止放宽条件）。"
                        ),
                        "action": f"请在监控范围或诊断条件中明确指定上级维度（{', '.join(a['dim_key'] for a in ambiguous_parent_dims)}）后再核查关联事件。",
                    })
                    continue

                # Inspect authorized unmasked schema columns on event table (with 0-row live metadata fallback)
                eb_valid_cols = await _resolve_table_columns(eb_ds, eb_tbl_raw)
                req_phys_cols = [
                    str(eff_eb.get("entity_column") or "").strip(),
                    str(eff_eb.get("timestamp_column") or "").strip(),
                    str(eff_eb.get("event_type_column") or "").strip(),
                ]
                missing_phys = [
                    c for c in req_phys_cols
                    if not c or (eb_valid_cols and c.lower() not in eb_valid_cols)
                ]
                if not eb_valid_cols or missing_phys:
                    tbl_disp = "事件通道" if restricted else f"事件表「{eb_tbl_raw}」"
                    frozen_policy_issues.append({
                        "code": "frozen_schema_or_column_drifted",
                        "label": "事件表结构或脱敏策略已变更",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "channel_key": "" if restricted else ch_key,
                        "table_name": "" if restricted else eb_tbl_raw,
                        "missing_columns": [] if restricted else missing_phys,
                        "reason": (
                            f"{tbl_disp}不存在或关键列（{'、'.join(missing_phys) if (missing_phys and not restricted) else '受限列'}）"
                            "已被移除/列入脱敏遮罩，无法按当前规则读取事件记录。"
                        ),
                        "action": "请核对事件表结构及数据源脱敏配置，或更新事件绑定后重新发布。",
                    })
                    continue

                raw_filter_sql = str(eff_eb.get("filter_sql") or "").strip()
                if raw_filter_sql and not _is_safe_readonly_filter_sql(raw_filter_sql):
                    frozen_policy_issues.append({
                        "code": "unsafe_event_filter_sql",
                        "label": "事件筛选条件未通过安全校验",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "channel_key": "" if restricted else ch_key,
                        "reason": "事件通道的 filter_sql 包含不受支持的非只读语法，已拒绝执行。",
                        "action": "请检查事件绑定的只读过滤条件并重新发布。",
                    })
                    continue

                eb_scope_cfg = {
                    **{str(k): str(v) for k, v in (eff_eb.get("scope_columns") or {}).items() if str(k).strip() and str(v).strip()},
                    **{str(k): str(v) for k, v in (eff_eb.get("parent_scope_columns") or {}).items() if str(k).strip() and str(v).strip()},
                }
                eb_scope_cfg_low = {k.lower(): v for k, v in eb_scope_cfg.items()}

                # Collect ALL active scope keys present in composite cohorts (other than cur_ent_dim_k)
                cohort_scope_keys: list[str] = []
                for c_item in (*cur_anom_comp, *cur_ctrl_comp):
                    for sk in c_item.keys():
                        if sk != cur_ent_dim_k and sk not in cohort_scope_keys:
                            cohort_scope_keys.append(sk)

                # Resolve every active scope key onto an authorized unmasked physical column on eb_tbl
                resolved_scope_col_map: dict[str, str] = {}
                missing_required_keys: list[str] = []
                explicit_broken_keys: list[str] = []

                def _resolve_scope_col_on_event_table(sk: str) -> tuple[str | None, bool]:
                    dim_phys = dim_key_to_col.get(sk, sk)
                    mapped = eb_scope_cfg_low.get(sk.lower()) or eb_scope_cfg_low.get(dim_phys.lower())
                    if mapped:
                        if mapped.lower() in eb_valid_cols:
                            return (eb_valid_cols[mapped.lower()], False)
                        return (None, True)
                    p_ekey = dim_key_to_ekey.get(sk)
                    if p_ekey and p_ekey in ont.entities_by_key:
                        from app.data.entities import confirmed_bindings

                        pb_list = confirmed_bindings(
                            ont.entities_by_key[p_ekey],
                            source_name=eb_ds.name,
                            table_name=eb_tbl_raw,
                        )
                        if pb_list:
                            pcol_c = str(pb_list[0].get("column_name") or "").strip()
                            if pcol_c and pcol_c.lower() in eb_valid_cols:
                                return (eb_valid_cols[pcol_c.lower()], False)
                    for cand_c in (sk.lower(), dim_phys.lower()):
                        if cand_c in eb_valid_cols:
                            return (eb_valid_cols[cand_c], False)
                    return (None, False)

                for sk in cohort_scope_keys:
                    ev_scol, was_broken = _resolve_scope_col_on_event_table(sk)
                    if ev_scol:
                        resolved_scope_col_map[sk] = ev_scol
                    else:
                        if was_broken:
                            explicit_broken_keys.append(sk)
                        if sk in required_scope_keys or hop_idx == 0:
                            uniqueness_proven = False
                            if (
                                not was_broken
                                and not eb_scope_cfg
                                and sk not in explicit_broken_keys
                                and focal_metric.table_name
                                and sk in dim_key_to_col
                            ):
                                req_vals = {
                                    str(c_it.get(sk) or "").strip()
                                    for c_it in (*cur_anom_comp, *cur_ctrl_comp)
                                    if str(c_it.get(sk) or "").strip()
                                }
                                if len(req_vals) == 1:
                                    req_single = next(iter(req_vals))
                                    try:
                                        q_uniq = (
                                            f"SELECT DISTINCT {_q_ident(dim_key_to_col[sk], focal_ds.kind)} "
                                            f"FROM {_q_ident(focal_metric.table_name, focal_ds.kind)} "
                                            f"WHERE {_q_ident(dim_key_to_col[sk], focal_ds.kind)} IS NOT NULL LIMIT 3"
                                        )
                                        ru = await run_query(focal_ds, q_uniq, limits=QueryLimits(timeout_seconds=6, max_rows=3))
                                        all_pvals = [
                                            str(row[0]).strip()
                                            for row in (ru.rows or [])
                                            if row and row[0] is not None and str(row[0]).strip()
                                        ]
                                        if len(all_pvals) == 1 and all_pvals[0] == req_single:
                                            uniqueness_proven = True
                                    except Exception:  # noqa: BLE001
                                        uniqueness_proven = False
                            if not uniqueness_proven:
                                missing_required_keys.append(sk)

                # Guard 2: Missing parent scope mapping when uniqueness CANNOT be proven -> REFUSE to relax!
                if missing_required_keys:
                    tbl_disp = "关联事件源" if restricted else f"事件表「{eb_tbl_raw}」"
                    miss_str = "、".join(missing_required_keys)
                    unverifiable_event_bindings.append({
                        "status": "unverifiable_object_ownership",
                        "code": "event_ownership_unverifiable",
                        "label": "事件归属无法核实",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "table_name": "" if restricted else eb_tbl_raw,
                        "missing_scope_keys": list(missing_required_keys),
                        "reason": (
                            f"{tbl_disp}缺少上级对象归属映射列（{miss_str}），且当前数据源存在多个上级组织或无法证明对象编码全局唯一，"
                            "已按安全边界停止关联事件（保留已核验指标数值与量化拆解，禁止放宽条件跨组织取证）。"
                        ),
                        "action": f"请在业务建模或实体事件绑定中补充 {miss_str} 对应的事件表归属列映射并重新发布后再复查事件线索。",
                    })
                    continue

                # Build translated composite tuples for anomalous & control cohorts (strictly disjoint!)
                eb_ecol_raw = eb_valid_cols.get(str(eff_eb["entity_column"]).lower(), str(eff_eb["entity_column"]))
                eb_tcol_raw = eb_valid_cols.get(str(eff_eb["timestamp_column"]).lower(), str(eff_eb["timestamp_column"]))
                eb_kcol_raw = eb_valid_cols.get(str(eff_eb["event_type_column"]).lower(), str(eff_eb["event_type_column"]))

                def _translate_comp_tuples(comp_list: Sequence[Mapping[str, str]]) -> list[tuple[dict[str, str], dict[str, str]]]:
                    out_t: list[tuple[dict[str, str], dict[str, str]]] = []
                    seen_t: set[tuple[tuple[str, str], ...]] = set()
                    for c_dict in comp_list:
                        raw_ev = str(c_dict.get(cur_ent_dim_k) or "").strip()
                        if not raw_ev:
                            continue
                        tr_vals = _translate_cohort(
                            cur_ent,
                            [raw_ev],
                            from_source=cur_src_name,
                            to_source=eb_ds.name,
                            allow_proposed=allow_proposed,
                            confirmed_target_binding=(str(eff_eb.get("status") or "confirmed") != "proposed"),
                            max_items=1,
                        )
                        if not tr_vals:
                            continue
                        ev_tuple: dict[str, str] = {}
                        canon_scope: dict[str, str] = {}
                        for sk, ev_scol in resolved_scope_col_map.items():
                            sv = str(c_dict.get(sk) or "").strip()
                            if sv:
                                p_ent_k = dim_key_to_ekey.get(sk)
                                p_ent_obj = ont.entities_by_key.get(p_ent_k) if p_ent_k else None
                                tr_sv = _translate_cohort(
                                    p_ent_obj,
                                    [sv],
                                    from_source=cur_src_name,
                                    to_source=eb_ds.name,
                                    allow_proposed=allow_proposed,
                                    confirmed_target_binding=(str(eff_eb.get("status") or "confirmed") != "proposed"),
                                    max_items=1,
                                )
                                if not tr_sv:
                                    ev_tuple = {}
                                    break
                                ev_tuple[ev_scol] = tr_sv[0]
                                canon_scope[sk] = sv
                        if resolved_scope_col_map and not ev_tuple:
                            continue
                        ev_tuple[eb_ecol_raw] = tr_vals[0]
                        canon_scope[cur_ent_dim_k] = raw_ev
                        sig = tuple(sorted(ev_tuple.items()))
                        if sig not in seen_t:
                            seen_t.add(sig)
                            out_t.append((ev_tuple, canon_scope))
                            if len(out_t) >= cohort_cap:
                                break
                    return out_t

                anom_pairs = _translate_comp_tuples(cur_anom_comp)
                ctrl_pairs_raw = _translate_comp_tuples(cur_ctrl_comp)
                anom_sigs = {tuple(sorted(ev_t.items())) for ev_t, _ in anom_pairs}
                ctrl_pairs = [(ev_t, cs) for ev_t, cs in ctrl_pairs_raw if tuple(sorted(ev_t.items())) not in anom_sigs]
                if not anom_pairs:
                    continue

                anom_tuples = [ev_t for ev_t, _ in anom_pairs]
                ctrl_tuples = [ev_t for ev_t, _ in ctrl_pairs]
                anom_canon_scopes = [cs for _, cs in anom_pairs]

                eb_tbl = _q_ident(eb_tbl_raw, eb_ds.kind)
                eb_tcol = _q_ident(eb_tcol_raw, eb_ds.kind)
                eb_kcol = _q_ident(eb_kcol_raw, eb_ds.kind)

                anom_pred = _composite_cohort_pred(anom_tuples, eb_ds.kind)
                ctrl_pred = _composite_cohort_pred(ctrl_tuples, eb_ds.kind) if ctrl_tuples else ""
                all_pred = f"(({anom_pred}) OR ({ctrl_pred}))" if ctrl_pred else anom_pred

                # Exact per-record time contract (ZERO table-wide LIMIT 1 timezone sniffing!)
                eff_biz_tz = str(eff_eb.get("timezone") or timezone_name or "Asia/Shanghai").strip()
                eff_stored_tz = str(eff_eb.get("stored_timezone") or "").strip()
                eff_ts_kind = str(eff_eb.get("timestamp_kind") or "").strip().lower()
                eff_cal_ref = str(eff_eb.get("calendar_ref") or "").strip()
                raw_lag_cfg = eff_eb.get("event_window_lag_periods")
                raw_cutoff_cfg = eff_eb.get("business_day_cutoff_hour")
                eff_cutoff_h = max(0, min(int(raw_cutoff_cfg), 23)) if raw_cutoff_cfg is not None else 0

                win_spec = _compute_event_window_spec(
                    eb_tcol,
                    target_period=eff_target,
                    grain=eff_grain,
                    lag_periods=(int(raw_lag_cfg) if raw_lag_cfg is not None else None),
                    timezone_name=eff_biz_tz,
                    stored_timezone=eff_stored_tz,
                    timestamp_kind=eff_ts_kind,
                    calendar_ref=eff_cal_ref,
                    business_day_cutoff_hour=eff_cutoff_h,
                    cross_day_attribution=str(eff_eb.get("cross_day_attribution") or ""),
                    rule_version=str(eff_eb.get("rule_version") or ""),
                    rule_source=str(eff_eb.get("rule_source") or ""),
                    require_onsite_confirmation=(
                        bool(eff_eb.get("require_onsite_confirmation"))
                        if eff_eb.get("require_onsite_confirmation") is not None
                        else True
                    ),
                    dialect=eb_ds.kind,
                )
                win_spec_public = {
                    k: v for k, v in win_spec.items() if k != "sql_predicate" and not str(k).startswith("_")
                }
                channel_label = (
                    f"{cur_elabel}通道#{len(applied_event_policy) + 1}"
                    if restricted
                    else f"{eb_tbl_raw}.{eb_kcol_raw}"
                )
                applied_event_policy[ch_key] = {
                    "snapshot_schema_version": 2,
                    "channel_key": ch_key,
                    "channel_label": channel_label,
                    "entity_key": cur_ekey,
                    "source_id": str(eb_ds.id),
                    "source_name": "" if restricted else eb_ds.name,
                    "table_name": "" if restricted else eb_tbl_raw,
                    "entity_column": "" if restricted else eb_ecol_raw,
                    "timestamp_column": "" if restricted else eb_tcol_raw,
                    "event_type_column": "" if restricted else eb_kcol_raw,
                    "record_id_column": "" if restricted else str(eff_eb.get("record_id_column") or ""),
                    "scope_columns": {} if restricted else dict(eb_scope_cfg),
                    "filter_sql": "" if restricted else raw_filter_sql,
                    "filter_sql_present": bool(raw_filter_sql),
                    "event_window_lag_periods": (int(raw_lag_cfg) if raw_lag_cfg is not None else None),
                    "timezone": win_spec_public["timezone"],
                    "stored_timezone": win_spec_public["stored_timezone"],
                    "timestamp_kind": win_spec_public["timestamp_kind"],
                    "calendar_ref": win_spec_public["calendar_ref"],
                    "business_day_cutoff_hour": win_spec_public["business_day_cutoff_hour"],
                    "rule_version": win_spec_public["rule_version"],
                    "rule_source": win_spec_public["rule_source"],
                }
                event_windows_checked.append({
                    "entity_key": cur_ekey,
                    "channel_key": "" if restricted else ch_key,
                    "channel_label": channel_label,
                    "table_name": "" if restricted else eb_tbl_raw,
                    "event_type_column": "" if restricted else eb_kcol_raw,
                    "filter_sql_present": bool(raw_filter_sql),
                    **win_spec_public,
                })
                if not win_spec["rule_confirmed"]:
                    unconfirmed_event_rule_bindings.append({
                        "code": "event_window_rule_unconfirmed",
                        "label": "规则未确认",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "channel_key": "" if restricted else ch_key,
                        "table_name": "" if restricted else eb_tbl_raw,
                        "applied_window": f"{win_spec['start_period']} ~ {win_spec['end_period']}（保守仅查当期，lag=0）",
                        "reason": "该事件绑定尚未显式确认事件时间窗口规则，运行时已采取保守当期策略（仅查目标期），请业务人员复核确认时间窗口。",
                        "action": "请在业务建模中心确认事件时间窗口规则（仅查当期 / 当期及前 1 期）并重新发布。",
                    })

                # Detect source record ID column (if present & unmasked) for verifiable per-record trace_ref
                rec_id_col = str(eff_eb.get("record_id_column") or "").strip()
                if rec_id_col:
                    rec_id_col = eb_valid_cols.get(rec_id_col.lower(), "")
                if not rec_id_col and eb_valid_cols:
                    for cand_rid in _RECORD_ID_CANDIDATES:
                        if cand_rid in eb_valid_cols and cand_rid not in {
                            eb_ecol_raw.lower(),
                            eb_tcol_raw.lower(),
                            eb_kcol_raw.lower(),
                        }:
                            rec_id_col = eb_valid_cols[cand_rid]
                            break

                # Build Step-2 sample column list (detail/severity columns are ONLY fetched in Step 2 for final
                # top-5 sample rows — NEVER in the Step-1 discovery scan, preventing wide text from hitting byte caps!)
                sample_cols: list[str] = []
                if rec_id_col:
                    sample_cols.append(rec_id_col)
                for _, ev_scol in resolved_scope_col_map.items():
                    if ev_scol not in sample_cols:
                        sample_cols.append(ev_scol)
                for core_c in (eb_tcol_raw, eb_ecol_raw, eb_kcol_raw):
                    if core_c and core_c not in sample_cols:
                        sample_cols.append(core_c)
                if str(eff_eb.get("severity_column") or "").strip():
                    sc_v = eb_valid_cols.get(str(eff_eb["severity_column"]).strip().lower(), "")
                    if sc_v and sc_v not in sample_cols:
                        sample_cols.append(sc_v)
                for dc in eff_eb.get("detail_columns") or []:
                    dc_s = eb_valid_cols.get(str(dc).strip().lower(), "")
                    if dc_s and dc_s not in sample_cols:
                        sample_cols.append(dc_s)

                # Step 1: Narrow-column grouped scan with strict keyset pagination & verifiable completeness
                cand_group_cols_raw: list[str] = []
                for c_raw in (eb_tcol_raw, eb_kcol_raw, eb_ecol_raw, *sorted(resolved_scope_col_map.values())):
                    if c_raw and c_raw.lower() not in {x.lower() for x in cand_group_cols_raw}:
                        cand_group_cols_raw.append(c_raw)
                cand_group_cols = [(c, _q_ident(c, eb_ds.kind)) for c in cand_group_cols_raw]
                coarse_pred = win_spec["sql_predicate"]
                extra_f = f" AND ({raw_filter_sql})" if raw_filter_sql else ""
                cand_where = (
                    f"({coarse_pred}) AND ({all_pred}) "
                    f"AND {eb_kcol} IS NOT NULL AND {eb_tcol} IS NOT NULL{extra_f}"
                )
                eff_page_size = int(getattr(attr_cfg, "event_page_size", 500) or 500)
                eff_max_pages = int(getattr(attr_cfg, "event_max_pages", 6) or 6)
                cand_scan = await _fetch_grouped_event_pages(
                    ctx,
                    datasource=eb_ds,
                    table_quoted=eb_tbl,
                    group_cols=cand_group_cols,
                    where_sql=cand_where,
                    rec_id_col_quoted=(_q_ident(rec_id_col, eb_ds.kind) if rec_id_col else None),
                    page_size=eff_page_size,
                    max_pages=eff_max_pages,
                    track_ref=_track_ref,
                )
                q_ev_alias = cand_scan["query_refs"][0] if cand_scan["query_refs"] else ""
                cand_complete = bool(cand_scan["complete"])
                cand_truncated = not cand_complete
                event_evidence_completeness.append({
                    "stage": "current_window",
                    "entity_key": cur_ekey,
                    "entity_label": cur_elabel,
                    "channel_key": "" if restricted else ch_key,
                    "channel_label": channel_label,
                    "complete": cand_complete,
                    "status": "complete" if cand_complete else "incomplete_budget_exhausted",
                    "truncated_by": cand_scan["truncated_by"],
                    "pages_fetched": cand_scan["pages_fetched"],
                    "max_pages": cand_scan["max_pages"],
                    "page_size": cand_scan["page_size"],
                    "groups_scanned": cand_scan["groups_scanned"],
                    "rows_scanned": cand_scan["rows_represented"],
                    "query_refs": list(cand_scan["query_refs"]),
                    "window": f"{win_spec['start_period']} ~ {win_spec['end_period']}",
                })

                # Map composite tuple signatures for O(1) exact cohort membership lookup
                tuple_cols_order = sorted({*resolved_scope_col_map.values(), eb_ecol_raw})
                anom_sig_to_idx: dict[tuple[str, ...], int] = {
                    tuple(str(t.get(c, "")).strip() for c in tuple_cols_order): idx
                    for idx, t in enumerate(anom_tuples)
                }
                ctrl_sig_to_idx: dict[tuple[str, ...], int] = {
                    tuple(str(t.get(c, "")).strip() for c in tuple_cols_order): idx
                    for idx, t in enumerate(ctrl_tuples)
                }

                # Unified per-group classification across hits, cohorts, row counts & time validation!
                ev_anom_entities: dict[str, set[int]] = {}
                ev_ctrl_entities: dict[str, set[int]] = {}
                ev_anom_groups: dict[str, list[tuple[dict[str, Any], _EventTimeResolution, int, str]]] = {}
                ev_anom_row_counts: dict[str, int] = {}
                ev_ctrl_count: dict[str, int] = {}
                unparseable_cnt = 0
                ambiguous_tz_cnt = 0

                num_cand_keys = len(cand_group_cols_raw)
                has_rep_rid = bool(cand_scan["has_rep_rid"])
                for grp_row in cand_scan["rows"]:
                    rec = {cand_group_cols_raw[i]: grp_row[i] for i in range(num_cand_keys)}
                    rec_low = {str(k).lower(): v for k, v in rec.items()}
                    try:
                        grp_cnt = max(1, int(grp_row[num_cand_keys] or 1))
                    except (TypeError, ValueError):
                        grp_cnt = 1
                    rep_rid_raw = grp_row[num_cand_keys + 1] if (has_rep_rid and len(grp_row) > num_cand_keys + 1) else None
                    rep_rid = str(rep_rid_raw).strip() if (rep_rid_raw is not None and str(rep_rid_raw).strip()) else ""

                    ev_type_v = str(rec_low.get(eb_kcol_raw.lower()) or "").strip()
                    if not ev_type_v:
                        continue
                    row_sig = tuple(
                        str(rec_low.get(c.lower(), "") if rec_low.get(c.lower()) is not None else "").strip()
                        for c in tuple_cols_order
                    )
                    is_anom_row = row_sig in anom_sig_to_idx
                    is_ctrl_row = (not is_anom_row) and (row_sig in ctrl_sig_to_idx)
                    if not is_anom_row and not is_ctrl_row:
                        continue

                    t_res = _resolve_event_timestamp(
                        rec_low.get(eb_tcol_raw.lower()),
                        grain=eff_grain,
                        timezone_name=win_spec["timezone"],
                        stored_timezone=eff_stored_tz,
                        business_day_cutoff_hour=eff_cutoff_h,
                        timestamp_kind=eff_ts_kind,
                    )
                    if t_res.status == "unparseable":
                        unparseable_cnt += grp_cnt
                        continue
                    if t_res.status == "ambiguous_timezone":
                        ambiguous_tz_cnt += grp_cnt
                        continue
                    if not _is_event_time_in_window(t_res, win_spec):
                        continue

                    t_idx = anom_sig_to_idx[row_sig] if is_anom_row else ctrl_sig_to_idx[row_sig]
                    if is_anom_row:
                        ev_anom_entities.setdefault(ev_type_v, set()).add(t_idx)
                        ev_anom_row_counts[ev_type_v] = ev_anom_row_counts.get(ev_type_v, 0) + grp_cnt
                        ev_anom_groups.setdefault(ev_type_v, []).append((rec, t_res, grp_cnt, rep_rid))
                    else:
                        ev_ctrl_entities.setdefault(ev_type_v, set()).add(t_idx)
                        ev_ctrl_count[ev_type_v] = ev_ctrl_count.get(ev_type_v, 0) + grp_cnt

                if unparseable_cnt > 0 or ambiguous_tz_cnt > 0:
                    issue_bits: list[str] = []
                    if unparseable_cnt > 0:
                        issue_bits.append(f"{unparseable_cnt} 条记录时间格式无法可靠解析")
                    if ambiguous_tz_cnt > 0:
                        issue_bits.append(f"{ambiguous_tz_cnt} 条无时区记录缺少已确认存储时区")
                    event_time_issues.append({
                        "code": "event_timestamp_unparseable_or_ambiguous",
                        "label": "部分事件时间无法可靠归属",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "channel_key": "" if restricted else ch_key,
                        "channel_label": channel_label,
                        "table_name": "" if restricted else eb_tbl_raw,
                        "unparseable_count": unparseable_cnt,
                        "ambiguous_timezone_count": ambiguous_tz_cnt,
                        "truncated": False,
                        "reason": f"事件通道（{channel_label}）存在 {'，'.join(issue_bits)}；已从命中计数与关联线索中剔除，禁止猜测归属。",
                        "action": "请检查源表事件时间字段规范并确认存储时区（stored_timezone）后重新核查。",
                    })

                def _group_sort_key(item: tuple[dict[str, Any], _EventTimeResolution, int, str]) -> tuple[float, str, str]:
                    rec_i, tres_i, _, rid_i = item
                    if tres_i.instant_utc is not None:
                        ts_num = tres_i.instant_utc.timestamp()
                    elif tres_i.business_date is not None:
                        ts_num = datetime(
                            tres_i.business_date.year,
                            tres_i.business_date.month,
                            tres_i.business_date.day,
                            tzinfo=timezone.utc,
                        ).timestamp()
                    else:
                        ts_num = 0.0
                    return (ts_num, rid_i, str(rec_i.get(eb_tcol_raw) or ""))

                def _row_sort_key(item: tuple[dict[str, Any], _EventTimeResolution]) -> tuple[float, str, str]:
                    rec_i, tres_i = item
                    if tres_i.instant_utc is not None:
                        ts_num = tres_i.instant_utc.timestamp()
                    elif tres_i.business_date is not None:
                        ts_num = datetime(
                            tres_i.business_date.year,
                            tres_i.business_date.month,
                            tres_i.business_date.day,
                            tzinfo=timezone.utc,
                        ).timestamp()
                    else:
                        ts_num = 0.0
                    rid_s = str(rec_i.get(rec_id_col) or "") if rec_id_col else ""
                    return (ts_num, rid_s, str(rec_i.get(eb_tcol_raw) or ""))

                win_label = (
                    f"{win_spec['end_period']}（严格当期，lag=0）"
                    if win_spec["lag_periods"] == 0
                    else f"{win_spec['start_period']} ~ {win_spec['end_period']}（当期及前 {win_spec['lag_periods']} 期）"
                )

                async def _build_verified_sample_rows(ev_type_arg: str) -> tuple[str, list[dict[str, Any]]]:
                    grp_sorted = sorted(ev_anom_groups.get(ev_type_arg, []), key=_group_sort_key, reverse=True)
                    top_ts_vals = [g[0].get(eb_tcol_raw) for g in grp_sorted[:10] if g[0].get(eb_tcol_raw) is not None]
                    s_alias, s_cols, s_raw_rows, _ = await _fetch_event_sample_rows(
                        ctx,
                        datasource=eb_ds,
                        table_quoted=eb_tbl,
                        sample_cols=sample_cols,
                        anom_pred=anom_pred,
                        eb_kcol_quoted=eb_kcol,
                        eb_tcol_quoted=eb_tcol,
                        ev_type=ev_type_arg,
                        raw_ts_candidates=top_ts_vals,
                        extra_f=extra_f,
                        rec_id_col=rec_id_col,
                        track_ref=_track_ref,
                        limit_n=5,
                    )
                    eff_s_alias = s_alias or q_ev_alias
                    verified_pairs: list[tuple[dict[str, Any], _EventTimeResolution]] = []
                    seen_s_rids: set[str] = set()
                    for raw_r in s_raw_rows:
                        rec_d = dict(zip(s_cols, raw_r))
                        rec_low_s = {str(k).lower(): v for k, v in rec_d.items()}
                        rsig = tuple(
                            str(rec_low_s.get(c.lower(), "") if rec_low_s.get(c.lower()) is not None else "").strip()
                            for c in tuple_cols_order
                        )
                        if rsig not in anom_sig_to_idx:
                            continue
                        tr_s = _resolve_event_timestamp(
                            rec_low_s.get(eb_tcol_raw.lower()),
                            grain=eff_grain,
                            timezone_name=win_spec["timezone"],
                            stored_timezone=eff_stored_tz,
                            business_day_cutoff_hour=eff_cutoff_h,
                            timestamp_kind=eff_ts_kind,
                        )
                        if not _is_event_time_in_window(tr_s, win_spec):
                            continue
                        if rec_id_col:
                            rid_s_val = str(rec_low_s.get(rec_id_col.lower()) or "").strip()
                            if rid_s_val:
                                if rid_s_val in seen_s_rids:
                                    continue
                                seen_s_rids.add(rid_s_val)
                        verified_pairs.append((rec_d, tr_s))

                    verified_pairs.sort(key=_row_sort_key, reverse=True)
                    out_samples: list[dict[str, Any]] = []
                    if verified_pairs:
                        for r_idx, (rec_d, tr_s) in enumerate(verified_pairs[:5]):
                            row_obj_scope: dict[str, str] = {}
                            for sk, ev_scol in resolved_scope_col_map.items():
                                if rec_d.get(ev_scol) is not None and str(rec_d.get(ev_scol)).strip():
                                    row_obj_scope[sk] = str(rec_d[ev_scol]).strip()
                            if rec_d.get(eb_ecol_raw) is not None and str(rec_d.get(eb_ecol_raw)).strip():
                                row_obj_scope[cur_ent_dim_k] = str(rec_d[eb_ecol_raw]).strip()
                            elif anom_canon_scopes:
                                row_obj_scope = dict(anom_canon_scopes[0])
                            raw_ts_val = rec_d.get(eb_tcol_raw)
                            src_rec_id = (
                                str(rec_d[rec_id_col]).strip()
                                if (rec_id_col and rec_d.get(rec_id_col) is not None and str(rec_d.get(rec_id_col)).strip())
                                else None
                            )
                            trace_degraded = src_rec_id is None
                            trace_ref = (
                                f"ref:{eff_s_alias}:row{r_idx + 1}"
                                if restricted
                                else (
                                    f"{eb_ds.name}.{eb_tbl_raw}#{src_rec_id}"
                                    if src_rec_id is not None
                                    else f"{eb_ds.name}.{eb_tbl_raw}@{eff_s_alias}:row{r_idx + 1}"
                                )
                            )
                            out_samples.append({
                                **rec_d,
                                "full_object_scope": row_obj_scope,
                                "full_object_label": _format_composite_label(row_obj_scope),
                                "business_period": tr_s.business_period,
                                "event_timestamp": str(raw_ts_val) if raw_ts_val is not None else "",
                                "local_timestamp": tr_s.local_dt.isoformat() if tr_s.local_dt is not None else tr_s.business_period,
                                "detected_timestamp_kind": tr_s.detected_kind,
                                "applied_tz_basis": tr_s.applied_tz_basis,
                                "timezone": win_spec["timezone"],
                                "source_record_id": src_rec_id,
                                "trace_ref": trace_ref,
                                "trace_degraded": trace_degraded,
                                "channel_key": "" if restricted else ch_key,
                                "channel_label": channel_label,
                                "event_type_column": "" if restricted else eb_kcol_raw,
                                "rule_version": win_spec["rule_version"],
                                "inclusion_reason": (
                                    f"完整对象 {_format_composite_label(row_obj_scope)} 在允许时间窗 {win_label} "
                                    f"内命中事件记录（通道：{channel_label}，时间解释：{tr_s.applied_tz_basis}，规则版本：{win_spec['rule_version']}）"
                                ),
                            })
                    else:
                        # Fallback to verified Step-1 group metadata if Step-2 detail query returned empty
                        for r_idx, (grec, tr_s, _gcnt, rep_rid_s) in enumerate(grp_sorted[:5]):
                            row_obj_scope = {}
                            for sk, ev_scol in resolved_scope_col_map.items():
                                if grec.get(ev_scol) is not None and str(grec.get(ev_scol)).strip():
                                    row_obj_scope[sk] = str(grec[ev_scol]).strip()
                            if grec.get(eb_ecol_raw) is not None and str(grec.get(eb_ecol_raw)).strip():
                                row_obj_scope[cur_ent_dim_k] = str(grec[eb_ecol_raw]).strip()
                            elif anom_canon_scopes:
                                row_obj_scope = dict(anom_canon_scopes[0])
                            src_rec_id = rep_rid_s or None
                            trace_degraded = src_rec_id is None
                            trace_ref = (
                                f"ref:{q_ev_alias}:row{r_idx + 1}"
                                if restricted
                                else (
                                    f"{eb_ds.name}.{eb_tbl_raw}#{src_rec_id}"
                                    if src_rec_id is not None
                                    else f"{eb_ds.name}.{eb_tbl_raw}@{q_ev_alias}:row{r_idx + 1}"
                                )
                            )
                            out_samples.append({
                                **grec,
                                "full_object_scope": row_obj_scope,
                                "full_object_label": _format_composite_label(row_obj_scope),
                                "business_period": tr_s.business_period,
                                "event_timestamp": str(grec.get(eb_tcol_raw) or ""),
                                "local_timestamp": tr_s.local_dt.isoformat() if tr_s.local_dt is not None else tr_s.business_period,
                                "detected_timestamp_kind": tr_s.detected_kind,
                                "applied_tz_basis": tr_s.applied_tz_basis,
                                "timezone": win_spec["timezone"],
                                "source_record_id": src_rec_id,
                                "trace_ref": trace_ref,
                                "trace_degraded": trace_degraded,
                                "channel_key": "" if restricted else ch_key,
                                "channel_label": channel_label,
                                "event_type_column": "" if restricted else eb_kcol_raw,
                                "rule_version": win_spec["rule_version"],
                            })
                    return eff_s_alias, out_samples

                all_ev_types = sorted(
                    ev_anom_entities.keys(),
                    key=lambda et: (-len(ev_anom_entities.get(et, ())), -ev_anom_row_counts.get(et, 0), et),
                )

                # If current-window scan exhausted budget, STOP statistical enrichment for this channel!
                # Preserve already-seen raw records as `partial_observed_events`, NEVER claim complete counts or "no hits"!
                if cand_truncated:
                    primary_obj_scope = dict(anom_canon_scopes[0]) if anom_canon_scopes else {}
                    primary_obj_label = _format_composite_label(primary_obj_scope)
                    trunc_cause_zh = {
                        "executor_limit": "底层查询执行器行数或字节上限",
                        "sql_probe_budget": "单通道有界分页预算",
                        "unpaginatable_cursor": "无法可靠推进分页游标",
                        "query_error": "分页查询执行异常",
                    }.get(str(cand_scan["truncated_by"]), "查询上限")
                    event_completeness_issues.append({
                        "code": "current_event_evidence_incomplete",
                        "stage": "current_window",
                        "label": "当期事件取证未读全",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "channel_key": "" if restricted else ch_key,
                        "channel_label": channel_label,
                        "table_name": "" if restricted else eb_tbl_raw,
                        "truncated_by": cand_scan["truncated_by"],
                        "pages_fetched": cand_scan["pages_fetched"],
                        "max_pages": cand_scan["max_pages"],
                        "groups_scanned": cand_scan["groups_scanned"],
                        "rows_scanned": cand_scan["rows_represented"],
                        "window": f"{win_spec['start_period']} ~ {win_spec['end_period']}",
                        "reason": (
                            f"当期事件窗口（{win_spec['start_period']} ~ {win_spec['end_period']}，通道：{channel_label}）"
                            f"因触发{trunc_cause_zh}在 {cand_scan['pages_fetched']} 页 / {cand_scan['groups_scanned']} 组"
                            f"（已覆盖 {cand_scan['rows_represented']} 条记录）处停止，未能读全当期事件。"
                            "系统已保留独立可信的主指标、构成因子与截断前已见原始记录，禁止以残缺结果断言「未命中」、完整计数或显著关联。"
                        ),
                        "action": (
                            "请缩小业务对象范围或增加事件筛选条件（filter_sql，过滤高频例行日志）、"
                            "缩短事件回溯窗口或拆分高频噪声通道后重新核查。"
                        ),
                    })
                    for seen_ev_type in all_ev_types[:5]:
                        s_alias, s_rows = await _build_verified_sample_rows(seen_ev_type)
                        partial_observed_events.append({
                            "hop": hop_idx,
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "channel_label": channel_label,
                            "full_object_scope": primary_obj_scope,
                            "full_object_label": primary_obj_label,
                            "event_type": seen_ev_type,
                            "coverage_status": "current_window_incomplete",
                            "observed_rows_lower_bound": ev_anom_row_counts.get(seen_ev_type, 0),
                            "event_window": dict(win_spec_public),
                            "rule_version": win_spec["rule_version"],
                            "timezone": win_spec["timezone"],
                            "stat_query_ref": q_ev_alias,
                            "sample_query_ref": s_alias,
                            "sample_rows": s_rows,
                            "completeness_note": (
                                "当期事件取证未读全，仅保留截断前已扫描到的原始记录（非完整计数，不构成显著关联定性）。"
                            ),
                        })
                    continue

                if not all_ev_types:
                    continue

                n_anom = len(anom_tuples)
                n_ctrl = len(ctrl_tuples)
                raw_ps: list[float | None] = []
                parsed_ev: list[tuple[str, int, int, int, int, float, float]] = []
                for ev_type in all_ev_types:
                    ka = min(len(ev_anom_entities.get(ev_type, ())), n_anom)
                    kc = min(len(ev_ctrl_entities.get(ev_type, ())), n_ctrl)
                    ae_cnt = ev_anom_row_counts.get(ev_type, 0)
                    tot_cnt = ae_cnt + ev_ctrl_count.get(ev_type, 0)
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
                hist_before_period = min(eff_base, win_spec["start_period"])

                # Bounded, grouped, keyset-paginated self-history scan (identical completeness contract!)
                hist_loaded = False
                hist_complete = True
                hist_scan_meta: dict[str, Any] = {}
                hist_query_alias: str | None = None
                hist_total_periods: set[str] = set()
                hist_type_periods: dict[str, set[str]] = {}

                async def _ensure_self_history_loaded() -> None:
                    nonlocal hist_loaded, hist_complete, hist_scan_meta, hist_query_alias
                    if hist_loaded:
                        return
                    hist_loaded = True
                    hb_start_d, hb_end_d = _period_date_bounds(hist_before_period, eff_grain)
                    hist_coarse = _coarse_date_range_sql(
                        eb_tcol,
                        start_d=None,
                        end_d=hb_end_d or hb_start_d,
                        dialect=eb_ds.kind,
                        include_malformed_probe=False,
                    )
                    hist_where = (
                        f"({hist_coarse}) AND ({anom_pred}) "
                        f"AND {eb_tcol} IS NOT NULL AND {eb_kcol} IS NOT NULL{extra_f}"
                    )
                    hist_scan = await _fetch_grouped_event_pages(
                        ctx,
                        datasource=eb_ds,
                        table_quoted=eb_tbl,
                        group_cols=[(eb_tcol_raw, eb_tcol), (eb_kcol_raw, eb_kcol)],
                        where_sql=hist_where,
                        rec_id_col_quoted=None,
                        page_size=eff_page_size,
                        max_pages=eff_max_pages,
                        track_ref=_track_ref,
                    )
                    hist_scan_meta = hist_scan
                    hist_complete = bool(hist_scan["complete"])
                    hist_query_alias = hist_scan["query_refs"][0] if hist_scan["query_refs"] else None
                    event_evidence_completeness.append({
                        "stage": "self_history",
                        "entity_key": cur_ekey,
                        "entity_label": cur_elabel,
                        "channel_key": "" if restricted else ch_key,
                        "channel_label": channel_label,
                        "complete": hist_complete,
                        "status": "complete" if hist_complete else "incomplete_budget_exhausted",
                        "truncated_by": hist_scan["truncated_by"],
                        "pages_fetched": hist_scan["pages_fetched"],
                        "max_pages": hist_scan["max_pages"],
                        "page_size": hist_scan["page_size"],
                        "groups_scanned": hist_scan["groups_scanned"],
                        "rows_scanned": hist_scan["rows_represented"],
                        "query_refs": list(hist_scan["query_refs"]),
                        "before_period": hist_before_period,
                    })
                    if not hist_complete:
                        h_cause_zh = {
                            "executor_limit": "底层查询执行器行数或字节上限",
                            "sql_probe_budget": "历史基线有界分页预算",
                            "unpaginatable_cursor": "无法可靠推进历史分页游标",
                            "query_error": "历史分页查询执行异常",
                        }.get(str(hist_scan["truncated_by"]), "查询上限")
                        event_completeness_issues.append({
                            "code": "history_event_evidence_incomplete",
                            "stage": "self_history",
                            "label": "历史基线取证未读全",
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "channel_label": channel_label,
                            "table_name": "" if restricted else eb_tbl_raw,
                            "truncated_by": hist_scan["truncated_by"],
                            "pages_fetched": hist_scan["pages_fetched"],
                            "max_pages": hist_scan["max_pages"],
                            "groups_scanned": hist_scan["groups_scanned"],
                            "rows_scanned": hist_scan["rows_represented"],
                            "before_period": hist_before_period,
                            "reason": (
                                f"历史基线事件（{hist_before_period} 之前，通道：{channel_label}）因触发{h_cause_zh}在 "
                                f"{hist_scan['pages_fetched']} 页 / {hist_scan['groups_scanned']} 组"
                                f"（已覆盖 {hist_scan['rows_represented']} 条记录）处停止，未能读全历史对照期。"
                                "系统已保留当期真实命中记录，禁止基于残缺历史断言「历史低频」或「突发显著关联」。"
                            ),
                            "action": (
                                "请通过事件筛选条件（filter_sql）过滤高频常规日志、拆分独立事件通道或缩小监控对象范围后重新核查。"
                            ),
                        })
                    for h_row in hist_scan["rows"]:
                        if not h_row or len(h_row) < 2:
                            continue
                        h_res = _resolve_event_timestamp(
                            h_row[0],
                            grain=eff_grain,
                            timezone_name=win_spec["timezone"],
                            stored_timezone=eff_stored_tz,
                            business_day_cutoff_hour=eff_cutoff_h,
                            timestamp_kind=eff_ts_kind,
                        )
                        if h_res.status != "ok" or not h_res.business_period:
                            continue
                        if h_res.business_period < hist_before_period:
                            hist_total_periods.add(h_res.business_period)
                            h_type = str(h_row[1] or "").strip()
                            if h_type:
                                hist_type_periods.setdefault(h_type, set()).add(h_res.business_period)

                for (ev_type, ka, kc, ae_cnt, tot_cnt, pa, pc), p_raw, p_adj in zip(parsed_ev, raw_ps, adj_ps):
                    if ka == 0:
                        continue
                    lift, lift_status, lift_note = _compute_enrichment_lift(
                        ka=ka, n_anom=n_anom, kc=kc, n_ctrl=n_ctrl
                    )
                    is_enriched = False
                    history_incomplete_blocked = False
                    prune_reason = ""
                    differ_ref: str | None = None
                    self_history_basis: dict[str, Any] | None = None

                    if n_anom >= 2 and n_ctrl >= 2:
                        is_enriched = (pa > pc) and (p_adj is not None and float(p_adj) < alpha)
                        if not is_enriched:
                            p_disp = f"{float(p_adj):.4f}" if p_adj is not None else "N/A"
                            prune_reason = (
                                f"正常对照组命中率 {pc * 100:.1f}%（{kc}/{n_ctrl}）与异动组 {pa * 100:.1f}%（{ka}/{n_anom}）"
                                f"无统计显著差异（Holm 校正 p={p_disp} >= {alpha}），判定为全局背景噪声并剪除"
                            )
                    elif n_anom == 1:
                        spatial_ok = (ka == 1) and (n_ctrl == 0 or pc <= 0.15)
                        temporal_ok = False
                        hist_rate: float | None = None
                        if spatial_ok:
                            await _ensure_self_history_loaded()
                            if not hist_complete:
                                # History baseline truncated: NEVER claim low historical rate or burst enrichment!
                                # Preserve current-day real record cleanly in `partial_observed_events`.
                                history_incomplete_blocked = True
                                is_enriched = False
                            else:
                                hp = len(hist_type_periods.get(ev_type, ()))
                                tp = len(hist_total_periods)
                                if tp > 0:
                                    hist_rate = hp / tp
                                    temporal_ok = hist_rate <= 0.20
                                    self_history_basis = {
                                        "entity_value": anom_tuples[0][eb_ecol_raw],
                                        "full_object_scope": dict(anom_canon_scopes[0]),
                                        "full_object_label": _format_composite_label(anom_canon_scopes[0]),
                                        "before_period": hist_before_period,
                                        "hit_periods": hp,
                                        "total_periods": tp,
                                        "hist_rate": round(hist_rate, 4),
                                        "history_status": "verified_baseline",
                                        "rarity_verifiable": True,
                                        "query_ref": hist_query_alias,
                                        "summary": (
                                            f"自身历史对照（{_format_composite_label(anom_canon_scopes[0])} 在 {hist_before_period} 之前 "
                                            f"{tp} 个历史期中出现 {hp} 期，历史发生率 {hist_rate * 100:.1f}%）"
                                        ),
                                    }
                                else:
                                    # Zero historical periods (verified complete scan): keep current-day real record,
                                    # NEVER fabricate 0/0 -> 0.0% historical frequency!
                                    hist_rate = None
                                    temporal_ok = True
                                    self_history_basis = {
                                        "entity_value": anom_tuples[0][eb_ecol_raw],
                                        "full_object_scope": dict(anom_canon_scopes[0]),
                                        "full_object_label": _format_composite_label(anom_canon_scopes[0]),
                                        "before_period": hist_before_period,
                                        "hit_periods": 0,
                                        "total_periods": 0,
                                        "hist_rate": None,
                                        "history_status": "no_history_baseline",
                                        "rarity_verifiable": False,
                                        "query_ref": hist_query_alias,
                                        "summary": (
                                            f"自身历史基线（{_format_composite_label(anom_canon_scopes[0])} 在 {hist_before_period} 之前"
                                            "无可用历史事件记录，无法估计历史发生率或判断是否为罕见突发；已保留当期真实命中记录，待现场核实）"
                                        ),
                                    }
                        if not history_incomplete_blocked:
                            is_enriched = spatial_ok and temporal_ok
                            if not is_enriched:
                                if not spatial_ok:
                                    prune_reason = (
                                        f"对照组同样高频出现（{kc}/{n_ctrl}，{pc * 100:.1f}%），缺乏空间排他特异度，判定为全局背景事件并剪除"
                                    )
                                elif hist_rate is not None:
                                    prune_reason = (
                                        f"该对象在历史常规期出现率达 {hist_rate * 100:.1f}%（{len(hist_type_periods.get(ev_type, ()))}/{len(hist_total_periods)} 期），属常态例行事件而非本期突发异动，已剪除"
                                    )
                    else:
                        is_enriched = pa >= 0.5

                    if history_incomplete_blocked:
                        primary_obj_scope = dict(anom_canon_scopes[0]) if anom_canon_scopes else {}
                        primary_obj_label = _format_composite_label(primary_obj_scope)
                        s_alias, s_rows = await _build_verified_sample_rows(ev_type)
                        partial_observed_events.append({
                            "hop": hop_idx,
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "channel_label": channel_label,
                            "full_object_scope": primary_obj_scope,
                            "full_object_label": primary_obj_label,
                            "event_type": ev_type,
                            "coverage_status": "history_baseline_incomplete",
                            "anom_event_rows": ae_cnt,
                            "event_window": dict(win_spec_public),
                            "rule_version": win_spec["rule_version"],
                            "timezone": win_spec["timezone"],
                            "stat_query_ref": q_ev_alias,
                            "sample_query_ref": s_alias,
                            "history_query_ref": hist_query_alias,
                            "sample_rows": s_rows,
                            "completeness_note": (
                                f"当期允许窗口内完整命中 {ae_cnt} 条记录，但历史基线期事件在预算内未读全，"
                                "无法判断历史发生率或是否为罕见突发；已保留当期原始记录供现场核查。"
                            ),
                        })
                        continue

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
                        sample_q_alias, sample_records = await _build_verified_sample_rows(ev_type)
                        primary_obj_scope = dict(anom_canon_scopes[0]) if anom_canon_scopes else {}
                        primary_obj_label = _format_composite_label(primary_obj_scope)
                        basis_note = (
                            self_history_basis["summary"]
                            if self_history_basis
                            else f"对照组富集校验通过（{lift_note}）"
                        )
                        enriched_events.append({
                            "hop": hop_idx,
                            "hop_path": list(cur_path),
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "channel_label": channel_label,
                            "event_type_column": "" if restricted else eb_kcol_raw,
                            "full_object_scope": primary_obj_scope,
                            "full_object_label": primary_obj_label,
                            "anomalous_scopes": list(anom_canon_scopes[:10]),
                            "datasource": "" if restricted else eb_ds.name,
                            "table_name": "" if restricted else eb_tbl_raw,
                            "event_binding_name": str(eff_eb.get("name") or (cur_elabel if restricted else eb_tbl_raw)),
                            "binding_status": str(eff_eb.get("status") or "confirmed"),
                            "event_type": ev_type,
                            "event_window": dict(win_spec_public),
                            "rule_version": win_spec["rule_version"],
                            "rule_source": win_spec["rule_source"],
                            "require_onsite_confirmation": win_spec["require_onsite_confirmation"],
                            "timezone": win_spec["timezone"],
                            "inclusion_reason": (
                                f"对象「{primary_obj_label}」在允许取证窗口 {win_label} 内命中 {ae_cnt} 条记录"
                                f"（通道：{channel_label}），且{basis_note}"
                            ),
                            "trace_degraded": all(r.get("trace_degraded", True) for r in sample_records) if sample_records else True,
                            "anom_hit_entities": ka,
                            "anom_cohort_size": n_anom,
                            "anom_rate": round(pa, 4),
                            "ctrl_hit_entities": kc,
                            "ctrl_cohort_size": n_ctrl,
                            "ctrl_rate": round(pc, 4) if n_ctrl > 0 else None,
                            "lift": lift,
                            "lift_status": lift_status,
                            "lift_note": lift_note,
                            "self_history_basis": self_history_basis,
                            "anom_event_rows": ae_cnt,
                            "total_event_rows": tot_cnt,
                            "p_raw": round(float(p_raw), 6) if p_raw is not None else None,
                            "p_adj": round(float(p_adj), 6) if p_adj is not None else None,
                            "stat_query_ref": q_ev_alias,
                            "sample_query_ref": sample_q_alias,
                            "differ_analysis_ref": differ_ref,
                            "sample_rows": sample_records,
                        })
                    else:
                        pruned_background_events.append({
                            "hop": hop_idx,
                            "entity_key": cur_ekey,
                            "entity_label": cur_elabel,
                            "channel_key": "" if restricted else ch_key,
                            "channel_label": channel_label,
                            "datasource": "" if restricted else eb_ds.name,
                            "table_name": "" if restricted else eb_tbl_raw,
                            "event_type": ev_type,
                            "event_window": dict(win_spec_public),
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

            # 3C. 沿已确认的对象拓扑边跳往下一层实体（保持复合父级作用域隔离，防止跨组织桥接污染）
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

                b_tbl_raw = str(rel["join_table"])
                b_valid_cols = _table_columns_from_cache(bridge_ds, b_tbl_raw)
                rel_scope_cfg = {
                    str(k).lower(): str(v)
                    for k, v in (rel.get("scope_columns") or {}).items()
                    if str(k).strip() and str(v).strip()
                }
                b_scope_col_map: dict[str, str] = {}
                for sk in locked_parent_scope.keys():
                    mapped_b = rel_scope_cfg.get(sk.lower()) or b_valid_cols.get(sk.lower()) or b_valid_cols.get(dim_key_to_col.get(sk, sk).lower())
                    if mapped_b and (not b_valid_cols or mapped_b.lower() in b_valid_cols):
                        b_scope_col_map[sk] = b_valid_cols.get(mapped_b.lower(), mapped_b)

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

                b_tbl = _q_ident(b_tbl_raw, bridge_ds.kind)
                f_col = _q_ident(str(rel["from_column"]), bridge_ds.kind)
                t_col = _q_ident(str(rel["to_column"]), bridge_ds.kind)
                anom_lits = ", ".join(_sql_lit(v, bridge_ds.kind) for v in b_anom)
                union_vals = list(dict.fromkeys([*b_anom, *b_ctrl]))
                union_lits = ", ".join(_sql_lit(v, bridge_ds.kind) for v in union_vals)
                rel_filter = f" AND ({rel['filter_sql']})" if str(rel.get("filter_sql") or "").strip() else ""
                for sk, b_scol in b_scope_col_map.items():
                    if sk in locked_parent_scope:
                        rel_filter += f" AND {_q_ident(b_scol, bridge_ds.kind)} = {_sql_lit(locked_parent_scope[sk], bridge_ds.kind)}"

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
                    "bridge_datasource": "" if restricted else bridge_ds.name,
                    "bridge_table": "" if restricted else b_tbl_raw,
                    "query_ref": q_hop_alias,
                    "mapped_anomalous_entities": next_anom,
                    "mapped_control_count": len(next_ctrl),
                })
                next_parent_ctx = {k: v for k, v in locked_parent_scope.items() if k in b_scope_col_map}
                queue.append((
                    hop_idx + 1,
                    next_ekey,
                    next_ekey,
                    next_anom,
                    next_ctrl,
                    [{**next_parent_ctx, next_ekey: v} for v in next_anom],
                    [{**next_parent_ctx, next_ekey: v} for v in next_ctrl],
                    bridge_ds.name,
                    next_path,
                ))

    l3_stage: dict[str, Any] = {
        "performed": bool(entity_key and anomalous_cohort),
        "max_hops": eff_max_hops,
        "hops_traversed": hops_traversed,
        "cochange_drivers": cochange_drivers,
        "enriched_events": enriched_events,
        "pruned_background_events": pruned_background_events,
        "unverifiable_event_bindings": unverifiable_event_bindings,
        "unconfirmed_event_rule_bindings": unconfirmed_event_rule_bindings,
        "event_windows_checked": event_windows_checked,
        "event_time_issues": event_time_issues,
        "event_evidence_completeness": event_evidence_completeness,
        "event_completeness_issues": event_completeness_issues,
        "partial_observed_events": partial_observed_events,
        "frozen_policy_issues": frozen_policy_issues,
        "applied_event_policy": applied_event_policy,
        "frozen_policy_mode": frozen_policy_mode,
    }

    verdict_final = (
        "attributed"
        if (enriched_events or any(d.get("cochanged") for d in cochange_drivers))
        else ("localized_with_incomplete_events" if event_completeness_issues else "localized_without_events")
    )
    if on_stage:
        on_stage("seal")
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
        scope_filters=shown_filters,
        scope_label=scope_label,
        data_quality_warnings=data_quality_warnings,
        unauthorized_source_count=ont.unauthorized_source_count + extra_unauthorized_sources,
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
    unauthorized_source_count: int = 0,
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
        "unauthorized_source_count": int(unauthorized_source_count),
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
            if ev.get("ctrl_cohort_size", 0) and ev.get("ctrl_cohort_size") > 0:
                ctrl_pct = f"`{float(ev.get('ctrl_rate') or 0.0) * 100:.1f}%`"
                ctrl_txt = f"vs 对照组 `{ev['ctrl_hit_entities']}/{ev['ctrl_cohort_size']}`（{ctrl_pct}）"
            else:
                ctrl_txt = "无有效对照组（0/0）"
            lift_disp = ev.get("lift_note") or (f"富集倍数 `{ev['lift']}x`" if ev.get("lift") is not None else "无法计算富集倍数")
            hist_basis = ev.get("self_history_basis")
            hist_txt = f"；{hist_basis['summary']}" if isinstance(hist_basis, Mapping) and hist_basis.get("summary") else ""
            lines.append(
                f"   - **有记录支持异常事件** `{ev['event_type']}`（第 `{ev['hop']}` 跳 `{ev['datasource']}.{ev['table_name']}`，"
                f"`【证据 {ev['stat_query_ref']}】`{d_ref}{s_ref}）：异动组命中 `{ev['anom_hit_entities']}/{ev['anom_cohort_size']}` "
                f"（`{float(ev['anom_rate']) * 100:.1f}%`），{ctrl_txt}，{lift_disp}{hist_txt}{p_txt}。"
            )
        for pev in l3.get("pruned_background_events") or []:
            lines.append(
                f"   - **已剪除背景噪声事件** `{pev['event_type']}`（`【证据 {pev['stat_query_ref']}】`）：{pev['reason']}（严禁将其表述为异动根因）。"
            )
        for ci in l3.get("event_completeness_issues") or []:
            lines.append(
                f"   - **[{ci.get('label') or '事件取证未读全'}]** {ci.get('reason') or ''}"
            )
        for po in l3.get("partial_observed_events") or []:
            sr0 = (po.get("sample_rows") or [{}])[0] if po.get("sample_rows") else {}
            rid_t = f"，样本记录 `{sr0['source_record_id']}`" if sr0.get("source_record_id") else ""
            lines.append(
                f"   - **已见原始记录（取证未读全，未作显著定性）** `{po['event_type']}`"
                f"（`【证据 {po.get('sample_query_ref') or po.get('stat_query_ref')}】`{rid_t}）：{po.get('completeness_note') or ''}"
            )

    lines.append(f"\n*{tree.get('epistemic_notice')}*")
    return "\n".join(lines)


def focal_label(l1: Mapping[str, Any]) -> str:
    return f"`{l1.get('focal_metric_name') or l1.get('focal_metric_key')}`"
