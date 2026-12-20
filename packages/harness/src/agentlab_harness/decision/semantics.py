"""13n. `decision.semantics` — 量纲类型系统、指标可决策性分级、Gate 1 问题定界与经济学理智门禁。

本模块从第一性原理治理企业决策建模的四大结构性风险（零 `app.*` 依赖，独立包与主平台共用）：
1. **指标可决策性分级（`outcome_kpi` / `control_lever` / `observability`）**：
   识别系统审计、日志、发布次数等内部观测计数，阻止其被自动误当成商业营销/增长优化目标；
2. **量纲类型系统与 AST 编译期量纲校验（Dimensional Analysis）**：
   区分 `currency`、`count`、`rate`、`duration`、`unit_value`、`scalar`，拦截 `人 + 元`、`次` 映射到 `营收（元）` 等量纲错配；
3. **Stage 1 交互式定界闸门（Gate 1 Framing）**：
   区分「纯信息查询/摘要总结」与「明确行动权衡决策」，查询类问题暂停并引导用户选定行动议题，杜绝硬猜方案；
4. **经济学支配性与隐含影子价格审计（Economic Sanity & Dominance Guard）**：
   默认阻止“花钱倒贴亏损”的方案靠线性归一化打败「维持现状」，并反算每获取 1 单位增量的隐含花费（影子价格），
   对明显背离经济常识的方案自动拦截并给出大白话说明。
"""
from __future__ import annotations

import ast
import math
import re
from collections.abc import Mapping
from typing import Any, Literal

DimensionKind = Literal["currency", "count", "rate", "duration", "unit_value", "scalar", "unknown"]
DecisionRole = Literal["outcome_kpi", "control_lever", "observability"]

_CURRENCY_UNITS = ("元", "万元", "千元", "亿元", "cny", "rmb", "usd", "美元", "$", "¥")
_COUNT_UNITS = ("人", "人次", "次", "单", "套", "件", "个", "台", "笔", "户", "家", "份", "条", "辆", "席")
_DURATION_UNITS = ("天", "小时", "分钟", "秒", "周", "月", "年", "日", "h", "hr", "day", "days")
_RATE_UNITS = ("%", "％", "比例", "率", "份额", "占比")

_OBSERVABILITY_TOKENS = (
    "audit", "log", "logs", "prompt_change", "publish_count", "action_cnt", "action_count",
    "narrative_audit", "narrative_work", "work_count", "trace", "debug", "heartbeat", "sync_cnt", "override_share",
    "操作次数", "审计", "日志", "提示词变更", "发布次数", "调用次数", "修订次数", "覆写占比", "工作稿", "月报ai总结", "ai总结",
)
_CONTROL_LEVER_TOKENS = (
    "budget", "price", "discount", "quota", "shift", "headcount", "capacity", "stock",
    "预算", "单价", "折扣", "配额", "班次", "人力", "产能", "库存", "工时", "投入",
)

_ACTION_DECISION_PATTERNS = (
    r"要不要", r"是否应该", r"应不应该", r"该不该", r"值不值得",
    r"怎么(?:选|定|调|分|配|报|排|做|提升|拉动|优化|控制|处置|应对|评估|规划|平衡|权衡)",
    r"如何(?:选|定|调|分|配|报|排|做|提升|拉动|优化|控制|处置|应对|评估|规划|平衡|权衡|决策)",
    r"对比", r"权衡", r"方案", r"策略", r"决策", r"评估", r"预案", r"分配", r"投放",
    r"定价", r"提价", r"降价", r"打折", r"折扣", r"促销", r"扩容", r"扩招", r"排班",
    r"快闪", r"延时", r"活动", r"投入", r"预算", r"接单", r"拒单", r"清仓", r"采购",
    r"should we", r"compare", r"allocate", r"pricing", r"trade[- ]?off", r"decision",
)
_ACTION_DECISION_RE = re.compile("|".join(_ACTION_DECISION_PATTERNS), re.IGNORECASE)

_PURE_LOOKUP_PATTERNS = (
    r"^给出.{0,24}(?:总结|摘要|概览|汇报|月报|周报|日报)",
    r"^(?:帮我|请)?(?:查一下|查询|看看|列出|统计|展示|导出|总结|汇总).{0,30}$",
    r"(?:是多少|有多少|怎么样|如何|几个人|多少人|哪些|什么情况)[？?]?$",
)
_PURE_LOOKUP_RE = re.compile("|".join(_PURE_LOOKUP_PATTERNS), re.IGNORECASE)


def infer_dimension(unit: str | None = None, key: str | None = None, label: str | None = None) -> DimensionKind:
    """根据单位字符串、字段键名与中文标签推断变量的物理量纲。"""
    u = str(unit or "").strip()
    u_low = u.lower()
    k_low = str(key or "").strip().lower()
    l_txt = str(label or "").strip()

    if "/" in u or "每" in u:
        left = u.split("/")[0].strip().lower()
        if any(tok in left for tok in _CURRENCY_UNITS):
            return "unit_value"
    if any(tok in u_low for tok in _RATE_UNITS):
        return "rate"
    if any(tok in u_low for tok in _CURRENCY_UNITS):
        return "currency"
    if any(tok in u_low for tok in _DURATION_UNITS):
        return "duration"
    if any(tok in u_low for tok in _COUNT_UNITS):
        return "count"

    # 无单位时按规范字段命名推断
    if k_low in ("demand_shock", "cost_shock", "risk_shock", "uplift_factor", "budget_ratio", "execution_risk"):
        return "scalar"
    if any(k_low.endswith(suf) for suf in ("_factor", "_ratio", "_mult", "_weight", "_roi")):
        return "scalar"
    if any(k_low.endswith(suf) for suf in ("_pct", "_rate", "_prob", "_share")):
        return "rate"
    if "unit_economic_value" in k_low or "unit_price" in k_low or "unit_cost" in k_low or "unit_bom" in k_low or "cost_per_" in k_low:
        return "unit_value"
    if any(tok in k_low for tok in ("_cny", "budget", "revenue", "profit", "spend", "investment", "cash", "cost", "gmv", "sales")):
        return "currency"
    if any(tok in k_low for tok in ("_days", "_hours", "duration", "ttl", "days", "hours")):
        return "duration"
    if any(
        tok in k_low
        for tok in (
            "_qty",
            "_cnt",
            "_count",
            "baseline_metric",
            "projected_metric",
            "incremental_metric",
            "footfall",
            "visitor",
            "people",
            "volume",
            "orders",
            "units",
            "users",
            "customers",
            "tickets",
            "clicks",
            "visits",
            "seats",
            "leads",
            "sessions",
            "pv",
            "uv",
        )
    ):
        return "count"
    if any(tok in l_txt for tok in ("元", "金额", "预算", "营收", "成本", "净利", "贡献")):
        return "currency"
    if any(tok in l_txt for tok in ("率", "比例", "占比", "幅度")):
        return "rate"
    if any(tok in l_txt for tok in ("客流", "人次", "人数", "次数", "数量", "套数", "单量")):
        return "count"
    return "scalar"


def classify_metric_decisionability(
    *,
    key: str = "",
    name: str = "",
    description: str = "",
    table_name: str = "",
    unit: str = "",
    explicit_role: str | None = None,
) -> dict[str, Any]:
    """判定语义指标在企业决策中的角色（outcome_kpi / control_lever / observability）与物理量纲。"""
    dim = infer_dimension(unit=unit, key=key, label=name)
    if explicit_role in ("outcome_kpi", "control_lever", "observability"):
        role: DecisionRole = explicit_role  # type: ignore[assignment]
        reason = "由指标元数据显式声明"
    else:
        hay = f"{key} {name} {table_name} {description}".lower()
        if any(tok in hay for tok in _OBSERVABILITY_TOKENS):
            role = "observability"
            reason = "属于系统审计、操作日志或过程观测计数，默认不适合作为商业增长投入目标"
        elif any(tok in hay for tok in _CONTROL_LEVER_TOKENS):
            role = "control_lever"
            reason = "属于可调节资源、价格或预算杠杆"
        else:
            role = "outcome_kpi"
            reason = "属于业务经营结果指标，可直接作为决策优化目标"

    role_labels: dict[DecisionRole, str] = {
        "outcome_kpi": "经营结果指标",
        "control_lever": "可控行动杠杆",
        "observability": "系统观测计数",
    }
    return {
        "decision_role": role,
        "decision_role_label": role_labels[role],
        "actionable": role != "observability",
        "dimension": dim,
        "reason": reason,
    }


def _combine_binop_dim(left: DimensionKind, right: DimensionKind, op: ast.operator) -> tuple[DimensionKind, str | None]:
    if isinstance(op, (ast.Add, ast.Sub)):
        if left == right:
            return left, None
        if left in ("scalar", "unknown") or right in ("scalar", "unknown"):
            # 允许 `1 + rate`、`0 + currency`、`baseline * (1 + uplift)` 中的无量纲加减
            other = right if left in ("scalar", "unknown") else left
            if other in ("rate", "scalar", "unknown"):
                return other, None
            # 标量常量（如 0）加减物理量允许，避免误伤 `max(0, metric - 0)`
            return other, None
        if {left, right} == {"rate", "scalar"}:
            return "rate", None
        return "unknown", f"量纲冲突：不能对「{left}」与「{right}」直接做加减运算"

    if isinstance(op, ast.Mult):
        if left in ("scalar", "rate", "unknown"):
            return right if right != "unknown" else left, None
        if right in ("scalar", "rate", "unknown"):
            return left, None
        if {left, right} == {"count", "unit_value"}:
            return "currency", None
        if {left, right} == {"duration", "unit_value"}:
            return "currency", None
        return "unknown", None

    if isinstance(op, ast.Div):
        if right in ("scalar", "rate", "unknown"):
            return left, None
        if left == right and left != "unknown":
            return "rate", None
        if left == "currency" and right == "count":
            return "unit_value", None
        if left == "currency" and right == "duration":
            return "unit_value", None
        if left == "currency" and right == "unit_value":
            return "count", None
        return "unknown", None

    return "scalar", None


def validate_formula_dimensions(
    metric_formulas: Mapping[str, str],
    var_dimensions: Mapping[str, DimensionKind],
    hard_constraints: list[str] | None = None,
) -> dict[str, Any]:
    """对决策模型的确定性公式与硬约束执行编译期量纲一致性校验。"""
    dims: dict[str, DimensionKind] = dict(var_dimensions)
    issues: list[dict[str, str]] = []
    inferred_outputs: dict[str, DimensionKind] = {}

    def _infer_node(node: ast.AST, expr_label: str) -> DimensionKind:
        if isinstance(node, ast.Constant):
            return "scalar"
        if isinstance(node, ast.Name):
            return dims.get(node.id, infer_dimension(key=node.id))
        if isinstance(node, ast.UnaryOp):
            return _infer_node(node.operand, expr_label)
        if isinstance(node, ast.BinOp):
            ld = _infer_node(node.left, expr_label)
            rd = _infer_node(node.right, expr_label)
            res, err = _combine_binop_dim(ld, rd, node.op)
            if err:
                issues.append({"expr": expr_label, "severity": "error", "message": err})
            return res
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = node.func.id
            arg_dims = [_infer_node(a, expr_label) for a in node.args]
            if fn in ("abs", "round", "sqrt"):
                return arg_dims[0] if arg_dims else "scalar"
            if fn in ("min", "max", "clip"):
                non_scalar = [d for d in arg_dims if d not in ("scalar", "unknown")]
                if len(set(non_scalar)) > 1:
                    issues.append(
                        {
                            "expr": expr_label,
                            "severity": "error",
                            "message": f"函数 {fn}() 的参数量纲不一致（{', '.join(sorted(set(non_scalar)))}）",
                        }
                    )
                return non_scalar[0] if non_scalar else (arg_dims[0] if arg_dims else "scalar")
        if isinstance(node, ast.Compare):
            ld = _infer_node(node.left, expr_label)
            for comp in node.comparators:
                rd = _infer_node(comp, expr_label)
                if (
                    ld not in ("scalar", "unknown")
                    and rd not in ("scalar", "unknown")
                    and ld != rd
                    and not ({ld, rd} == {"rate", "scalar"})
                ):
                    issues.append(
                        {
                            "expr": expr_label,
                            "severity": "error",
                            "message": f"约束比较量纲不一致：不能将「{ld}」与「{rd}」直接比较",
                        }
                    )
            return "scalar"
        return "unknown"

    for mk, expr in metric_formulas.items():
        try:
            tree = ast.parse(str(expr), mode="eval")
            out_dim = _infer_node(tree.body, f"{mk} = {expr}")
            dims[mk] = out_dim if out_dim != "unknown" else infer_dimension(key=mk)
            inferred_outputs[mk] = dims[mk]
        except SyntaxError as exc:
            issues.append({"expr": f"{mk} = {expr}", "severity": "error", "message": f"公式语法错误：{exc}"})

    for c_expr in (hard_constraints or []):
        try:
            tree = ast.parse(str(c_expr), mode="eval")
            _infer_node(tree.body, f"约束：{c_expr}")
        except SyntaxError as exc:
            issues.append({"expr": f"约束：{c_expr}", "severity": "error", "message": f"约束语法错误：{exc}"})

    return {
        "ok": not any(i["severity"] == "error" for i in issues),
        "issues": issues,
        "inferred_dimensions": inferred_outputs,
    }


def assess_decision_framing(
    *,
    problem: str,
    mode: str = "problem",
    turn_context: Mapping[str, Any] | None = None,
    discovered_metrics: list[Mapping[str, Any]] | None = None,
    has_explicit_blueprint: bool = False,
) -> dict[str, Any]:
    """Gate 1 可决策性分流与定界检查：拦截纯查数/看总结请求与内部观测日志指标。"""
    clean_q = str(problem or "").strip()
    metrics = list(discovered_metrics or [])

    if has_explicit_blueprint:
        return {"status": "ready", "reason": "已显式选用受管决策蓝图", "observability_warnings": [], "suggested_framings": []}

    obs_metrics: list[str] = []
    actionable_metrics: list[dict[str, Any]] = []
    for m in metrics:
        cls = classify_metric_decisionability(
            key=str(m.get("key") or ""),
            name=str(m.get("name") or ""),
            unit=str(m.get("unit") or ""),
            description=str(m.get("description") or ""),
            table_name=str(m.get("table_name") or ""),
        )
        if not cls["actionable"]:
            obs_metrics.append(str(m.get("name") or m.get("key") or ""))
        else:
            actionable_metrics.append(dict(m))

    has_action_intent = bool(clean_q and _ACTION_DECISION_RE.search(clean_q))
    is_pure_lookup = bool(clean_q and _PURE_LOOKUP_RE.search(clean_q) and not has_action_intent)

    # 识别域语境以生成贴合当前工作区的建议决策议题
    ctx_text = " ".join(
        [
            clean_q,
            str((turn_context or {}).get("question") or ""),
            str((turn_context or {}).get("answer_excerpt") or ""),
            " ".join(str(t) for t in ((turn_context or {}).get("tables") or [])),
            " ".join(str(m.get("name") or "") for m in metrics),
        ]
    ).lower()
    is_venue_footfall = any(k in ctx_text for k in ("张园", "客流", "footfall", "园区", "门店", "市集", "快闪", "月报"))

    if is_venue_footfall:
        suggested_framings = [
            {
                "label": "周末快闪活动 vs 夜间延时",
                "problem": "基于当前客流基线与波动，对比「周末主题快闪活动」与「延长夜间营业时段」在客流拉动、预算投入与净收益上的权衡",
                "blueprint_key": "venue_event_ops",
            },
            {
                "label": "精准客群优惠券 vs 常规运营",
                "problem": "针对近期客流或消费转化变化，评估「核心客群定向优惠券投放」与「维持常规运营」的投入产出比与风险底线",
                "blueprint_key": "venue_event_ops",
            },
            {
                "label": "节假日高峰排班扩容",
                "problem": "面对节假日高峰客流波动，评估「固定增派安保导览人力」与「核心增配加弹性外包」的成本与服务体验权衡",
                "blueprint_key": "service_capacity_sla",
            },
        ]
    else:
        suggested_framings = [
            {
                "label": "定价与续费折扣权衡",
                "problem": "评估「限时折扣让利」「分层阶梯优惠」与「维持原价」对收入、留存与净利的影响",
                "blueprint_key": "saas_pricing_retention",
            },
            {
                "label": "多渠道预算分配优化",
                "problem": "在总预算上限与单渠道风险敞口约束下，求取三大增长方向的最优预算分配方案",
                "blueprint_key": "channel_budget_alloc",
            },
            {
                "label": "服务/算力扩容与 SLA 权衡",
                "problem": "面对业务峰值流量波动，对比「全量固定扩容」「核心扩容加弹性兜底」与「维持现状」的净收益与违约风险",
                "blueprint_key": "service_capacity_sla",
            },
        ]

    # 情形 1：所有选中/自动匹配的指标都是系统审计/观测计数，且没有显式经营行动目标
    if obs_metrics and not actionable_metrics and not has_action_intent:
        return {
            "status": "needs_framing",
            "gate": "Gate 1",
            "reason": (
                f"当前关联到的「{'、'.join(obs_metrics[:2])}」属于系统内部观测/审计计数，而非适合投入预算拉动的经营目标；"
                + (f"且原问题「{clean_q[:40]}」属于信息查数或摘要，尚未界定要对比的具体业务行动。" if clean_q else "请先明确本次要权衡的具体业务行动。")
            ),
            "observability_warnings": obs_metrics,
            "suggested_framings": suggested_framings,
        }

    # 情形 2：纯查数/看总结问题（既没有提出要权衡的行动，又从问数轮次或纯问题进入）
    if (is_pure_lookup or (turn_context is not None and not has_action_intent)) and mode in ("turn", "data", "problem"):
        return {
            "status": "needs_framing",
            "gate": "Gate 1",
            "reason": (
                f"「{clean_q[:48]}」属于信息查询或数据汇总请求（BI/问数范畴），尚未明确要对比哪几个业务行动方案。"
                "系统已保留本轮查到的实测数据作为背景，请先在下方选定或写明本次准备权衡的行动议题。"
                if clean_q
                else "已载入数据资产，但尚未说明本次决策要权衡什么具体行动方案，请先用一句话界定决策议题。"
            ),
            "observability_warnings": obs_metrics,
            "suggested_framings": suggested_framings,
        }

    return {
        "status": "ready",
        "gate": "Gate 1",
        "reason": "已明确业务行动权衡意图",
        "observability_warnings": obs_metrics,
        "suggested_framings": suggested_framings,
    }


def _find_metric_by_candidates(metrics: Mapping[str, float], candidates: tuple[str, ...]) -> tuple[str | None, float | None]:
    for c in candidates:
        if c in metrics and isinstance(metrics[c], (int, float)) and math.isfinite(float(metrics[c])):
            return c, float(metrics[c])
    return None, None


_SPEND_KEYS = ("action_spend_cny", "cash_outflow_cny", "investment_cny", "fixed_expand_cost", "campaign_cost_cny", "promo_cost_cny")
_NET_VALUE_KEYS = ("estimated_net_value_cny", "net_value_cny", "net_profit_cny", "expected_profit_after_churn_cny", "net_contribution_cny")
_PRIMARY_VOL_KEYS = ("projected_metric", "incremental_metric", "projected_footfall", "projected_volume")


def run_economic_sanity_audit(
    options: list[Any],
    *,
    facts: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    """经济学支配性与隐含影子价格审计门禁。

    规则（默认开启，除非显式声明 `policy["allow_negative_roi_subsidy"] == True`）：
    1. 凡需要新增资金投入（`spend > 0`）的非基线方案，若其净经济贡献严格低于维持现状基线（如倒贴亏损 `-¥5,481` vs `¥0`），
       标定为 `economically_dominated`，禁止在默认商业决策中击败「维持现状」；
    2. 对“花钱拉动非货币数量指标”的方案反算隐含单位增量成本（影子价格 = `新增预算 / 指标增量`），
       若远超声明的 `unit_economic_value_cny` 或 `max_cost_per_unit_cny` 上限（> 2 倍），生成显式影子价格异常告警。
    """
    allow_subsidy = bool(policy.get("allow_negative_roi_subsidy", False))
    baseline = next((o for o in options if getattr(o, "is_baseline", False)), None)
    base_metrics = dict(getattr(baseline, "projected_metrics", {}) or {}) if baseline is not None else {}

    unit_val_ref = None
    for k in ("unit_economic_value_cny", "avg_spend", "avg_spend_cny", "unit_value_cny"):
        raw = facts.get(k)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and float(raw) > 0:
            unit_val_ref = float(raw)
            break
    max_cpu_policy = policy.get("max_cost_per_unit_cny")
    if isinstance(max_cpu_policy, (int, float)) and float(max_cpu_policy) > 0:
        max_cpu_cap = float(max_cpu_policy)
    elif unit_val_ref is not None:
        max_cpu_cap = unit_val_ref * 2.0
    else:
        max_cpu_cap = None

    findings: list[dict[str, Any]] = []
    dominated_option_ids: list[str] = []

    for opt in options:
        if getattr(opt, "is_baseline", False):
            continue
        oid = str(getattr(opt, "option_id", ""))
        pm = dict(getattr(opt, "projected_metrics", {}) or {})
        spend_k, spend_v = _find_metric_by_candidates(pm, _SPEND_KEYS)
        net_k, net_v = _find_metric_by_candidates(pm, _NET_VALUE_KEYS)

        # 1. 负 ROI / 经济被支配检查
        if spend_k and spend_v is not None and spend_v > 0 and net_k and net_v is not None:
            base_net = float(base_metrics.get(net_k, 0.0))
            if net_v < base_net - 1e-6:
                loss_delta = base_net - net_v
                msg = (
                    f"方案 {oid} 投入 ¥{spend_v:,.0f}，预计净贡献 ¥{net_v:,.0f}（较维持现状净亏 ¥{loss_delta:,.0f}），"
                    "属于经济负回报方案"
                )
                findings.append(
                    {
                        "option_id": oid,
                        "code": "negative_roi_dominated",
                        "severity": "warning" if allow_subsidy else "blocking",
                        "spend_cny": round(spend_v, 2),
                        "net_value_cny": round(net_v, 2),
                        "baseline_net_value_cny": round(base_net, 2),
                        "message": msg,
                    }
                )
                if not allow_subsidy:
                    dominated_option_ids.append(oid)

        # 2. 隐含影子价格审计（每获取 1 单位非货币增量花了多少钱）
        if spend_k and spend_v is not None and spend_v > 0:
            vol_k, vol_v = _find_metric_by_candidates(pm, _PRIMARY_VOL_KEYS)
            if vol_k and vol_v is not None:
                if vol_k == "incremental_metric":
                    delta_v = vol_v
                else:
                    delta_v = vol_v - float(base_metrics.get(vol_k, 0.0))
                if delta_v > 1e-6:
                    implied_cpu = spend_v / delta_v
                    if max_cpu_cap is not None and implied_cpu > max_cpu_cap:
                        ratio = implied_cpu / max(1e-6, unit_val_ref or max_cpu_cap)
                        findings.append(
                            {
                                "option_id": oid,
                                "code": "excessive_shadow_price",
                                "severity": "warning" if allow_subsidy else "blocking",
                                "implied_cost_per_unit_cny": round(implied_cpu, 2),
                                "reference_unit_value_cny": round(unit_val_ref, 2) if unit_val_ref is not None else None,
                                "message": (
                                    f"隐含单位成本异常：方案 {oid} 相当于每获取 1 单位增量花费 ¥{implied_cpu:,.1f}"
                                    + (
                                        f"（是设定单单位价值 ¥{unit_val_ref:,.1f} 的 {ratio:.1f} 倍）"
                                        if unit_val_ref is not None
                                        else ""
                                    )
                                ),
                            }
                        )
                        if not allow_subsidy and oid not in dominated_option_ids:
                            dominated_option_ids.append(oid)

    return {
        "passed": len(dominated_option_ids) == 0,
        "allow_negative_roi_subsidy": allow_subsidy,
        "dominated_option_ids": dominated_option_ids,
        "findings": findings,
        "summary": (
            f"经济学理智门禁拦截 {len(dominated_option_ids)} 个负回报或单位成本畸高方案（{'、'.join(dominated_option_ids)}），已防止亏本方案击败维持现状。"
            if dominated_option_ids
            else (
                "已按战略补贴模式放行负净回报试算方案，请重点核对投入上限与预期效果。"
                if findings and allow_subsidy
                else "全部候选方案通过经济学支配性与隐含成本理智检验。"
            )
        ),
    }
