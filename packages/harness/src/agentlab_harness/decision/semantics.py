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
import re
from collections.abc import Mapping
from typing import Any, Literal

DimensionKind = Literal[
    "currency",
    "count",
    "rate",
    "rate_per_duration",
    "rate_per_count",
    "duration",
    "unit_value",
    "throughput",
    "scalar",
    "unknown",
]
DecisionRole = Literal["outcome_kpi", "control_lever", "observability"]

_CURRENCY_UNITS = ("元", "万元", "千元", "亿元", "cny", "rmb", "usd", "美元", "$", "¥")
_COUNT_UNITS = (
    "人",
    "人次",
    "次",
    "单",
    "套",
    "件",
    "个",
    "台",
    "间",
    "节点",
    "笔",
    "户",
    "家",
    "份",
    "条",
    "辆",
    "席",
    "张",
    "箱",
    "托",
    "批",
    "请求",
    "工单",
    "千瓦时",
    "兆瓦时",
    "度",
    "kwh",
    "mwh",
    "kw",
    "mw",
    "吨",
    "kg",
    "pcs",
)
_DURATION_UNITS = (
    "天",
    "小时",
    "分钟",
    "毫秒",
    "秒",
    "周",
    "月",
    "年",
    "日",
    "班",
    "h",
    "hr",
    "hrs",
    "day",
    "days",
    "min",
    "mins",
    "ms",
    "shift",
)
_RATE_UNITS = ("%", "％", "比例", "率", "份额", "占比")
_THROUGHPUT_UNITS = ("qps", "tps", "rps")
_SLOPE_DURATION_LABEL_RE = re.compile(r"每.{0,8}(小时|天|分钟|周|月|班)")
_SLOPE_COUNT_LABEL_RE = re.compile(r"每.{0,8}(人|名|台|间|个|次|节点)")
_SLOPE_RATE_HINT_TOKENS = ("率", "比例", "系数", "提升", "降幅", "衰减", "折减", "效率")


def _has_unit_token(text_low: str, tokens: tuple[str, ...]) -> bool:
    """对纯英文单位做词边界匹配，防止单字母 `h`/`s` 误命中 `kwh`/`qps`/`pcs`。"""
    if not text_low:
        return False
    for tok in tokens:
        if tok.isascii() and tok.isalpha():
            if re.search(rf"(?<![a-z]){re.escape(tok)}(?![a-z])", text_low):
                return True
        elif tok in text_low:
            return True
    return False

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

    if _has_unit_token(u_low, _THROUGHPUT_UNITS):
        return "throughput"

    if "/" in u or "每" in u:
        if "/" in u:
            left, right = u.split("/", 1)
            left_low = left.strip().lower()
            right_low = right.strip().lower()
        else:
            left_low = u_low
            right_low = u_low
        if _has_unit_token(left_low, _CURRENCY_UNITS):
            return "unit_value"
        if _has_unit_token(left_low, _RATE_UNITS):
            if _has_unit_token(right_low, _DURATION_UNITS):
                return "rate_per_duration"
            if _has_unit_token(right_low, _COUNT_UNITS):
                return "rate_per_count"
            return "rate"
        if _has_unit_token(left_low, _COUNT_UNITS) and _has_unit_token(right_low, _DURATION_UNITS):
            return "throughput"
        if _has_unit_token(left_low, _DURATION_UNITS) and (
            _has_unit_token(right_low, _DURATION_UNITS) or _has_unit_token(right_low, _COUNT_UNITS)
        ):
            return "duration"
        if _has_unit_token(left_low, _COUNT_UNITS) and _has_unit_token(right_low, _COUNT_UNITS):
            return "count"

    if _has_unit_token(u_low, _RATE_UNITS) or (not u and any(t in l_txt for t in _SLOPE_RATE_HINT_TOKENS)):
        if any(t in l_txt for t in _SLOPE_RATE_HINT_TOKENS):
            if _SLOPE_DURATION_LABEL_RE.search(l_txt):
                return "rate_per_duration"
            if _SLOPE_COUNT_LABEL_RE.search(l_txt):
                return "rate_per_count"
    if _has_unit_token(u_low, _RATE_UNITS):
        return "rate"
    if _has_unit_token(u_low, _CURRENCY_UNITS):
        return "currency"
    if _has_unit_token(u_low, _DURATION_UNITS):
        return "duration"
    if _has_unit_token(u_low, _COUNT_UNITS):
        return "count"

    if k_low in ("demand_shock", "cost_shock", "risk_shock", "uplift_factor", "budget_ratio", "execution_risk"):
        return "scalar"
    if any(k_low.endswith(suf) for suf in ("_factor", "_ratio", "_mult", "_weight", "_roi")):
        return "scalar"
    if any(tok in k_low for tok in ("_per_hour", "_per_hr", "_per_shift", "throughput", "takt_rate", "hourly_flow", "flow_per_h", "_qps", "_tps", "_rps")):
        if any(tok in k_low for tok in ("cost_", "price_", "wage_", "fee_", "spend_")):
            return "unit_value"
        if any(tok in k_low for tok in ("rate", "fatigue", "gain", "reduction", "decay", "boost")):
            return "rate_per_duration"
        return "throughput"
    if any(k_low.endswith(suf) for suf in ("_pct", "_rate", "_prob", "_share")):
        return "rate"
    if any(tok in k_low for tok in ("unit_economic_value", "unit_price", "unit_cost", "unit_bom", "cost_per_", "spend_per_", "price_per_")):
        return "unit_value"
    if any(tok in k_low for tok in ("_cny", "budget", "revenue", "profit", "spend", "investment", "cash", "cost", "gmv", "sales", "benefit", "saving", "fee", "wage")):
        return "currency"
    if any(tok in k_low for tok in ("_days", "_hours", "_minutes", "_ms", "duration", "ttl", "days", "hours", "minutes", "latency")):
        return "duration"
    if any(
        tok in k_low
        for tok in (
            "_qty",
            "_cnt",
            "_count",
            "_kwh",
            "_mwh",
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
            "nodes",
            "rooms",
            "nurses",
            "agents",
            "staff",
            "workers",
            "headcount",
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


def _dims_compatible_for_add_or_compare(a: DimensionKind, b: DimensionKind) -> DimensionKind | None:
    """判定两个量纲是否允许直接加减或比较；兼容时返回合并后的量纲，冲突时返回 None。"""
    if a == b:
        return a
    if a in ("scalar", "unknown"):
        return b
    if b in ("scalar", "unknown"):
        return a
    pair = {a, b}
    if pair == {"rate", "scalar"}:
        return "rate"
    # 单周期模型中，单位周期货币流量（元/小时、元/年）与货币额（元）可相加比较
    if pair == {"currency", "unit_value"}:
        return "currency"
    # 单周期模型中，周期总量（单、件）与周期产能（单/天、件/班）可相加比较
    if pair == {"count", "throughput"}:
        return "count"
    return None


def _combine_binop_dim(left: DimensionKind, right: DimensionKind, op: ast.operator) -> tuple[DimensionKind, str | None]:
    if isinstance(op, (ast.Add, ast.Sub)):
        merged = _dims_compatible_for_add_or_compare(left, right)
        if merged is not None:
            return merged, None
        return "unknown", f"量纲冲突：不能对「{left}」与「{right}」直接做加减运算"

    if isinstance(op, ast.Mult):
        if left == "unknown" or right == "unknown":
            return "unknown", None
        if left == "scalar":
            return right, None
        if right == "scalar":
            return left, None
        pair = {left, right}
        if pair == {"rate_per_duration", "duration"}:
            return "rate", None
        if pair == {"rate_per_count", "count"}:
            return "rate", None
        if left == "rate":
            return right, None
        if right == "rate":
            return left, None
        if pair == {"count", "unit_value"}:
            return "currency", None
        if pair == {"duration", "unit_value"}:
            return "currency", None
        if pair == {"throughput", "duration"}:
            return "count", None
        if pair == {"count", "throughput"}:
            return "throughput", None
        return "unknown", None

    if isinstance(op, ast.Div):
        if left == "unknown" or right == "unknown":
            return "unknown", None
        if right in ("scalar", "rate"):
            return left, None
        if left == "scalar" and right == "duration":
            return "throughput", None
        if left == right:
            return "rate", None
        if left == "currency" and right in ("count", "duration"):
            return "unit_value", None
        if left == "currency" and right == "unit_value":
            return "count", None
        if left == "count" and right == "duration":
            return "throughput", None
        if left == "count" and right == "throughput":
            return "duration", None
        if left == "rate" and right == "duration":
            return "rate_per_duration", None
        if left == "rate" and right == "count":
            return "rate_per_count", None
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
                merged_dim: DimensionKind | None = None
                conflict = False
                for d in non_scalar:
                    if merged_dim is None:
                        merged_dim = d
                    else:
                        nxt = _dims_compatible_for_add_or_compare(merged_dim, d)
                        if nxt is None:
                            conflict = True
                            break
                        merged_dim = nxt
                if conflict:
                    issues.append(
                        {
                            "expr": expr_label,
                            "severity": "error",
                            "message": f"函数 {fn}() 的参数量纲不一致（{', '.join(sorted(set(non_scalar)))}）",
                        }
                    )
                return merged_dim if merged_dim is not None else (arg_dims[0] if arg_dims else "scalar")
        if isinstance(node, ast.Compare):
            ld = _infer_node(node.left, expr_label)
            for comp in node.comparators:
                rd = _infer_node(comp, expr_label)
                if _dims_compatible_for_add_or_compare(ld, rd) is None:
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
            key_dim = infer_dimension(key=mk)
            if out_dim == "unknown":
                dims[mk] = key_dim
            elif out_dim == "unit_value" and key_dim == "currency":
                dims[mk] = "currency"
            else:
                dims[mk] = out_dim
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
_NON_AMPLIFICATION_METRIC_TOKENS = (
    "tardiness",
    "delay",
    "wait",
    "loss",
    "penalty",
    "cost",
    "spend",
    "outflow",
    "budget",
    "investment",
    "recovered",
    "recovery",
    "salvage",
    "scrap",
    "shortfall",
    "backlog",
    "violation",
    "writeoff",
    "churn",
    "breach",
    "cac",
)


def run_economic_sanity_audit(
    options: list[Any],
    *,
    facts: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    """经济学支配性、隐含影子价格（含 CAC 下限）与量级异常审计门禁。"""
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

    min_cac_policy = policy.get("min_cac_cny")
    min_cac_floor = (
        float(min_cac_policy)
        if isinstance(min_cac_policy, (int, float)) and not isinstance(min_cac_policy, bool) and float(min_cac_policy) > 0
        else None
    )

    findings: list[dict[str, Any]] = []
    dominated_option_ids: list[str] = []
    anomalous_option_ids: list[str] = []
    unit_mismatch_detected = False
    assumption_scale_detected = False

    # 检查输入中是否存在明显超出合理范围的百分比/比率值
    for fk, fval in (facts or {}).items():
        fk_low = str(fk).lower()
        if (
            any(fk_low.endswith(suf) for suf in ("_pct", "_rate", "_prob", "_share"))
            and isinstance(fval, (int, float))
            and not isinstance(fval, bool)
            and math.isfinite(float(fval))
            and abs(float(fval)) > 5.0
        ):
            unit_mismatch_detected = True

    for opt in options:
        if getattr(opt, "is_baseline", False):
            continue
        oid = str(getattr(opt, "option_id", ""))
        pm = dict(getattr(opt, "projected_metrics", {}) or {})
        spend_k, spend_v = _find_metric_by_candidates(pm, _SPEND_KEYS)
        net_k, net_v = _find_metric_by_candidates(pm, _NET_VALUE_KEYS)
        vol_k, vol_v = _find_metric_by_candidates(pm, _PRIMARY_VOL_KEYS)
        delta_v: float | None = None
        if vol_k and vol_v is not None:
            delta_v = vol_v if vol_k == "incremental_metric" else (vol_v - float(base_metrics.get(vol_k, 0.0)))
        implied_cac: float | None = (
            spend_v / delta_v
            if (spend_k and spend_v is not None and spend_v > 0 and delta_v is not None and delta_v > 1e-6)
            else None
        )

        # Layer 3A：量级异常检查 — 任一正向基线核心业务量/收入指标放大超过 10 倍，或比率型指标绝对值超过 1000%
        for mk, raw_mv in pm.items():
            if not isinstance(raw_mv, (int, float)) or isinstance(raw_mv, bool):
                continue
            mv = float(raw_mv)
            if not math.isfinite(mv):
                continue
            mk_low = str(mk).lower()
            mk_dim = infer_dimension(key=mk)
            if mk_dim == "rate" and not any(t in mk_low for t in ("roi", "ratio", "mult")) and abs(mv) > 10.0:
                unit_mismatch_detected = True
                findings.append(
                    {
                        "option_id": oid,
                        "metric_key": mk,
                        "code": "extreme_rate_magnitude",
                        "severity": "error",
                        "projected_value": round(mv, 4),
                        "message": (
                            f"疑似输入单位错配：方案 {oid} 的比率指标「{mk}」计算结果达 {mv * 100:,.1f}%"
                            "（绝对值超过 1,000% 理智上限）"
                        ),
                    }
                )
                if oid not in anomalous_option_ids:
                    anomalous_option_ids.append(oid)
            if (
                mk in base_metrics
                and mk_dim in ("count", "currency")
                and not any(tok in mk_low for tok in _NON_AMPLIFICATION_METRIC_TOKENS)
            ):
                raw_bv = base_metrics.get(mk)
                if isinstance(raw_bv, (int, float)) and not isinstance(raw_bv, bool):
                    bv = float(raw_bv)
                    if math.isfinite(bv) and bv > 1e-6 and mv > bv * 10.0:
                        amp = mv / bv
                        unit_mismatch_detected = True
                        findings.append(
                            {
                                "option_id": oid,
                                "metric_key": mk,
                                "code": "extreme_baseline_amplification",
                                "severity": "error",
                                "baseline_value": round(bv, 4),
                                "projected_value": round(mv, 4),
                                "amplification_ratio": round(amp, 2),
                                "message": (
                                    f"疑似输入单位错配：方案 {oid} 的「{mk}」达 {mv:,.2f}，"
                                    f"为维持现状基线（{bv:,.2f}）的 {amp:,.1f} 倍，超过 10 倍理智上限"
                                ),
                            }
                        )
                        if oid not in anomalous_option_ids:
                            anomalous_option_ids.append(oid)

        # Layer 3B：极端 ROI 异常检查 — 区分“单位错配（ROI > 1000 倍或伴随超界）”与“商业假设过乐观/预算基线量级不匹配”
        if spend_k and spend_v is not None and spend_v > 0 and net_k and net_v is not None:
            base_net = float(base_metrics.get(net_k, 0.0))
            inc_net = net_v - base_net
            implied_roi = inc_net / spend_v
            if implied_roi > 100.0:
                is_likely_unit_err = unit_mismatch_detected or implied_roi > 1000.0
                if is_likely_unit_err:
                    unit_mismatch_detected = True
                    msg_roi = (
                        f"疑似输入单位错配：方案 {oid} 投入 ¥{spend_v:,.0f} 产生增量净收益 ¥{inc_net:,.0f}"
                        f"（隐含 ROI 达 {implied_roi:,.1f} 倍，超过 100 倍理智上限）"
                    )
                else:
                    assumption_scale_detected = True
                    cac_part = (
                        f"（预计新增 {delta_v:,.0f}，相当于每新增 1 单位仅花费 ¥{implied_cac:,.2f}"
                        + (f"，远低于设定单单位贡献 ¥{unit_val_ref:,.0f}" if unit_val_ref is not None else "")
                        + "）"
                        if implied_cac is not None and delta_v is not None
                        else ""
                    )
                    msg_roi = (
                        f"商业假设过乐观或预算与基线量级不匹配：方案 {oid} 投入 ¥{spend_v:,.0f} 产生增量净收益 ¥{inc_net:,.0f}"
                        f"{cac_part}，隐含 ROI 达 {implied_roi:,.1f} 倍，超过 100 倍理智上限"
                    )
                findings.append(
                    {
                        "option_id": oid,
                        "metric_key": net_k,
                        "code": "extreme_roi_anomaly",
                        "severity": "error",
                        "spend_cny": round(spend_v, 2),
                        "incremental_net_value_cny": round(inc_net, 2),
                        "implied_roi": round(implied_roi, 2),
                        **({"implied_cost_per_unit_cny": round(implied_cac, 4)} if implied_cac is not None else {}),
                        "message": msg_roi,
                    }
                )
                if oid not in anomalous_option_ids:
                    anomalous_option_ids.append(oid)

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

        # Layer 3C：隐含获客成本下限校验（防预算与基线量级脱钩）+ 隐含单位成本上限校验
        if implied_cac is not None and spend_v is not None and delta_v is not None:
            if min_cac_floor is not None and implied_cac < min_cac_floor:
                assumption_scale_detected = True
                already_roi_flagged = any(
                    f.get("option_id") == oid and f.get("code") == "extreme_roi_anomaly" for f in findings
                )
                if not already_roi_flagged:
                    findings.append(
                        {
                            "option_id": oid,
                            "metric_key": "implied_cac_cny",
                            "code": "unrealistic_low_cac",
                            "severity": "error",
                            "implied_cost_per_unit_cny": round(implied_cac, 4),
                            "min_cac_cny": round(min_cac_floor, 4),
                            "message": (
                                f"隐含获客成本低于合理下限：方案 {oid} 投入 ¥{spend_v:,.0f} 预计新增 {delta_v:,.0f}，"
                                f"单客获客成本仅 ¥{implied_cac:,.2f}，低于设定下限 ¥{min_cac_floor:,.2f}/人"
                            ),
                        }
                    )
                if oid not in anomalous_option_ids:
                    anomalous_option_ids.append(oid)

            if max_cpu_cap is not None and implied_cac > max_cpu_cap:
                ratio = implied_cac / max(1e-6, unit_val_ref or max_cpu_cap)
                findings.append(
                    {
                        "option_id": oid,
                        "code": "excessive_shadow_price",
                        "severity": "warning" if allow_subsidy else "blocking",
                        "implied_cost_per_unit_cny": round(implied_cac, 2),
                        "reference_unit_value_cny": round(unit_val_ref, 2) if unit_val_ref is not None else None,
                        "message": (
                            f"隐含单位成本异常：方案 {oid} 相当于每获取 1 单位增量花费 ¥{implied_cac:,.1f}"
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

    magnitude_anomaly = len(anomalous_option_ids) > 0
    if not magnitude_anomaly:
        anomaly_cause = "none"
    elif unit_mismatch_detected:
        anomaly_cause = "unit_mismatch"
    else:
        anomaly_cause = "optimistic_assumption_or_scale_mismatch"

    diagnostic_hints: list[str] = []
    if magnitude_anomaly and anomaly_cause == "optimistic_assumption_or_scale_mismatch":
        for fk, fval in (facts or {}).items():
            fk_low = str(fk).lower()
            if (
                ("uplift" in fk_low or fk_low.endswith("_pct"))
                and isinstance(fval, (int, float))
                and not isinstance(fval, bool)
                and 1.0 <= float(fval) <= 5.0
            ):
                fv = float(fval)
                diagnostic_hints.append(
                    f"您填报的「{fk}」为 +{fv * 100:g}%（总量将增至 {1 + fv:g} 倍）；"
                    f"若本意是「提升至原基线的 {fv * 100:g}%（即净增 +{(fv - 1.0) * 100:g}%）」，请改为填写 {(fv - 1.0) * 100:g}%"
                )
        raw_base = facts.get("baseline_metric")
        raw_budget = facts.get("action_budget_cny")
        if (
            isinstance(raw_base, (int, float))
            and not isinstance(raw_base, bool)
            and float(raw_base) >= 100_000
            and isinstance(raw_budget, (int, float))
            and not isinstance(raw_budget, bool)
            and float(raw_budget) > 0
            and float(raw_budget) / float(raw_base) < 0.5
        ):
            diagnostic_hints.append(
                f"当前预算（¥{float(raw_budget):,.0f}）相对高基数全盘指标（{float(raw_base):,.0f}）较小，"
                "请确认是否应将基线缩小为活动实际覆盖时段/区域的客流量，或相应下调全盘预期增幅"
            )

    if magnitude_anomaly:
        if anomaly_cause == "unit_mismatch":
            summary = (
                f"疑似输入单位错配或量级异常：方案 {'、'.join(anomalous_option_ids)} 触发 10 倍基线放大或极端 ROI 红线，"
                "已拦截推荐并要求核对输入单位。"
            )
        else:
            summary = (
                f"商业假设过乐观或预算与基线量级不匹配：方案 {'、'.join(anomalous_option_ids)} 的隐含获客成本过低或 ROI 超过 100 倍上限，"
                "已拦截推荐并要求核对预期增幅与覆盖基线。"
            )
    elif dominated_option_ids:
        summary = (
            f"经济学理智门禁拦截 {len(dominated_option_ids)} 个负回报或单位成本畸高方案（{'、'.join(dominated_option_ids)}），已防止亏本方案击败维持现状。"
        )
    elif findings and allow_subsidy:
        summary = "已按战略补贴模式放行负净回报试算方案，请重点核对投入上限与预期效果。"
    else:
        summary = "全部候选方案通过经济学支配性、隐含成本与量级理智检验。"

    return {
        "passed": len(dominated_option_ids) == 0 and not magnitude_anomaly,
        "magnitude_anomaly": magnitude_anomaly,
        "anomaly_cause": anomaly_cause,
        "anomalous_option_ids": anomalous_option_ids,
        "diagnostic_hints": diagnostic_hints,
        "allow_negative_roi_subsidy": allow_subsidy,
        "dominated_option_ids": dominated_option_ids,
        "findings": findings,
        "summary": summary,
    }


__all__ = [
    "DecisionRole",
    "DimensionKind",
    "classify_metric_decisionability",
    "infer_dimension",
    "run_economic_sanity_audit",
    "validate_formula_dimensions",
]
