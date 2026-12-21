"""可挂载的假设推演合理性检查规则包（`decision.plausibility`，纯内核零 `app.*` 依赖）。

取代旧版“只查钱、硬编码键名”的单一经济学告警，改为按量纲与目标自动挂载的多规则包：
1. `general`（总是触发）：计数不为负、有界比率在 [0, 1] 之间、`max(expr, 0)` 截断失真预警；
2. `capacity`（产能/利用率指标出现时触发）：利用率超过 100% 预警、计划产出超物理产能上限预警；
3. `conservation`（模型声明 `part_of` 守恒关系时触发）：分项之和与总量偏差超 1% 预警；
4. `economics`（存在货币类目标或指标时触发）：负回报被支配预警、单期净回报超投入 3 倍虚高告警、模式匹配隐含获客成本告警。

外部行业包（制造、零售、医疗、物流等）可通过 `register_plausibility_rule(...)` 注册自定义规则，无需修改内核。
"""
from __future__ import annotations

import ast
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from agentlab_harness.decision.constraints import ConstraintSyntaxError, evaluate_expression
from agentlab_harness.decision.model import (
    OptionDef,
    Parameter,
    PlausibilityFinding,
    UiMetricSpec,
    WorksheetObjective,
)
from agentlab_harness.decision.semantics import DimensionKind, infer_dimension


@dataclass
class PlausibilityContext:
    """传递给每条合理性检查规则的完整推演上下文。"""

    parameters: list[Parameter]
    param_values: Mapping[str, float]
    options: list[OptionDef]
    formulas: Mapping[str, str]
    per_option: Mapping[str, Mapping[str, float]]
    objectives: list[WorksheetObjective] = field(default_factory=list)
    ui_metrics: list[UiMetricSpec] = field(default_factory=list)
    hard_constraints: list[str] = field(default_factory=list)
    part_of: Mapping[str, list[str]] = field(default_factory=dict)
    baseline_option_id: str | None = None


PlausibilityRuleFn = Callable[[PlausibilityContext], list[PlausibilityFinding]]


@dataclass
class _RuleEntry:
    name: str
    pack: str
    fn: PlausibilityRuleFn


_LOCK = threading.RLock()
_RULES: dict[str, _RuleEntry] = {}


def register_plausibility_rule(name: str, fn: PlausibilityRuleFn, *, pack: str = "custom") -> None:
    """注册一条可挂载的合理性检查规则（同名覆盖）。"""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("规则名称不能为空")
    with _LOCK:
        _RULES[clean_name] = _RuleEntry(name=clean_name, pack=str(pack or "custom").strip(), fn=fn)


def unregister_plausibility_rule(name: str) -> bool:
    """注销指定名称的合理性检查规则。"""
    with _LOCK:
        return _RULES.pop(str(name or "").strip(), None) is not None


def list_plausibility_rules() -> list[dict[str, str]]:
    """列出全部已注册的合理性检查规则及其所属规则包。"""
    with _LOCK:
        return [{"name": r.name, "pack": r.pack} for r in _RULES.values()]


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

_DELTA_COUNT_TOKENS = ("delta", "diff", "net_", "change", "gap", "shortfall", "incremental", "saving", "variance", "slack")
_BOUNDED_RATE_TOKENS = (
    "yield",
    "defect",
    "scrap",
    "otif",
    "on_time",
    "pass_rate",
    "fill_rate",
    "retention",
    "churn",
    "conversion",
    "share",
    "occupancy",
    "availability",
    "oee",
    "quality_rate",
    "performance_rate",
    "sla",
    "service_level",
    "良率",
    "合格率",
    "不良率",
    "报废率",
    "准时",
    "留存",
    "流失",
    "转化率",
    "占比",
    "份额",
    "达标率",
)
_UNBOUNDED_RATE_TOKENS = ("roi", "return", "uplift", "growth", "lift", "change", "delta", "diff", "multiple")
_UTILIZATION_TOKENS = ("utilization", "util_rate", "load_rate", "capacity_usage", "capacity_load", "利用率", "负荷率", "稼动率", "产能负荷")
_CAPACITY_OUTPUT_TOKENS = ("planned_output", "required_output", "target_output", "production_qty", "output_qty", "scheduled_qty")
_CAPACITY_LIMIT_TOKENS = ("max_capacity", "capacity_limit", "available_capacity", "effective_capacity", "line_capacity")

_SPEND_EXCLUDE_TOKENS = ("unit_cost", "cost_per_", "spend_per_", "cost_saving", "cost_reduction", "unit_bom", "per_person", "per_unit", "per_hour")
_SPEND_MATCH_TOKENS = ("cost", "spend", "investment", "outflow", "budget", "capex", "opex")
_NET_VALUE_MATCH_TOKENS = ("net_value", "net_profit", "net_contribution", "profit_after", "incremental_profit", "net_benefit")


def _metric_meta_map(ctx: PlausibilityContext) -> dict[str, UiMetricSpec]:
    return {m.key: m for m in ctx.ui_metrics}


def _metric_label(ctx: PlausibilityContext, key: str) -> str:
    meta = _metric_meta_map(ctx).get(key)
    if meta and meta.label:
        return meta.label
    for o in ctx.objectives:
        if o.key == key and o.label:
            return o.label
    return key


def _metric_dim(ctx: PlausibilityContext, key: str) -> DimensionKind:
    meta = _metric_meta_map(ctx).get(key)
    if meta:
        if meta.format == "currency_cny":
            return "currency"
        if meta.format == "percent":
            return "rate"
        if meta.format == "days":
            return "duration"
        return infer_dimension(unit=meta.unit, key=key, label=meta.label)
    for o in ctx.objectives:
        if o.key == key:
            return infer_dimension(unit=o.unit, key=key, label=o.label)
    return infer_dimension(key=key)


def _extract_zero_floor_clamps(expr: str) -> list[str]:
    """从公式 AST 中提取 `max(sub_expr, 0)` / `max(0, sub_expr)` 形式的截断内表达式。"""
    found: list[str] = []
    try:
        tree = ast.parse(str(expr or "").strip(), mode="eval")
    except SyntaxError:
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "max" and len(node.args) == 2:
            a, b = node.args
            a_zero = isinstance(a, ast.Constant) and isinstance(a.value, (int, float)) and not isinstance(a.value, bool) and float(a.value) == 0.0
            b_zero = isinstance(b, ast.Constant) and isinstance(b.value, (int, float)) and not isinstance(b.value, bool) and float(b.value) == 0.0
            if a_zero and not b_zero:
                found.append(ast.unparse(b))
            elif b_zero and not a_zero:
                found.append(ast.unparse(a))
    return found


def _is_utilization_metric(key: str, label: str) -> bool:
    hay = f"{key} {label}".lower()
    return any(tok in hay for tok in _UTILIZATION_TOKENS)


def _pick_spend_metric(pm: Mapping[str, float]) -> tuple[str | None, float | None]:
    scored: list[tuple[int, str, float]] = []
    for k, raw in pm.items():
        if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
            continue
        kl = k.lower()
        if any(ex in kl for ex in _SPEND_EXCLUDE_TOKENS):
            continue
        if not any(tok in kl for tok in _SPEND_MATCH_TOKENS):
            continue
        prio = 0
        if any(p in kl for p in ("total_", "monthly_", "action_", "campaign_", "promo_", "incremental_")):
            prio += 2
        if kl.endswith("_cny") or "budget" in kl or "spend" in kl or "investment" in kl:
            prio += 1
        scored.append((prio, k, float(raw)))
    if not scored:
        return None, None
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored[0][1], scored[0][2]


def _pick_net_value_metric(pm: Mapping[str, float]) -> tuple[str | None, float | None]:
    for k, raw in pm.items():
        if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
            continue
        kl = k.lower()
        if any(tok in kl for tok in _NET_VALUE_MATCH_TOKENS):
            return k, float(raw)
    return None, None


# ---------------------------------------------------------------------------
# 内置 4 套规则包
# ---------------------------------------------------------------------------


def _rule_general_bounds_and_clamps(ctx: PlausibilityContext) -> list[PlausibilityFinding]:
    """通用规则包：非负计数、有界比率 [0, 1]、`max(..., 0)` 截断失真预警。"""
    findings: list[PlausibilityFinding] = []
    meta_map = _metric_meta_map(ctx)

    # 1. 计数不为负 & 有界比率在 [0, 1]
    for opt in ctx.options:
        oid = opt.option_id
        pm = ctx.per_option.get(oid, {})
        for mk, raw in pm.items():
            if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
                continue
            val = float(raw)
            kl = mk.lower()
            label = _metric_label(ctx, mk)
            dim = _metric_dim(ctx, mk)

            # 计数类指标（排除差值/净增/缺口类）不得为负
            if dim == "count" and not any(tok in kl for tok in _DELTA_COUNT_TOKENS) and val < -1e-6:
                findings.append(
                    PlausibilityFinding(
                        rule_pack="general",
                        code="negative_count",
                        severity="warning",
                        option_id=oid,
                        metric_key=mk,
                        message=f"方案 {oid} 的计数指标「{label}」出现负值（{val:,.2f}），请检查公式口径。",
                    )
                )

            # 有界比率须在 [0, 1]（排除利用率——由 capacity 包专门报，以及 ROI/增长率等无界比率）
            if _is_utilization_metric(mk, label):
                continue
            is_bounded_rate = any(tok in f"{kl} {label}".lower() for tok in _BOUNDED_RATE_TOKENS)
            is_unbounded = any(tok in kl for tok in _UNBOUNDED_RATE_TOKENS)
            if is_bounded_rate and not is_unbounded:
                if val < -1e-6 or val > 1.0001:
                    findings.append(
                        PlausibilityFinding(
                            rule_pack="general",
                            code="rate_out_of_bounds",
                            severity="warning",
                            option_id=oid,
                            metric_key=mk,
                            message=f"方案 {oid} 的比率指标「{label}」为 {val * 100:.1f}%（超出 0%～100% 合理范围），请核查公式或单位。",
                        )
                    )
            elif (dim == "rate" or (mk in meta_map and meta_map[mk].format == "percent")) and not is_unbounded:
                if "margin" in kl and val > 1.0001:
                    findings.append(
                        PlausibilityFinding(
                            rule_pack="general",
                            code="rate_out_of_bounds",
                            severity="warning",
                            option_id=oid,
                            metric_key=mk,
                            message=f"方案 {oid} 的「{label}」超过 100%（当前 {val * 100:.1f}%），请检查分子分母或是否重复乘了 100。",
                        )
                    )

    # 2. `max(expr, 0)` 截断失真检查（当前值 + 单参数区间边界）
    reported_clamps: set[tuple[str, str]] = set()
    ref_opt = next((o for o in ctx.options if not o.is_baseline), ctx.options[0] if ctx.options else None)
    for mk, expr in ctx.formulas.items():
        clamps = _extract_zero_floor_clamps(expr)
        if not clamps:
            continue
        for sub_expr in clamps:
            # 当前参数点检查
            triggered_now = False
            for opt in ctx.options:
                env = {**ctx.param_values, **opt.levers, **ctx.per_option.get(opt.option_id, {})}
                try:
                    raw_sub = float(evaluate_expression(sub_expr, env))
                except (KeyError, ConstraintSyntaxError, TypeError, ValueError):
                    continue
                if math.isfinite(raw_sub) and raw_sub < -1e-6:
                    key_sig = (mk, "current")
                    if key_sig not in reported_clamps:
                        reported_clamps.add(key_sig)
                        findings.append(
                            PlausibilityFinding(
                                rule_pack="general",
                                code="clamp_floor_triggered",
                                severity="warning",
                                option_id=opt.option_id,
                                metric_key=mk,
                                message=(
                                    f"公式 `{mk}` 中的截断项（{sub_expr}）在当前参数下为负值（{raw_sub:,.2f}）并被截为 0，"
                                    "说明拆分口径在当前取值下已失真，请核对分子/总量口径。"
                                ),
                            )
                        )
                    triggered_now = True
                    break

            if triggered_now or ref_opt is None:
                continue

            # 参数区间边界检查：若拖动某个参数到上下界会触发截断，提前告知用户
            for param in ctx.parameters:
                if param.key not in sub_expr and not any(param.key in f_expr for f_expr in ctx.formulas.values()):
                    continue
                lo, hi = float(param.range[0]), float(param.range[1])
                for bound_val in (lo, hi):
                    test_env: dict[str, Any] = {**ctx.param_values, param.key: bound_val, **ref_opt.levers}
                    # 顺序求值前序公式，直到 mk 之前
                    for fk, fexpr in ctx.formulas.items():
                        if fk == mk:
                            break
                        try:
                            fv = float(evaluate_expression(fexpr, test_env))
                            if math.isfinite(fv):
                                test_env[fk] = fv
                        except Exception:  # noqa: BLE001
                            break
                    try:
                        raw_sub = float(evaluate_expression(sub_expr, test_env))
                    except Exception:  # noqa: BLE001
                        continue
                    if math.isfinite(raw_sub) and raw_sub < -1e-6:
                        key_sig = (mk, param.key)
                        if key_sig not in reported_clamps:
                            reported_clamps.add(key_sig)
                            findings.append(
                                PlausibilityFinding(
                                    rule_pack="general",
                                    code="clamp_floor_at_bound",
                                    severity="info",
                                    metric_key=mk,
                                    message=(
                                        f"当「{param.label}」调整到区间边界（{bound_val:g}{param.unit}）时，"
                                        f"公式 `{mk}` 会触及 0 截断（内项 {raw_sub:,.1f}），模型拆分在该边界附近会失效。"
                                    ),
                                )
                            )
                        break

    return findings


def _rule_capacity_and_utilization(ctx: PlausibilityContext) -> list[PlausibilityFinding]:
    """产能/利用率规则包：利用率超 100%、计划产量超可用产能。"""
    findings: list[PlausibilityFinding] = []
    has_cap_context = any(
        _is_utilization_metric(k, _metric_label(ctx, k))
        or any(tok in f"{k} {_metric_label(ctx, k)}".lower() for tok in ("产能", "负荷", "稼动", "utilization", "capacity", "takt"))
        for k in list(ctx.formulas.keys()) + [p.key for p in ctx.parameters]
    )
    if not has_cap_context:
        return findings

    for opt in ctx.options:
        oid = opt.option_id
        pm = ctx.per_option.get(oid, {})
        env = {**ctx.param_values, **opt.levers, **pm}

        # 1. 利用率 > 100%
        for mk, raw in pm.items():
            if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
                continue
            label = _metric_label(ctx, mk)
            if _is_utilization_metric(mk, label):
                val = float(raw)
                pct = val * 100.0 if val <= 5.0 else val
                if val > 1.0001:
                    findings.append(
                        PlausibilityFinding(
                            rule_pack="capacity",
                            code="utilization_over_100pct",
                            severity="warning",
                            option_id=oid,
                            metric_key=mk,
                            message=f"方案 {oid} 的「{label}」达到 {pct:.1f}%，超过 100% 物理产能上限，建议核查排产负荷或添加硬约束。",
                        )
                    )

        # 2. 计划产出 > 可用产能上限（若同时存在两类字段）
        out_k = next((k for k in _CAPACITY_OUTPUT_TOKENS if k in env and isinstance(env[k], (int, float))), None)
        cap_k = next((k for k in _CAPACITY_LIMIT_TOKENS if k in env and isinstance(env[k], (int, float))), None)
        if out_k and cap_k:
            out_v = float(env[out_k])
            cap_v = float(env[cap_k])
            if cap_v > 0 and out_v > cap_v * 1.0001:
                findings.append(
                    PlausibilityFinding(
                        rule_pack="capacity",
                        code="output_exceeds_capacity",
                        severity="warning",
                        option_id=oid,
                        metric_key=out_k,
                        message=(
                            f"方案 {oid} 的计划产出（{out_v:,.1f}）超过可用产能上限（{cap_v:,.1f}），"
                            "超出物理承载能力，请确认是否需外协、加班或补加硬约束。"
                        ),
                    )
                )

    return findings


def _rule_conservation(ctx: PlausibilityContext) -> list[PlausibilityFinding]:
    """守恒规则包：若工作表声明了 `part_of`，核验各部分之和等于总量（容差 1%）。"""
    if not ctx.part_of:
        return []
    findings: list[PlausibilityFinding] = []
    for total_key, part_keys in ctx.part_of.items():
        if not part_keys:
            continue
        for opt in ctx.options:
            env = {**ctx.param_values, **opt.levers, **ctx.per_option.get(opt.option_id, {})}
            if total_key not in env or not all(pk in env for pk in part_keys):
                continue
            try:
                total_v = float(env[total_key])
                parts_sum = sum(float(env[pk]) for pk in part_keys)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(total_v) and math.isfinite(parts_sum)):
                continue
            tol = max(1e-6, abs(total_v) * 0.01)
            if abs(parts_sum - total_v) > tol:
                findings.append(
                    PlausibilityFinding(
                        rule_pack="conservation",
                        code="conservation_mismatch",
                        severity="warning",
                        option_id=opt.option_id,
                        metric_key=total_key,
                        message=(
                            f"方案 {opt.option_id} 守恒校核偏差：{' + '.join(part_keys)} 之和为 {parts_sum:,.2f}，"
                            f"与总量 `{total_key}`（{total_v:,.2f}）不相等（超过 1% 容差）。"
                        ),
                    )
                )
    return findings


def _rule_economics(ctx: PlausibilityContext) -> list[PlausibilityFinding]:
    """经济学规则包（仅当存在货币类目标或结果指标时触发）：负回报被支配、单期回报异常虚高、隐含单位成本畸高。"""
    has_currency = any(
        _metric_dim(ctx, o.key) == "currency" for o in ctx.objectives
    ) or any(
        _metric_dim(ctx, k) == "currency" for k in ctx.formulas
    )
    if not has_currency:
        return []

    findings: list[PlausibilityFinding] = []
    base_metrics = ctx.per_option.get(ctx.baseline_option_id or "", {}) if ctx.baseline_option_id else {}

    # 可选单单位参考价值，用于隐含单位成本审计
    unit_val_ref: float | None = None
    for p in ctx.parameters:
        if p.resolved_dimension() == "unit_value" and ctx.param_values.get(p.key, 0.0) > 0:
            unit_val_ref = float(ctx.param_values[p.key])
            break

    for opt in ctx.options:
        if opt.is_baseline:
            continue
        oid = opt.option_id
        pm = ctx.per_option.get(oid, {})
        spend_k, spend_v = _pick_spend_metric(pm)
        net_k, net_v = _pick_net_value_metric(pm)

        if spend_k and spend_v is not None and spend_v > 0 and net_k and net_v is not None:
            base_net = float(base_metrics.get(net_k, 0.0))
            net_gain = net_v - base_net

            # 1. 花钱倒贴（负净回报被维持现状支配）
            if net_gain < -1e-6:
                findings.append(
                    PlausibilityFinding(
                        rule_pack="economics",
                        code="negative_roi_dominated",
                        severity="warning",
                        option_id=oid,
                        metric_key=net_k,
                        message=(
                            f"方案 {oid} 投入 ¥{spend_v:,.0f}，预计净收益 ¥{net_v:,.0f}"
                            f"（较维持现状净亏 ¥{abs(net_gain):,.0f}），属于经济负回报方案。"
                        ),
                    )
                )

            # 2. 单期净回报超投入 3 倍 → 提醒核查归属口径/转化率/隐性成本
            roi_multiple = net_gain / spend_v
            if roi_multiple > 3.0:
                findings.append(
                    PlausibilityFinding(
                        rule_pack="economics",
                        code="excessive_roi_multiple",
                        severity="warning",
                        option_id=oid,
                        metric_key=net_k,
                        message=(
                            f"方案 {oid} 单期净回报达到投入的 {roi_multiple:.1f} 倍"
                            f"（投入 ¥{spend_v:,.0f}，较基线净增 ¥{net_gain:,.0f}），明显高于常规商业回报区间；"
                            "请重点核查：① 收益归属口径（运营方净分成 vs 商户全额营收）；"
                            "② 实际消费转化率；③ 是否遗漏人力、折旧或执行隐性成本。"
                        ),
                    )
                )

        # 3. 隐含单位获取成本畸高（> 参考单单位价值 2 倍）
        if spend_k and spend_v is not None and spend_v > 0 and unit_val_ref is not None:
            inc_vol: float | None = None
            inc_key: str | None = None
            for mk, raw in pm.items():
                if _metric_dim(ctx, mk) == "count" and isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    kl = mk.lower()
                    if any(t in kl for t in ("incremental", "delta", "gain", "added")):
                        inc_vol = float(raw)
                        inc_key = mk
                        break
                    base_v = float(base_metrics.get(mk, 0.0))
                    if float(raw) - base_v > 1e-6:
                        inc_vol = float(raw) - base_v
                        inc_key = mk
                        break
            if inc_vol is not None and inc_vol > 1e-6:
                implied_cpu = spend_v / inc_vol
                if implied_cpu > unit_val_ref * 2.0:
                    ratio = implied_cpu / unit_val_ref
                    findings.append(
                        PlausibilityFinding(
                            rule_pack="economics",
                            code="excessive_shadow_price",
                            severity="warning",
                            option_id=oid,
                            metric_key=inc_key,
                            message=(
                                f"方案 {oid} 隐含单位获取成本 ¥{implied_cpu:,.1f}，"
                                f"达到参考单位价值（¥{unit_val_ref:,.1f}）的 {ratio:.1f} 倍，投入产出偏低。"
                            ),
                        )
                    )

    return findings


def _register_builtin_rules() -> None:
    register_plausibility_rule("general.bounds_and_clamps", _rule_general_bounds_and_clamps, pack="general")
    register_plausibility_rule("capacity.utilization_and_limit", _rule_capacity_and_utilization, pack="capacity")
    register_plausibility_rule("conservation.part_of", _rule_conservation, pack="conservation")
    register_plausibility_rule("economics.roi_and_dominance", _rule_economics, pack="economics")


_register_builtin_rules()


def run_plausibility_checks(ctx: PlausibilityContext) -> list[PlausibilityFinding]:
    """顺序运行全部已注册合理性检查规则并返回去重后的告警列表。"""
    with _LOCK:
        entries = list(_RULES.values())
    all_findings: list[PlausibilityFinding] = []
    seen_msgs: set[str] = set()
    for entry in entries:
        try:
            items = entry.fn(ctx)
        except Exception:  # noqa: BLE001
            continue
        for item in items:
            if item.message and item.message not in seen_msgs:
                seen_msgs.add(item.message)
                all_findings.append(item)
    return all_findings


__all__ = [
    "PlausibilityContext",
    "PlausibilityFinding",
    "PlausibilityRuleFn",
    "list_plausibility_rules",
    "register_plausibility_rule",
    "run_plausibility_checks",
    "unregister_plausibility_rule",
]
