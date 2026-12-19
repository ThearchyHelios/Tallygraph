"""13m. `decision.composer` — 问题驱动（Problem-First）与数据驱动（Data-First）决策自动建模起草器。

打破「必须先选固定制造业模板再手填表单」的交互局限：
1. **从业务问题入手（Problem-First）**：输入任意行业自然语言问题，自动检索工作区匹配的受管语义指标（`SemanticMetric`）
   与标准业务实体（`CanonicalEntity`），识别并匹配最合适的垂直或跨行业通用求解器，生成可编辑的候选方案、确定性公式、
   硬约束、概率分布与 `fact_bindings`；
2. **从数据/口径/问数入手（Data-First）**：指定数据源物理表、受管语义指标或问数轮次 `turn_id`，通过只读守卫、
   遮罩脱敏与数据目录防错检查拉取真实历史样本，确定性计算均值/中位数/标准差/变异系数（CV）与 P10–P90 分布，
   自动拟合不确定性分布参数并直接长出可执行、支持十万级仿真的决策草案。
"""
from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import quote

from agentlab_harness.decision.schema import utc_iso


def _safe_float(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    try:
        f = float(str(v).strip())
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _numeric_stats(values: list[float]) -> dict[str, Any]:
    clean = sorted(v for v in values if math.isfinite(v))
    if not clean:
        return {}
    n = len(clean)
    mean = sum(clean) / n
    var = sum((x - mean) ** 2 for x in clean) / max(1, n - 1) if n > 1 else 0.0
    std = math.sqrt(max(0.0, var))
    cv = (std / abs(mean)) if abs(mean) > 1e-9 else 0.0

    def _q(p: float) -> float:
        pos = max(0.0, min(1.0, p)) * (n - 1)
        lo = int(math.floor(pos))
        hi = min(n - 1, lo + 1)
        frac = pos - lo
        return clean[lo] * (1.0 - frac) + clean[hi] * frac

    return {
        "count": n,
        "sum": round(sum(clean), 4),
        "mean": round(mean, 4),
        "median": round(_q(0.5), 4),
        "std": round(std, 4),
        "cv": round(min(1.5, cv), 4),
        "min": round(clean[0], 4),
        "p10": round(_q(0.1), 4),
        "p90": round(_q(0.9), 4),
        "max": round(clean[-1], 4),
    }


def _classify_problem_archetype(problem: str) -> str:
    """将任意自然语言决策问题路由至最匹配的跨行业或垂直决策原型。"""
    q = str(problem or "").strip().lower()
    if any(k in q for k in ("急单", "产线", "加班工时", "bom", "插单", "排产")):
        return "mfg_rush_order"
    if any(k in q for k in ("呆滞", "库龄", "清仓", "报废", "积压库存")):
        return "inv_slow_moving"
    if any(k in q for k in ("供货商", "供应商", "采购份额", "账期", "双源")):
        return "proc_supplier_alloc"
    if any(k in q for k in ("预算分配", "渠道分配", "投放分配", "广告预算", "资源分配", "配额分配", "人力分配", "营销预算")):
        return "universal_allocation"
    if any(k in q for k in ("saas", "订阅", "续费", "年付", "会员", "套餐", "提价", "涨价", "打折", "折扣", "促销", "定价")):
        return "pricing_retention"
    if any(k in q for k in ("扩招", "招聘", "客服", "班次", "坐席", "sla", "容量", "服务器", "算力", "扩容")):
        return "capacity_sla"
    return "universal_general"


def _build_pricing_retention_draft(
    problem: str,
    *,
    base_revenue: float,
    base_cost: float,
    empirical_std_pct: float,
) -> dict[str, Any]:
    """跨行业通用定价 / 续费折扣 / 套餐提价情景草案（SaaS、电商、零售、B2B 服务通用）。"""
    rev = max(10000.0, base_revenue)
    cost = max(0.0, min(rev * 0.85, base_cost))
    demand_std = max(0.06, min(0.30, empirical_std_pct))
    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "pricing_retention",
        "archetype_label": "跨行业定价、折扣与客户留存权衡",
        "trigger_event": problem or "评估价格/折扣策略调整对收入、客户留存与净利的综合影响",
        "facts": {
            "base_revenue": round(rev, 2),
            "base_cost": round(cost, 2),
            "options_spec": [
                {
                    "option_id": "OPT-1",
                    "summary": "激进让利换增长（降价/年付折扣 15%，全力拉动转化与续费）",
                    "is_baseline": False,
                    "params": {"price_change_pct": -0.15, "volume_uplift_pct": 0.24, "churn_delta_pct": -0.03, "campaign_cost_cny": round(rev * 0.03, 2)},
                    "trade_offs": ["短期现金回款与客户规模增长最快，但单位毛利率明显稀释"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": "分层精细化定价（核心高价值客群稳价/微调 + 续费阶梯优惠 6%）",
                    "is_baseline": False,
                    "params": {"price_change_pct": -0.06, "volume_uplift_pct": 0.12, "churn_delta_pct": -0.02, "campaign_cost_cny": round(rev * 0.015, 2)},
                    "trade_offs": ["兼顾净利水平与留存改善，抗需求波动能力最强"],
                },
                {
                    "option_id": "OPT-3",
                    "summary": "定向提价升级（套餐提价 8%，同步增加高阶权益）",
                    "is_baseline": False,
                    "params": {"price_change_pct": 0.08, "volume_uplift_pct": -0.02, "churn_delta_pct": 0.04, "campaign_cost_cny": round(rev * 0.02, 2)},
                    "trade_offs": ["单客毛利最高，但若弹性超预期可能引发老客流失"],
                },
                {
                    "option_id": "OPT-4",
                    "summary": "维持现行定价体系不变（基线方案）",
                    "is_baseline": True,
                    "params": {"price_change_pct": 0.0, "volume_uplift_pct": 0.0, "churn_delta_pct": 0.0, "campaign_cost_cny": 0.0},
                    "trade_offs": ["零客群摩擦与执行成本，但未释放增长与提效空间"],
                },
            ],
            "metric_formulas": {
                "projected_revenue_cny": "base_revenue * (1 + price_change_pct) * max(0.2, 1 + volume_uplift_pct * (1 + demand_shock) - churn_delta_pct * (1 + risk_shock))",
                "net_value_cny": "projected_revenue_cny - base_cost * max(0.3, 1 + volume_uplift_pct * 0.55) * (1 + cost_shock) - campaign_cost_cny",
                "margin_rate": "net_value_cny / max(1, projected_revenue_cny)",
                "cash_outflow_cny": "campaign_cost_cny",
            },
        },
        "objectives": [
            {"name": "net_value_cny", "direction": "maximize", "weight": 0.65},
            {"name": "margin_rate", "direction": "maximize", "weight": 0.35},
        ],
        "hard_constraints": [
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        "policy_overrides": {
            "min_margin_rate": 0.15,
            "max_investment_cny": round(max(100000.0, rev * 0.10), 2),
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": "价格弹性/需求响应波动", "kind": "normal", "mean": 0.0, "std": round(demand_std, 4), "low": -0.5, "high": 0.5, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "交付与履约成本波动", "kind": "triangular", "mean": 0.02, "std": 0.05, "low": -0.08, "mode": 0.01, "high": 0.18, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "客户流失敏感度波动", "kind": "normal", "mean": 0.0, "std": 0.25, "low": -0.5, "high": 1.0, "apply_mode": "absolute"},
        ],
    }


def _build_capacity_sla_draft(
    problem: str,
    *,
    base_revenue: float,
    base_cost: float,
    empirical_std_pct: float,
) -> dict[str, Any]:
    """跨行业服务容量 / 人力扩编 / 算力扩容与 SLA 违约风险权衡草案。"""
    rev = max(10000.0, base_revenue)
    cost = max(0.0, min(rev * 0.85, base_cost))
    vol_std = max(0.08, min(0.35, empirical_std_pct))
    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "capacity_sla",
        "archetype_label": "服务/人力/算力容量规划与 SLA 违约风险权衡",
        "trigger_event": problem or "评估服务容量/人力扩容方案对 SLA 违约赔付、运营成本与净收益的影响",
        "facts": {
            "base_revenue": round(rev, 2),
            "base_cost": round(cost, 2),
            "sla_penalty_base": round(rev * 0.08, 2),
            "options_spec": [
                {
                    "option_id": "OPT-1",
                    "summary": "一步到位全量扩容（+35% 固定容量，几乎消除高峰 SLA 违约）",
                    "is_baseline": False,
                    "params": {"fixed_expand_cost": round(cost * 0.16, 2), "capacity_gain": 0.35, "sla_reduction": 0.88, "revenue_capture": 0.09},
                    "trade_offs": ["服务稳定性最高，但淡季固定人力/资源闲置成本偏高"],
                },
                {
                    "option_id": "OPT-2",
                    "summary": "核心固定扩容 + 弹性外包/云伸缩（+20% 固定 + 峰值弹性兜底）",
                    "is_baseline": False,
                    "params": {"fixed_expand_cost": round(cost * 0.09, 2), "capacity_gain": 0.25, "sla_reduction": 0.72, "revenue_capture": 0.07},
                    "trade_offs": ["成本结构弹性最佳，但在极端连续峰值下存在少量溢出成本"],
                },
                {
                    "option_id": "OPT-3",
                    "summary": "维持现有容量不扩容（基线方案）",
                    "is_baseline": True,
                    "params": {"fixed_expand_cost": 0.0, "capacity_gain": 0.0, "sla_reduction": 0.0, "revenue_capture": 0.0},
                    "trade_offs": ["零新增固定投入，但需求高峰期面临 SLA 违约赔付与客诉流失"],
                },
            ],
            "metric_formulas": {
                "sla_loss_cny": "sla_penalty_base * max(0, 1 - sla_reduction) * max(0.2, 1 + demand_shock * 1.6 + risk_shock)",
                "net_value_cny": "base_revenue * (1 + revenue_capture * (1 + demand_shock)) - base_cost * (1 + cost_shock) - fixed_expand_cost - sla_loss_cny",
                "margin_rate": "net_value_cny / max(1, base_revenue * (1 + revenue_capture * (1 + demand_shock)))",
                "cash_outflow_cny": "fixed_expand_cost",
            },
        },
        "objectives": [
            {"name": "net_value_cny", "direction": "maximize", "weight": 0.6},
            {"name": "sla_loss_cny", "direction": "minimize", "weight": 0.4},
        ],
        "hard_constraints": [
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        "policy_overrides": {
            "min_margin_rate": 0.12,
            "max_investment_cny": round(max(100000.0, cost * 0.25), 2),
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": "业务峰值流量/工单波动", "kind": "lognormal", "mean": 0.0, "std": round(vol_std, 4), "low": -0.35, "high": 0.80, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "单位人力/资源费率波动", "kind": "normal", "mean": 0.02, "std": 0.05, "low": -0.10, "high": 0.25, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "SLA 违约触发放大系数", "kind": "triangular", "mean": 0.05, "std": 0.15, "low": -0.20, "mode": 0.0, "high": 0.60, "apply_mode": "absolute"},
        ],
    }


def _build_general_universal_draft(
    problem: str,
    *,
    base_revenue: float,
    base_cost: float,
    empirical_std_pct: float,
) -> dict[str, Any]:
    rev = max(10000.0, base_revenue)
    cost = max(0.0, min(rev * 0.85, base_cost))
    inv = round(rev * 0.09, 2)
    std_v = max(0.06, min(0.30, empirical_std_pct))
    return {
        "method_id": "universal-scenario-decision@1.0.0",
        "decision_domain": "general.scenario_decision",
        "archetype": "universal_general",
        "archetype_label": "跨行业多目标行动方案与风险分布推演",
        "trigger_event": problem or "针对当前业务基准与目标约束对比候选行动方案",
        "facts": {
            "base_revenue": round(rev, 2),
            "base_cost": round(cost, 2),
            "investment_cny": inv,
            "expected_uplift_pct": 0.16,
            "churn_risk_pct": 0.03,
            "cost_delta_pct": 0.04,
        },
        "objectives": [
            {"name": "net_value_cny", "direction": "maximize", "weight": 0.65},
            {"name": "margin_rate", "direction": "maximize", "weight": 0.35},
        ],
        "hard_constraints": [
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        "policy_overrides": {
            "min_margin_rate": 0.12,
            "max_investment_cny": round(max(200000.0, rev * 0.20), 2),
        },
        "stress_distributions": [
            {"variable": "demand_shock", "label": "业务需求/收入波动（实测拟合或基准假设）", "kind": "normal", "mean": 0.0, "std": round(std_v, 4), "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
            {"variable": "cost_shock", "label": "执行与运营成本波动", "kind": "triangular", "mean": 0.03, "std": 0.07, "low": -0.10, "mode": 0.02, "high": 0.25, "apply_mode": "absolute"},
            {"variable": "risk_shock", "label": "执行偏差/客户流失波动", "kind": "normal", "mean": 0.0, "std": 0.18, "low": -0.40, "high": 0.80, "apply_mode": "absolute"},
        ],
    }


async def draft_decision_from_problem_or_data(
    *,
    mode: str = "problem",
    problem: str = "",
    datasource: str | None = None,
    table: str | None = None,
    metric_keys: list[str] | None = None,
    entity_keys: list[str] | None = None,
    turn_id: str | None = None,
    mc_trials: int = 100_000,
) -> dict[str, Any]:
    """从自然语言业务问题、数据源表、受管语义口径或问数轮次自动起草结构化可执行决策请求。"""
    as_of = utc_iso()
    clean_problem = str(problem or "").strip()
    eff_trials = max(100, min(500_000, int(mc_trials or 100_000)))

    discovered_metrics: list[dict[str, Any]] = []
    discovered_entities: list[dict[str, Any]] = []
    data_profile: dict[str, Any] = {}
    context_refs: list[str] = []
    fact_bindings: dict[str, str] = {}
    notes: list[str] = []
    empirical_scale: float | None = None
    empirical_cv: float | None = None

    # 1. 连接主平台资产库（严格遵循权限隔离；独立包模式下自动跳过）
    try:
        from sqlalchemy import select
        from app.api import deps
        from app.data.engine import QueryLimits, masked_columns, run_query
        from app.data.entities import list_entities
        from app.data.guard import check as check_sql_guard
        from app.data.semantic_metrics import authorized_metric_source_ids, compile_metric_sql, get_metric, list_metrics
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        principal = deps.current_principal()
        is_restr = deps.restricted()

        async with SessionLocal() as db:
            allowed_sids = await authorized_metric_source_ids(db, principal) if is_restr else None

            # 1a. 若从问数轮次进入（turn_id），直接提取该轮真实查询快照和命中口径
            if turn_id:
                try:
                    from app.api.conversations import ensure_conversation_access
                    from app.chat.turn_attribution import _collect_turn_query_evidence, _resolve_candidate_metric_for_turn
                    from app.db.models import Turn

                    turn_row = await db.get(Turn, turn_id)
                    if turn_row is not None:
                        await ensure_conversation_access(db, turn_row.conversation_id)
                        if not clean_problem and getattr(turn_row, "question", None):
                            clean_problem = str(turn_row.question)
                        ev_cat, snaps = await _collect_turn_query_evidence(db, turn=turn_row)
                        turn_col_stats: dict[str, dict[str, Any]] = {}
                        for alias, snap in snaps[:4]:
                            cols = list(snap.get("columns") or [])
                            rows = list(snap.get("rows") or [])
                            for ci, cname in enumerate(cols):
                                vals = [v for r in rows if ci < len(r) and (v := _safe_float(r[ci])) is not None]
                                if vals:
                                    st = _numeric_stats(vals)
                                    if st:
                                        turn_col_stats[f"{alias}.{cname}"] = st
                                        if empirical_scale is None and st["sum"] > 0:
                                            empirical_scale = float(st["sum"])
                                        if empirical_cv is None and st["count"] >= 3 and st["cv"] > 0:
                                            empirical_cv = float(st["cv"])
                        data_profile["from_turn"] = {
                            "turn_id": turn_id,
                            "question": getattr(turn_row, "question", ""),
                            "query_count": len(ev_cat),
                            "numeric_columns": turn_col_stats,
                        }
                        if snaps:
                            notes.append(f"已从问数轮次提取 {len(snaps)} 份真实查询快照的统计分布作为决策输入基线。")
                        matched_m = await _resolve_candidate_metric_for_turn(db, turn=turn_row)
                        if matched_m is not None and (allowed_sids is None or matched_m.source_id in allowed_sids):
                            metric_keys = list(dict.fromkeys([*(metric_keys or []), matched_m.key]))
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"读取问数轮次快照时跳过受限项：{exc}")

            # 1b. 拉取并剖析指定或自动匹配的受管语义指标（口径）
            try:
                all_metrics = await list_metrics(db, status="enabled")
            except Exception:  # noqa: BLE001
                all_metrics = []
            if allowed_sids is not None:
                all_metrics = [m for m in all_metrics if m.source_id in allowed_sids]

            target_m_keys = list(metric_keys or [])
            if not target_m_keys and clean_problem:
                q_low = clean_problem.lower()
                for m in all_metrics:
                    tokens = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
                    if any(t and len(t) >= 2 and t in q_low for t in tokens):
                        target_m_keys.append(m.key)
                        if len(target_m_keys) >= 3:
                            break

            metric_stats: list[dict[str, Any]] = []
            for mk in target_m_keys[:4]:
                try:
                    m = await get_metric(db, mk)
                    if m is None or m.status != "enabled":
                        continue
                    if allowed_sids is not None and m.source_id not in allowed_sids:
                        continue
                    ds = await db.get(DataSource, m.source_id)
                    if ds is None or not ds.enabled:
                        continue
                    # 尝试按时间序列拉取最近 60 期，用真实历史波动拟合概率分布！
                    has_date = bool(getattr(m, "date_column", None))
                    compiled_sql, _ = compile_metric_sql(
                        m,
                        source=ds,
                        group_by_date=has_date,
                        limit=60 if has_date else 5,
                    )
                    safe_sql = check_sql_guard(str(compiled_sql), readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
                    qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=60), principal=principal)
                    rows = list(qres.rows or [])
                    cols = list(qres.columns or [])
                    num_vals: list[float] = []
                    if rows:
                        val_idx = len(cols) - 1 if len(cols) >= 1 else 0
                        for r in rows:
                            raw_v = r[val_idx] if isinstance(r, (list, tuple)) and val_idx < len(r) else (list(r.values())[-1] if isinstance(r, dict) and r else None)
                            fv = _safe_float(raw_v)
                            if fv is not None:
                                num_vals.append(fv)
                    st = _numeric_stats(num_vals)
                    discovered_metrics.append({"key": m.key, "name": m.name, "unit": m.unit or "", "stats": st})
                    metric_stats.append({"key": m.key, "name": m.name, "stats": st})
                    uri = f"metric://{m.key}"
                    if uri not in context_refs:
                        context_refs.append(uri)
                    if st:
                        if empirical_scale is None and st.get("sum", 0) > 0:
                            empirical_scale = float(st["sum"] if has_date and st["count"] <= 12 else st["mean"] * max(1, min(30, st["count"])))
                        if st.get("count", 0) >= 3 and st.get("cv", 0) > 0:
                            empirical_cv = float(st["cv"])
                except Exception:  # noqa: BLE001
                    continue
            if metric_stats:
                data_profile["metrics"] = metric_stats
                notes.append(f"已实时拉取 {len(metric_stats)} 项受管口径指标的历史数据用于基线与波动率拟合。")

            # 1c. 若指定了数据源 + 物理表（Data-First），抽样统计数值列与数据目录说明
            if datasource and table:
                ds = (
                    await db.execute(select(DataSource).where((DataSource.name == datasource) | (DataSource.id == datasource)))
                ).scalar_one_or_none()
                if ds is not None and ds.enabled and (allowed_sids is None or ds.id in allowed_sids):
                    from app.data import catalog as data_catalog

                    schema_tables = ((ds.schema_cache or {}).get("tables") or {}) if isinstance(ds.schema_cache, dict) else {}
                    if table in schema_tables or re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table):
                        safe_tbl = table if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table) else None
                        if safe_tbl:
                            sample_sql = f"SELECT * FROM {safe_tbl} LIMIT 300"
                            safe_sql = check_sql_guard(sample_sql, readonly=True, source_name=ds.name, dialect=ds.kind or "sqlite")
                            qres = await run_query(ds, safe_sql, limits=QueryLimits(max_rows=300), principal=principal)
                            cols = list(qres.columns or [])
                            rows = list(qres.rows or [])
                            masks = {c.lower() for c in masked_columns(ds.options)}
                            col_stats: dict[str, dict[str, Any]] = {}
                            for ci, cname in enumerate(cols):
                                if str(cname).lower() in masks:
                                    continue
                                vals = [
                                    v
                                    for r in rows
                                    if isinstance(r, (list, tuple)) and ci < len(r) and (v := _safe_float(r[ci])) is not None
                                ]
                                if len(vals) >= 2:
                                    st = _numeric_stats(vals)
                                    if st:
                                        col_stats[str(cname)] = st
                                        if empirical_scale is None and st["sum"] > 0 and not str(cname).lower().endswith(("id", "_id", "code", "year")):
                                            empirical_scale = float(st["sum"])
                                        if empirical_cv is None and st["cv"] > 0 and not str(cname).lower().endswith(("id", "_id", "code", "year")):
                                            empirical_cv = float(st["cv"])
                            cat_entry = await data_catalog.read_entry(db, ds.id, safe_tbl)
                            data_profile["table"] = {
                                "datasource": ds.name,
                                "table": safe_tbl,
                                "sampled_rows": len(rows),
                                "has_catalog": cat_entry is not None,
                                "numeric_columns": col_stats,
                            }
                            # 为最显著的业务数值列生成可实时复验的 sql:// 绑定
                            best_col = next(
                                (c for c in col_stats if not c.lower().endswith(("id", "_id", "code", "year")) and col_stats[c]["sum"] > 0),
                                None,
                            )
                            if best_col:
                                agg_sql = f"SELECT SUM({best_col}) AS base_revenue FROM {safe_tbl}"
                                fact_bindings["base_revenue"] = f"sql://{ds.name}?sql={quote(agg_sql)}"
                            notes.append(f"已从数据表 `{ds.name}.{safe_tbl}` 抽样 {len(rows)} 行并拟合真实波动参数。")

            # 1d. 匹配已确认标准业务实体（注入本体硬约束与动作模板）
            try:
                all_ents = await list_entities(db)
            except Exception:  # noqa: BLE001
                all_ents = []
            target_e_keys = set(entity_keys or [])
            if not target_e_keys and clean_problem:
                q_low = clean_problem.lower()
                for ent in all_ents:
                    if ent.key.lower() in q_low or (ent.label and ent.label.lower() in q_low):
                        target_e_keys.add(ent.key)
            for ent in all_ents:
                if ent.key in target_e_keys:
                    if allowed_sids is not None:
                        ent_sids = {
                            b.get("source_id")
                            for b in (ent.bindings or [])
                            if isinstance(b, dict) and b.get("source_id")
                        }
                        if ent_sids and not (ent_sids & allowed_sids):
                            continue
                    discovered_entities.append(
                        {
                            "key": ent.key,
                            "label": ent.label,
                            "constraint_count": len([c for c in (ent.constraint_rules or []) if isinstance(c, dict) and c.get("status") in ("confirmed", "verified")]),
                            "action_count": len([a for a in (ent.action_bindings or []) if isinstance(a, dict) and a.get("status") in ("confirmed", "verified")]),
                        }
                    )
                    uri = f"entity://{ent.key}"
                    if uri not in context_refs:
                        context_refs.append(uri)
    except ImportError:
        pass

    # 2. 按问题原型与实测数据尺度装配结构化决策草案
    archetype = _classify_problem_archetype(clean_problem)
    scale = float(empirical_scale) if (empirical_scale and empirical_scale > 100.0) else 2_000_000.0
    cv_std = float(empirical_cv) if (empirical_cv and 0.02 <= empirical_cv <= 0.60) else 0.12

    if archetype == "mfg_rush_order":
        draft_core: dict[str, Any] = {
            "method_id": "mfg-order-quote-gate@1.0.0",
            "decision_domain": "manufacturing.order_acceptance",
            "archetype": archetype,
            "archetype_label": "急单接单与报价门禁",
            "trigger_event": clean_problem or "评估紧急加单接单、分批提价或拒单方案",
            "facts": {
                "order_qty": 500,
                "target_unit_price": 420,
                "unit_bom_cost": 300,
                "line_available_hours": 42,
                "hours_per_unit": 0.12,
                "material_safety_stock": 300,
            },
            "objectives": [
                {"name": "gross_margin_rate", "direction": "maximize", "weight": 0.6},
                {"name": "on_time_delivery_rate", "direction": "maximize", "weight": 0.4},
            ],
            "hard_constraints": ["gross_margin_rate >= 0.15", "existing_vip_orders_delay_days == 0"],
            "policy_overrides": {},
            "stress_distributions": [],
        }
    elif archetype == "inv_slow_moving":
        draft_core = {
            "method_id": "inv-slow-moving-disposal@1.0.0",
            "decision_domain": "inventory.slow_moving_disposal",
            "archetype": archetype,
            "archetype_label": "呆滞库存处置与现金流释放",
            "trigger_event": clean_problem or "制定呆滞库存内部替代与清仓组合方案",
            "facts": {"sku": "SKU-SLOW", "stock_qty": 400, "unit_book_cost": 120, "salvage_unit_price": 68, "internal_substitute_qty": 160},
            "objectives": [
                {"name": "cash_recovered_cny", "direction": "maximize", "weight": 0.65},
                {"name": "writeoff_value_cny", "direction": "minimize", "weight": 0.35},
            ],
            "hard_constraints": ["recovery_rate >= policy_min_recovery_rate"],
            "policy_overrides": {},
            "stress_distributions": [],
        }
    elif archetype == "proc_supplier_alloc":
        draft_core = {
            "method_id": "proc-supplier-allocation@1.0.0",
            "decision_domain": "procurement.supplier_allocation",
            "archetype": archetype,
            "archetype_label": "采购双源份额分配与账期现金流优化",
            "trigger_event": clean_problem or "制定满足单源份额上限的采购分配方案",
            "facts": {
                "demand_qty": 2000,
                "partner_a_unit_cost": 115,
                "partner_b_unit_cost": 124,
                "partner_a_payment_days": 30,
                "partner_b_payment_days": 60,
                "cash_reserve_cny": 1000000,
            },
            "objectives": [
                {"name": "total_procurement_cost_cny", "direction": "minimize", "weight": 0.65},
                {"name": "weighted_payment_days", "direction": "maximize", "weight": 0.35},
            ],
            "hard_constraints": ["max_single_partner_share <= policy_max_single_share", "cash_buffer_days >= policy_min_cash_buffer_days"],
            "policy_overrides": {},
            "stress_distributions": [],
        }
    elif archetype == "universal_allocation":
        draft_core = {
            "method_id": "universal-resource-allocation@1.0.0",
            "decision_domain": "general.resource_allocation",
            "archetype": archetype,
            "archetype_label": "跨行业预算与资源分配优化",
            "trigger_event": clean_problem or "跨方向预算分配优化与风险权衡",
            "facts": {
                "total_budget_cny": round(scale * 0.5, 2),
                "bucket_a_name": "核心高回报方向",
                "bucket_a_roi": 3.2,
                "bucket_b_name": "留存复购稳健方向",
                "bucket_b_roi": 2.6,
                "bucket_c_name": "新增长探索方向",
                "bucket_c_roi": 2.1,
            },
            "objectives": [
                {"name": "net_value_cny", "direction": "maximize", "weight": 0.7},
                {"name": "portfolio_volatility", "direction": "minimize", "weight": 0.3},
            ],
            "hard_constraints": ["max_bucket_share <= policy_max_single_bucket_share", "blended_roi >= policy_min_blended_roi"],
            "policy_overrides": {"max_single_bucket_share": 0.55, "min_blended_roi": 1.5},
            "stress_distributions": [
                {"variable": "roi_env_shock_pct", "label": "大盘 ROI 波动", "kind": "normal", "mean": 0.0, "std": round(cv_std, 4), "low": -0.45, "high": 0.45, "apply_mode": "absolute"},
                {"variable": "execution_cost_overrun_pct", "label": "执行超支波动", "kind": "triangular", "mean": 0.03, "std": 0.06, "low": -0.05, "mode": 0.01, "high": 0.20, "apply_mode": "absolute"},
            ],
        }
    elif archetype == "pricing_retention":
        draft_core = _build_pricing_retention_draft(
            clean_problem,
            base_revenue=scale,
            base_cost=scale * 0.62,
            empirical_std_pct=cv_std,
        )
    elif archetype == "capacity_sla":
        draft_core = _build_capacity_sla_draft(
            clean_problem,
            base_revenue=scale,
            base_cost=scale * 0.65,
            empirical_std_pct=cv_std,
        )
    else:
        draft_core = _build_general_universal_draft(
            clean_problem,
            base_revenue=scale,
            base_cost=scale * 0.66,
            empirical_std_pct=cv_std,
        )

    sim_cfg: dict[str, Any] = {
        "mode": "monte_carlo",
        "mc_trials": eff_trials,
        "run_monte_carlo": True,
        "probe_margins": True,
        "compute_minimal_fixes": True,
    }
    if draft_core.get("stress_distributions"):
        sim_cfg["stress_distributions"] = draft_core["stress_distributions"]

    decision_request: dict[str, Any] = {
        "method_id": draft_core["method_id"],
        "decision_domain": draft_core["decision_domain"],
        "autonomy_level": "L2",
        "trigger_event": draft_core["trigger_event"],
        "facts": draft_core["facts"],
        "objectives": draft_core["objectives"],
        "hard_constraints": draft_core["hard_constraints"],
        "policy_overrides": draft_core["policy_overrides"],
        "context_refs": context_refs,
        "fact_bindings": fact_bindings,
        "simulation_config": sim_cfg,
    }

    return {
        "ok": True,
        "mode": mode,
        "as_of_timestamp": as_of,
        "archetype": draft_core["archetype"],
        "archetype_label": draft_core["archetype_label"],
        "recommended_mc_trials": eff_trials,
        "decision_request": decision_request,
        "discovered_metrics": discovered_metrics,
        "discovered_entities": discovered_entities,
        "data_profile": data_profile,
        "notes": notes or [f"已按「{draft_core['archetype_label']}」自动起草跨行业确定性决策模型（默认支持 {eff_trials:,} 次向量化情景仿真）。"],
    }
