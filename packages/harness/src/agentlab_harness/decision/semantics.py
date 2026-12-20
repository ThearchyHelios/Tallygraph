"""量纲类型系统、指标可决策性分级与经济学理智审计（纯内核，零 `app.*` 依赖）。

本模块保留经过验证的三项核心确定性守卫：
1. **指标可决策性分级（`outcome_kpi` / `control_lever` / `observability`）**：
   优先读取指标元数据显式声明的 `decision_role`，缺省仅按通用英文技术词（audit/log/trace/heartbeat 等）识别观测计数；
2. **量纲类型系统与 AST 编译期量纲校验（Dimensional Analysis）**：
   区分 `currency`、`count`、`rate`、`duration`、`unit_value`、`scalar`，拦截跨量纲非法加减或比较；
3. **经济学支配性与隐含影子价格审计（Economic Sanity Guard）**：
   识别花钱倒贴亏损的被支配方案，以及单位增量获取成本畸高的方案。
"""
from __future__ import annotations

import ast
import math
from collections.abc import Mapping
from typing import Any, Literal

DimensionKind = Literal["currency", "count", "rate", "duration", "unit_value", "throughput", "scalar", "unknown"]
DecisionRole = Literal["outcome_kpi", "control_lever", "observability"]

_CURRENCY_UNITS = ("元", "万元", "千元", "亿元", "cny", "rmb", "usd", "美元", "$", "¥")
_COUNT_UNITS = ("人", "人次", "次", "单", "套", "件", "个", "台", "笔", "户", "家", "份", "条", "辆", "席", "吨", "kg", "pcs")
_DURATION_UNITS = ("天", "小时", "分钟", "秒", "周", "月", "年", "日", "班", "h", "hr", "day", "days", "min", "shift")
_RATE_UNITS = ("%", "％", "比例", "率", "份额", "占比")

# 仅保留通用技术观测词，不含任何特定业务或演示数据集专有词；业务语义由 SemanticMetric.decision_role 显式标注
_OBSERVABILITY_TOKENS = (
    "audit",
    "log",
    "logs",
    "trace",
    "debug",
    "heartbeat",
    "sync_cnt",
    "healthcheck",
    "telemetry",
)
_CONTROL_LEVER_TOKENS = (
    "budget",
    "price",
    "discount",
    "quota",
    "shift",
    "headcount",
    "capacity",
    "stock",
    "预算",
    "单价",
    "折扣",
    "配额",
    "班次",
    "人力",
    "产能",
    "库存",
    "工时",
    "投入",
)


def infer_dimension(unit: str | None = None, key: str | None = None, label: str | None = None) -> DimensionKind:
    """根据单位字符串、字段键名与标签推断变量的物理量纲。"""
    u = str(unit or "").strip()
    u_low = u.lower()
    k_low = str(key or "").strip().lower()
    l_txt = str(label or "").strip()

    if "/" in u or "每" in u:
        if "/" in u:
            left, right = u.split("/", 1)
            left_low = left.strip().lower()
            right_low = right.strip().lower()
        else:
            left_low = u_low
            right_low = u_low
        if any(tok in left_low for tok in _CURRENCY_UNITS):
            return "unit_value"
        if any(tok in left_low for tok in _COUNT_UNITS) and any(tok in right_low for tok in _DURATION_UNITS):
            return "throughput"
    if any(tok in u_low for tok in _RATE_UNITS):
        return "rate"
    if any(tok in u_low for tok in _CURRENCY_UNITS):
        return "currency"
    if any(tok in u_low for tok in _DURATION_UNITS):
        return "duration"
    if any(tok in u_low for tok in _COUNT_UNITS):
        return "count"

    if k_low in ("demand_shock", "cost_shock", "risk_shock", "uplift_factor", "budget_ratio", "execution_risk"):
        return "scalar"
    if any(k_low.endswith(suf) for suf in ("_factor", "_ratio", "_mult", "_weight", "_roi")):
        return "scalar"
    if any(k_low.endswith(suf) for suf in ("_pct", "_rate", "_prob", "_share")):
        return "rate"
    if any(tok in k_low for tok in ("unit_economic_value", "unit_price", "unit_cost", "unit_bom", "cost_per_", "spend_per_", "price_per_")):
        return "unit_value"
    if any(tok in k_low for tok in ("throughput", "takt_rate", "_per_hour", "_per_hr", "_per_shift", "hourly_flow", "flow_per_h")):
        return "throughput"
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
            reason = "属于系统技术观测或日志指标，默认不作为商业增长优化目标"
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
            other = right if left in ("scalar", "unknown") else left
            return other, None
        if {left, right} == {"rate", "scalar"}:
            return "rate", None
        return "unknown", f"量纲冲突：不能对「{left}」与「{right}」直接做加减运算"

    if isinstance(op, ast.Mult):
        if left == "unknown" and right == "unit_value":
            return "unknown", None
        if right == "unknown" and left == "unit_value":
            return "unknown", None
        if left in ("scalar", "rate", "unknown"):
            return right if right != "unknown" else left, None
        if right in ("scalar", "rate", "unknown"):
            return left, None
        if {left, right} == {"count", "unit_value"}:
            return "currency", None
        if {left, right} == {"duration", "unit_value"}:
            return "currency", None
        if {left, right} == {"throughput", "duration"}:
            return "count", None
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
        if left == "count" and right == "duration":
            return "throughput", None
        if left == "count" and right == "throughput":
            return "duration", None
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
    """经济学支配性与隐含影子价格审计门禁。"""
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

        if spend_k and spend_v is not None and spend_v > 0:
            vol_k, vol_v = _find_metric_by_candidates(pm, _PRIMARY_VOL_KEYS)
            if vol_k and vol_v is not None:
                delta_v = vol_v if vol_k == "incremental_metric" else (vol_v - float(base_metrics.get(vol_k, 0.0)))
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


__all__ = [
    "DecisionRole",
    "DimensionKind",
    "classify_metric_decisionability",
    "infer_dimension",
    "run_economic_sanity_audit",
    "validate_formula_dimensions",
]
