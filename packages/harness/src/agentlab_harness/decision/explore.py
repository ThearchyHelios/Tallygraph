"""路径 A：假设推演工作表（`decision.explore`，纯内核零 `app.*` 依赖）。

针对开放式经营目标（如「如何才能够提升客流量」）或尚无企业受管模型的探索性问题：
1. **严格区分来源**：来自问数快照或受管口径的数值标为 `provenance="measured"`，LLM 建议或默认值一律标为
   `provenance="assumption"`（禁止 LLM 伪造 `measured`）；
2. **确定性单点 + 单因素敏感性（龙卷风）+ 盈亏平衡临界点**：毫秒级同步计算，不跑蒙特卡洛、不进审批写回；
3. **指出“决定结论的假设”**：明确列出哪些假设变动会让最优方案翻转，提示决策者先补充哪几项真实数据；
4. **构建者一键升级**：支持把验证好的工作表升级为受管 `DecisionModel` 草稿，绑定真实数据源与审批流后进入路径 B。
"""
from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from agentlab_harness.decision.constraints import ConstraintSyntaxError, evaluate_expression, validate_expression_ast
from agentlab_harness.decision.model import (
    BreakEven,
    DecisionModel,
    ExploreResult,
    FactDef,
    OptionDef,
    Parameter,
    TornadoBar,
    UiMetricSpec,
    Worksheet,
)
from agentlab_harness.decision.ports import DecisionPorts, TurnContext, get_decision_ports
from agentlab_harness.decision.schema import ObjectiveSpec, utc_iso
from agentlab_harness.decision.semantics import (
    DimensionKind,
    classify_metric_decisionability,
    infer_dimension,
    run_economic_sanity_audit,
    validate_formula_dimensions,
)

_WORKSHEET_SYSTEM_PROMPT = (
    "你是企业决策智能假设推演架构师。请把用户的开放式经营问题和已查证的实测数据，"
    "转化为一份结构清晰、可由确定性 AST 引擎求值的假设推演工作表 JSON。\n"
    "硬性铁律：\n"
    "1. 紧扣用户的真实业务领域、计量单位与已查证数据，严禁跨量纲加减（例如禁止把「人」和「元」直接相加）。\n"
    "2. 若上下文已给出 `measured_parameters`，务必在公式中直接复用它们的 `key`；你在 `assumption_parameters` 中提出的任何估算数字一律视为参考假设。\n"
    "3. `options` 给出 3 个具体可行行动方案，最后一个必须 `is_baseline=true`（维持现状），所有 `levers` 为有限数字。\n"
    "4. `formulas` 只用扁平变量名（`measured_parameters`、`assumption_parameters`、`option.levers` 的键，或前序公式已定义的指标名），"
    "仅使用 `+ - * /` 和 `min max abs round clip` 函数，严禁点号属性访问。\n"
    "5. `outcome_key` 必须是 `formulas` 中最核心的单一结果指标键（越大越好，如 `net_value_cny` 或 `estimated_net_value_cny`）。\n"
    "6. `action_title` 必须是简洁明确的中文经营行动目标（10～36 字）：若原 `problem` 是纯查数问句（如「昨天客流量是多少」「上月与本月差异」），"
    "务必结合上下文实测指标改写为可推演的行动目标（例如「如何提升门店日均客流量」）；若原问题已是行动目标则精炼保留。\n"
    "7. 只输出单个合法 JSON 对象，不附带额外解释。"
)

_ACTION_GOAL_TOKENS = (
    "如何",
    "怎么",
    "怎样",
    "提升",
    "提高",
    "降低",
    "减少",
    "优化",
    "改进",
    "改善",
    "增长",
    "拉新",
    "复购",
    "留存",
    "降本",
    "增效",
    "应对",
    "决策",
    "方案",
    "策略",
    "权衡",
    "分配",
    "定价",
    "报价",
    "促销",
    "排产",
    "处置",
    "是否",
    "要不要",
    "值得",
)


def _extract_metric_subject(param: Parameter) -> str:
    label = str(param.label or "").strip()
    if label.startswith("实测基线（") and label.endswith("）"):
        label = label[5:-1].strip()
    elif label.startswith("基准") and len(label) > 2:
        label = label[2:].strip()
    return label or param.key


def _rewrite_lookup_problem_to_action_title(
    raw_problem: str,
    *,
    measured_params: list[Parameter],
    turn: TurnContext | None,
) -> str:
    """当问题来自问数查数轮次且本身不是行动目标时，改写为清晰的经营行动推演标题。"""
    clean = str(raw_problem or "").strip()
    if not clean:
        if measured_params:
            return f"围绕「{_extract_metric_subject(measured_params[0])}」的经营提升行动推演"
        return "经营行动方案假设推演"
    if turn is None or any(tok in clean for tok in _ACTION_GOAL_TOKENS):
        return clean
    if measured_params:
        subj = _extract_metric_subject(measured_params[0])
        return f"围绕「{subj}」的经营提升与优化行动推演"
    trimmed = clean.rstrip("？?。！! ")[:28]
    return f"围绕「{trimmed}」的经营改进方案推演"


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    try:
        f = float(str(val).strip().replace(",", ""))
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _default_range(value: float, dim: DimensionKind) -> tuple[float, float]:
    if dim == "rate":
        lo = max(-0.5, round(value - max(0.05, abs(value) * 0.6), 4))
        hi = min(1.5, round(value + max(0.08, abs(value) * 0.8), 4))
        if hi <= lo:
            hi = round(lo + 0.1, 4)
        return (lo, hi)
    if value <= 0:
        span = max(10.0, abs(value) * 0.5)
        return (round(value - span, 4), round(value + span, 4))
    lo = round(value * 0.5, 4)
    hi = round(value * 1.5, 4)
    if hi <= lo:
        hi = round(lo + 1.0, 4)
    return (lo, hi)


def _parse_explicit_budget(problem: str) -> float | None:
    if not problem:
        return None
    m = re.search(r"(?:预算|投入|成本|花费|费用)[^0-9]{0,8}(\d+(?:\.\d+)?)\s*(万|千|元)?", problem)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or ""
    if unit == "万":
        return num * 10000.0
    if unit == "千":
        return num * 1000.0
    return num


def _is_currency_dim(dim: DimensionKind, unit: str) -> bool:
    if dim == "currency":
        return True
    u = str(unit or "").lower()
    return any(tok in u for tok in ("元", "万元", "cny", "rmb", "usd", "$", "¥")) and "/" not in u and "每" not in u


async def _collect_measured_parameters(
    problem: str,
    *,
    turn: TurnContext | None,
    ports: DecisionPorts,
) -> tuple[list[Parameter], list[str]]:
    """只从 FactSource / CatalogPort 采集有据可查的实测参数（绝不编造）。"""
    principal = ports.current_principal()
    measured: list[Parameter] = []
    seen_keys: set[str] = set()
    notes: list[str] = []

    # 1. 从问数轮次查询快照中提取可决策数值列
    if turn is not None:
        for h in turn.numeric_highlights[:4]:
            col = str(h.get("column") or "").strip()
            if not col:
                continue
            cls = classify_metric_decisionability(key=col, name=col)
            if not cls["actionable"]:
                notes.append(f"问数快照列「{col}」判定为系统观测计数，未引入为优化基线。")
                continue
            val = _safe_float(h.get("mean") if int(h.get("count") or 0) > 1 else h.get("latest"))
            if val is None or val <= 0:
                continue
            key = "baseline_metric" if "baseline_metric" not in seen_keys else re.sub(r"[^a-z0-9_]", "_", col.lower())[:32]
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            dim = infer_dimension(key=col, label=col)
            unit = "元" if dim == "currency" else ("%" if dim == "rate" else ("人" if any(k in col.lower() for k in ("footfall", "visitor", "people", "guest", "user")) else ""))
            src_name = str(h.get("source") or "问数查询").strip()
            measured.append(
                Parameter(
                    key=key,
                    label=f"实测基线（{col}）",
                    unit=unit,
                    value=round(val, 4),
                    provenance="measured",
                    source=f"问数轮次 {turn.turn_id[:8]} · {src_name}.{col}",
                    range=_default_range(val, dim),
                    dimension=dim,
                    note=f"来自问数快照近 {int(h.get('count') or 1)} 期实测均值",
                )
            )
            if len(measured) >= 2:
                break

    # 2. 尝试匹配受管语义指标（优先问数轮次匹配到的可决策指标，其次按问题词命中）
    try:
        all_metrics = await ports.catalog.list_metrics(principal=principal)
    except Exception:  # noqa: BLE001
        all_metrics = []

    candidate_keys: list[str] = []
    if turn is not None:
        for m in turn.matched_metrics:
            if isinstance(m, Mapping) and m.get("actionable", True) and m.get("key"):
                mk = str(m["key"])
                if mk not in candidate_keys:
                    candidate_keys.append(mk)

    q_low = problem.lower()
    if q_low and len(candidate_keys) < 2:
        for m in all_metrics:
            if not m.actionable or m.key in candidate_keys:
                continue
            tokens = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in m.aliases]]
            if any(t and len(t) >= 2 and t in q_low for t in tokens):
                candidate_keys.append(m.key)
                if len(candidate_keys) >= 2:
                    break

    for mk in candidate_keys[:2]:
        try:
            hist = await ports.catalog.get_metric_history(mk, limit=60, principal=principal)
        except Exception:  # noqa: BLE001
            hist = None
        if hist is None or not hist.stats:
            continue
        st = hist.stats
        val = _safe_float(st.get("mean") if int(st.get("count") or 0) >= 2 else st.get("latest"))
        if val is None or val <= 0:
            continue
        dim = infer_dimension(unit=hist.unit, key=hist.key, label=hist.name)
        target_key = "baseline_metric"
        if target_key in seen_keys:
            # 受管口径优先覆盖同位置问数快照基线（带真实单位和名称）
            if measured and measured[0].key == "baseline_metric" and measured[0].source.startswith("问数轮次"):
                measured[0] = Parameter(
                    key="baseline_metric",
                    label=f"基准{hist.name}",
                    unit=hist.unit,
                    value=round(val, 4),
                    provenance="measured",
                    source=f"受管口径「{hist.name}」（metric://{hist.key}）",
                    range=_default_range(val, dim),
                    dimension=dim,
                    note=f"近 {int(st.get('count') or 1)} 期实测均值",
                )
                notes.append(f"已绑定受管口径「{hist.name}」（metric://{hist.key}）作为实测基线。")
                continue
            target_key = re.sub(r"[^a-z0-9_]", "_", hist.key.lower())[:32]
            if not target_key or target_key in seen_keys:
                continue
        seen_keys.add(target_key)
        measured.append(
            Parameter(
                key=target_key,
                label=f"基准{hist.name}",
                unit=hist.unit,
                value=round(val, 4),
                provenance="measured",
                source=f"受管口径「{hist.name}」（metric://{hist.key}）",
                range=_default_range(val, dim),
                dimension=dim,
                note=f"近 {int(st.get('count') or 1)} 期实测均值",
            )
        )
        notes.append(f"已绑定受管口径「{hist.name}」（metric://{hist.key}）作为实测基线。")

    return measured, notes


def _validate_worksheet_draft(
    parsed: Any,
    *,
    measured_params: list[Parameter],
) -> tuple[list[Parameter], list[OptionDef], dict[str, str], str, list[UiMetricSpec]] | None:
    """校验 LLM 生成的工作表草稿：强制保留实测来源、校验 AST 安全、量纲一致性与干跑可算性。"""
    if not isinstance(parsed, Mapping):
        return None
    raw_opts = parsed.get("options")
    raw_formulas = parsed.get("formulas")
    if not isinstance(raw_opts, list) or len(raw_opts) < 2 or not isinstance(raw_formulas, Mapping) or not raw_formulas:
        return None

    # 1. 组装参数：measured 参数不可被 LLM 篡改来源；LLM 提出的新参数一律标为 assumption("AI 建议值")
    params_by_key: dict[str, Parameter] = {p.key: p for p in measured_params}
    raw_assumps = parsed.get("assumption_parameters") or parsed.get("parameters") or []
    if isinstance(raw_assumps, list):
        for item in raw_assumps[:10]:
            if not isinstance(item, Mapping):
                continue
            key = re.sub(r"[^a-zA-Z0-9_]", "_", str(item.get("key") or "").strip())
            if not key or key[0].isdigit() or key in params_by_key:
                continue
            val = _safe_float(item.get("value"))
            if val is None:
                continue
            unit = str(item.get("unit") or "").strip()[:24]
            label = str(item.get("label") or key).strip()[:40]
            dim = infer_dimension(unit=unit, key=key, label=label)
            raw_rng = item.get("range")
            if isinstance(raw_rng, (list, tuple)) and len(raw_rng) == 2:
                lo, hi = _safe_float(raw_rng[0]), _safe_float(raw_rng[1])
                rng = (lo, hi) if (lo is not None and hi is not None and hi > lo) else _default_range(val, dim)
            else:
                rng = _default_range(val, dim)
            params_by_key[key] = Parameter(
                key=key,
                label=label,
                unit=unit,
                value=round(val, 4),
                provenance="assumption",
                source="AI 建议值",
                range=rng,
                dimension=dim,
                note=str(item.get("note") or "由模型建议的初始参考假设，请结合业务实际调整")[:140],
            )
    params = list(params_by_key.values())
    if not params:
        return None

    # 2. 解析方案并强制包含基线方案
    options: list[OptionDef] = []
    for idx, item in enumerate(raw_opts[:4], start=1):
        if not isinstance(item, Mapping):
            continue
        oid = str(item.get("option_id") or f"OPT-{idx}").strip()
        summary = str(item.get("summary") or f"方案 {oid}").strip()[:120]
        raw_levers = item.get("levers") or item.get("params") or {}
        levers: dict[str, float] = {}
        if isinstance(raw_levers, Mapping):
            for lk, lv in raw_levers.items():
                fv = _safe_float(lv)
                if fv is not None:
                    levers[str(lk).strip()] = round(fv, 6)
        trade_offs = [str(t).strip()[:160] for t in (item.get("trade_offs") or []) if str(t).strip()]
        options.append(
            OptionDef(
                option_id=oid,
                summary=summary,
                is_baseline=bool(item.get("is_baseline", False)),
                levers=levers,
                trade_offs=trade_offs,
            )
        )
    if len(options) < 2:
        return None
    if not any(o.is_baseline for o in options):
        options[-1].is_baseline = True

    # 3. 校验所有公式 AST 安全性与量纲一致性
    formulas: dict[str, str] = {}
    for mk, expr in raw_formulas.items():
        k = re.sub(r"[^a-zA-Z0-9_]", "_", str(mk).strip())
        e = str(expr or "").strip()
        if not k or not e:
            continue
        try:
            validate_expression_ast(e)
        except ConstraintSyntaxError:
            return None
        formulas[k] = e
    if not formulas:
        return None

    var_dims: dict[str, DimensionKind] = {p.key: p.resolved_dimension() for p in params}
    for o in options:
        for lk in o.levers:
            var_dims.setdefault(lk, infer_dimension(key=lk))
    dim_check = validate_formula_dimensions(formulas, var_dims)
    if not dim_check["ok"]:
        return None

    outcome_key = str(parsed.get("outcome_key") or "").strip()
    if outcome_key not in formulas:
        outcome_key = next(iter(formulas.keys()))

    # 4. 干跑试算：确保全部方案都能算出有限数字（不缺未定义变量）
    base_env = {p.key: p.value for p in params}
    for opt in options:
        env = {**base_env, **opt.levers}
        for fk, fexpr in formulas.items():
            try:
                val = float(evaluate_expression(fexpr, env))
                if not math.isfinite(val):
                    return None
                env[fk] = val
            except Exception:  # noqa: BLE001
                return None

    ui_metrics: list[UiMetricSpec] = []
    if isinstance(parsed.get("ui_metrics"), list):
        for item in parsed["ui_metrics"][:6]:
            if not isinstance(item, Mapping) or str(item.get("key") or "") not in formulas:
                continue
            fmt = str(item.get("format") or "number")
            if fmt not in ("number", "currency_cny", "percent", "days"):
                fmt = "number"
            direction = "minimize" if item.get("direction") == "minimize" else "maximize"
            ui_metrics.append(
                UiMetricSpec(
                    key=str(item["key"]),
                    label=str(item.get("label") or item["key"])[:32],
                    unit=str(item.get("unit") or "")[:16],
                    format=fmt,  # type: ignore[arg-type]
                    direction=direction,  # type: ignore[arg-type]
                )
            )
    if not ui_metrics:
        for fk in list(formulas.keys())[:4]:
            d = infer_dimension(key=fk)
            ui_metrics.append(
                UiMetricSpec(
                    key=fk,
                    label=fk,
                    unit="元" if d == "currency" else ("%" if d == "rate" else ""),
                    format="currency_cny" if d == "currency" else ("percent" if d == "rate" else "number"),
                    direction="minimize" if any(t in fk for t in ("cost", "spend", "loss")) else "maximize",
                )
            )

    return params, options, formulas, outcome_key, ui_metrics


def _build_honest_deterministic_worksheet(
    problem: str,
    *,
    measured_params: list[Parameter],
) -> tuple[list[Parameter], list[OptionDef], dict[str, str], str, list[UiMetricSpec]]:
    """无 LLM 或 LLM 校验失败时的诚实通用假设工作表（零演示关键词，严格尊重实测单位与量纲）。"""
    budget = _parse_explicit_budget(problem)
    primary = measured_params[0] if measured_params else None

    if primary is not None and not _is_currency_dim(primary.resolved_dimension(), primary.unit):
        base_val = max(1.0, primary.value)
        unit_label = primary.unit or "单位"
        ref_unit_val = 30.0
        ref_budget = budget if (budget is not None and budget > 0) else round(max(10000.0, min(500000.0, base_val * ref_unit_val * 0.08)), -2)
        params = [
            primary,
            Parameter(
                key="action_budget_cny",
                label="全量行动预算",
                unit="元",
                value=ref_budget,
                provenance="assumption",
                source="默认参考假设",
                range=(round(ref_budget * 0.3, 2), round(ref_budget * 2.0, 2)),
                dimension="currency",
                note="待业务补充实际计划投入预算",
            ),
            Parameter(
                key="target_uplift_pct",
                label="全量方案预期提升幅度",
                unit="%",
                value=0.15,
                provenance="assumption",
                source="默认参考假设",
                range=(0.02, 0.35),
                dimension="rate",
                note="待结合历史活动或实验数据校准",
            ),
            Parameter(
                key="unit_economic_value_cny",
                label=f"每单位增量商业价值",
                unit=f"元/{unit_label}",
                value=ref_unit_val,
                provenance="assumption",
                source="默认参考假设",
                range=(5.0, 120.0),
                dimension="unit_value",
                note="用于把非货币增量与投入预算折算到同一净收益口径",
            ),
        ]
        options = [
            OptionDef(
                option_id="OPT-1",
                summary="全面投入推进方案（100% 计划预算）",
                levers={"uplift_factor": 1.0, "budget_ratio": 1.0},
                trade_offs=["拉动上限最高，但对提升幅度与单客价值的假设最敏感"],
            ),
            OptionDef(
                option_id="OPT-2",
                summary="小步定向试点方案（55% 计划预算）",
                levers={"uplift_factor": 0.72, "budget_ratio": 0.55},
                trade_offs=["现金投入减半、试错成本更低，但绝对增量低于全量方案"],
            ),
            OptionDef(
                option_id="OPT-3",
                summary="维持现状不新增投入（基线方案）",
                is_baseline=True,
                levers={"uplift_factor": 0.0, "budget_ratio": 0.0},
                trade_offs=["零新增预算风险，但无法改善当前业务表现"],
            ),
        ]
        formulas = {
            "projected_metric": f"{primary.key} * (1 + target_uplift_pct * uplift_factor)",
            "incremental_metric": f"projected_metric - {primary.key}",
            "action_spend_cny": "action_budget_cny * budget_ratio",
            "estimated_net_value_cny": "incremental_metric * unit_economic_value_cny - action_spend_cny",
        }
        ui_metrics = [
            UiMetricSpec(key="estimated_net_value_cny", label="预计综合净贡献", unit="元", format="currency_cny", direction="maximize"),
            UiMetricSpec(key="projected_metric", label="预计目标指标", unit=unit_label, format="number", direction="maximize"),
            UiMetricSpec(key="incremental_metric", label="预计增量", unit=unit_label, format="number", direction="maximize"),
            UiMetricSpec(key="action_spend_cny", label="行动投入预算", unit="元", format="currency_cny", direction="minimize"),
        ]
        return params, options, formulas, "estimated_net_value_cny", ui_metrics

    # 货币基线或无实测数据时的通用商业收益推演工作表
    if primary is not None:
        base_rev_param = primary.model_copy(update={"key": "base_revenue"})
        base_rev = max(1000.0, primary.value)
    else:
        base_rev = 1_000_000.0
        base_rev_param = Parameter(
            key="base_revenue",
            label="基准周期营收/产出规模",
            unit="元",
            value=base_rev,
            provenance="assumption",
            source="默认参考假设",
            range=(base_rev * 0.5, base_rev * 1.8),
            dimension="currency",
            note="未绑定实测数据，请先替换为您的真实业务基线",
        )
    ref_inv = budget if (budget is not None and budget > 0) else round(base_rev * 0.08, -2)
    params = [
        base_rev_param,
        Parameter(
            key="gross_margin_rate",
            label="增量边际毛利率",
            unit="%",
            value=0.35,
            provenance="assumption",
            source="默认参考假设",
            range=(0.10, 0.65),
            dimension="rate",
            note="请按业务真实毛利率调整",
        ),
        Parameter(
            key="investment_cny",
            label="全量行动预算",
            unit="元",
            value=ref_inv,
            provenance="assumption",
            source="默认参考假设",
            range=(round(ref_inv * 0.3, 2), round(ref_inv * 2.0, 2)),
            dimension="currency",
            note="计划投入的专项成本或预算",
        ),
        Parameter(
            key="target_uplift_pct",
            label="全量方案预期增长率",
            unit="%",
            value=0.14,
            provenance="assumption",
            source="默认参考假设",
            range=(0.02, 0.35),
            dimension="rate",
            note="请结合过往项目效果校准",
        ),
    ]
    options = [
        OptionDef(
            option_id="OPT-1",
            summary="全量投入方案（100% 计划预算）",
            levers={"uplift_factor": 1.0, "budget_ratio": 1.0},
            trade_offs=["增长上限更高，但一次性投入敞口最大"],
        ),
        OptionDef(
            option_id="OPT-2",
            summary="分阶段试点方案（55% 计划预算）",
            levers={"uplift_factor": 0.70, "budget_ratio": 0.55},
            trade_offs=["回撤风险可控，但绝对增量低于全量方案"],
        ),
        OptionDef(
            option_id="OPT-3",
            summary="维持现状不新增投入（基线方案）",
            is_baseline=True,
            levers={"uplift_factor": 0.0, "budget_ratio": 0.0},
            trade_offs=["零新增预算消耗，但维持原状"],
        ),
    ]
    formulas = {
        "incremental_revenue_cny": "base_revenue * target_uplift_pct * uplift_factor",
        "action_spend_cny": "investment_cny * budget_ratio",
        "net_value_cny": "incremental_revenue_cny * gross_margin_rate - action_spend_cny",
    }
    ui_metrics = [
        UiMetricSpec(key="net_value_cny", label="预计净增量收益", unit="元", format="currency_cny", direction="maximize"),
        UiMetricSpec(key="incremental_revenue_cny", label="预计增量营收", unit="元", format="currency_cny", direction="maximize"),
        UiMetricSpec(key="action_spend_cny", label="投入预算", unit="元", format="currency_cny", direction="minimize"),
    ]
    return params, options, formulas, "net_value_cny", ui_metrics


async def create_worksheet(
    problem: str = "",
    *,
    turn_id: str | None = None,
    turn: TurnContext | None = None,
    ports: DecisionPorts | None = None,
    owner_key: str | None = None,
    use_llm: bool = True,
    persist: bool = True,
) -> Worksheet:
    """由问题或问数轮次构建一份假设推演工作表，并持久化至仓库。"""
    eff_ports = ports or get_decision_ports()
    principal = eff_ports.current_principal()

    eff_turn = turn
    if eff_turn is None and turn_id:
        try:
            eff_turn = await eff_ports.fact_source.describe_turn(turn_id, principal=principal)
        except Exception:  # noqa: BLE001
            eff_turn = None

    clean_problem = str(problem or "").strip()
    if not clean_problem and eff_turn is not None:
        clean_problem = str(eff_turn.question or "").strip()
    if not clean_problem:
        clean_problem = "经营行动方案假设推演"

    measured_params, notes = await _collect_measured_parameters(clean_problem, turn=eff_turn, ports=eff_ports)

    generated_by: str = "deterministic"
    draft_tuple: tuple[list[Parameter], list[OptionDef], dict[str, str], str, list[UiMetricSpec]] | None = None
    llm_action_title: str = ""

    if use_llm:
        ctx_payload: dict[str, Any] = {
            "problem": clean_problem,
            "measured_parameters": [
                {"key": p.key, "label": p.label, "value": p.value, "unit": p.unit, "source": p.source}
                for p in measured_params
            ],
        }
        if eff_turn is not None:
            ctx_payload["ask_data_turn"] = {
                "question": eff_turn.question[:180],
                "answer_excerpt": eff_turn.answer_excerpt[:260],
                "tables": eff_turn.tables[:5],
            }
        user_prompt = (
            "请为以下业务问题生成假设推演工作表 JSON（字段：action_title: str, assumption_parameters: "
            "[{key, label, unit, value, range: [low, high], note}], "
            "options: [{option_id, summary, is_baseline, levers: {k: num}, trade_offs: [str]}], "
            "formulas: {metric_key: ast_expr}, outcome_key, "
            "ui_metrics: [{key, label, unit, format: 'number'|'currency_cny'|'percent'|'days', direction: 'maximize'|'minimize'}]）：\n"
            + json.dumps(ctx_payload, ensure_ascii=False)
        )
        try:
            parsed, model_id, _note = await eff_ports.llm.complete_json(
                _WORKSHEET_SYSTEM_PROMPT,
                user_prompt,
                temperature=0.1,
                timeout_s=45.0,
            )
            if parsed is not None:
                raw_title = str(parsed.get("action_title") or "").strip()[:120]
                if len(raw_title) >= 4:
                    llm_action_title = raw_title
                draft_tuple = _validate_worksheet_draft(parsed, measured_params=measured_params)
                if draft_tuple is not None:
                    generated_by = "llm"
                    notes.append(f"已由模型「{model_id or 'LLM'}」生成方案与假设结构，并通过 AST 与量纲校验。")
                else:
                    notes.append("模型生成的工作表草稿未通过 AST 或量纲校验，已改用确定性通用假设工作表。")
        except Exception:  # noqa: BLE001
            pass

    if draft_tuple is None:
        draft_tuple = _build_honest_deterministic_worksheet(clean_problem, measured_params=measured_params)

    final_problem = llm_action_title or _rewrite_lookup_problem_to_action_title(
        clean_problem,
        measured_params=measured_params,
        turn=eff_turn,
    )
    if eff_turn is not None and final_problem != clean_problem:
        notes.append(f"已将原问数问题「{clean_problem[:40]}」自动转化为经营行动推演议题。")

    params, options, formulas, outcome_key, ui_metrics = draft_tuple
    turn_summary = (
        {
            "turn_id": eff_turn.turn_id,
            "question": eff_turn.question,
            "query_count": eff_turn.query_count,
            "tables": eff_turn.tables[:6],
        }
        if eff_turn is not None
        else None
    )

    now = utc_iso()
    ws = Worksheet(
        worksheet_id=f"ws_{uuid.uuid4().hex[:12]}",
        problem=final_problem,
        turn_id=eff_turn.turn_id if eff_turn is not None else turn_id,
        turn_summary=turn_summary,
        parameters=params,
        options=options,
        formulas=formulas,
        outcome_key=outcome_key,
        ui_metrics=ui_metrics,
        notes=notes,
        generated_by="llm" if generated_by == "llm" else "deterministic",
        owner_key=owner_key,
        created_at=now,
        updated_at=now,
    )
    if persist:
        await eff_ports.repository.save_worksheet(ws.model_dump(mode="json"))
    return ws


def _eval_options_for_params(
    ws: Worksheet,
    param_values: Mapping[str, float],
) -> dict[str, dict[str, float]]:
    per_option: dict[str, dict[str, float]] = {}
    for opt in ws.options:
        env: dict[str, float] = {**param_values, **opt.levers}
        metrics: dict[str, float] = {}
        for mk, expr in ws.formulas.items():
            try:
                val = float(evaluate_expression(expr, env))
                if math.isfinite(val):
                    metrics[mk] = round(val, 4)
                    env[mk] = val
                else:
                    metrics[mk] = 0.0
            except Exception:  # noqa: BLE001
                metrics[mk] = 0.0
        per_option[opt.option_id] = metrics
    return per_option


def _winner_option_id(per_option: Mapping[str, Mapping[str, float]], outcome_key: str) -> str | None:
    if not per_option:
        return None
    return max(per_option.keys(), key=lambda oid: float(per_option[oid].get(outcome_key, float("-inf"))))


def _format_param_value(val: float, unit: str, dim: DimensionKind) -> str:
    if dim == "rate" or unit == "%":
        return f"{val * 100:.1f}%"
    if abs(val) >= 1000:
        return f"{val:,.0f}{unit}"
    return f"{val:g}{unit}"


def evaluate_worksheet(
    ws: Worksheet,
    *,
    overrides: Mapping[str, float] | None = None,
) -> ExploreResult:
    """同步确定性计算单点结果、单因素龙卷风敏感性、盈亏平衡临界点与决定性假设（毫秒级）。"""
    # 校验全部公式安全（防止手工编辑注入）
    for expr in ws.formulas.values():
        validate_expression_ast(expr)

    base_values: dict[str, float] = {p.key: float(p.value) for p in ws.parameters}
    for k, v in (overrides or {}).items():
        fv = _safe_float(v)
        if fv is not None and k in base_values:
            base_values[k] = fv

    per_option = _eval_options_for_params(ws, base_values)
    best_id = _winner_option_id(per_option, ws.outcome_key)
    baseline_opt = next((o for o in ws.options if o.is_baseline), ws.options[-1] if ws.options else None)
    baseline_id = baseline_opt.option_id if baseline_opt else None

    # 选出主要评估对象：最优非基线方案（若全部不如基线，则取非基线中结果最高的方案）
    non_base = [o for o in ws.options if not o.is_baseline]
    focus_id = (
        best_id
        if (best_id and best_id != baseline_id)
        else (max((o.option_id for o in non_base), key=lambda oid: per_option.get(oid, {}).get(ws.outcome_key, float("-inf"))) if non_base else best_id)
    )

    tornado: list[TornadoBar] = []
    break_evens: list[BreakEven] = []
    decisive_assumptions: list[dict[str, Any]] = []

    for param in ws.parameters:
        lo, hi = float(param.range[0]), float(param.range[1])
        if hi <= lo:
            lo, hi = _default_range(base_values[param.key], param.resolved_dimension())

        eval_lo = _eval_options_for_params(ws, {**base_values, param.key: lo})
        eval_hi = _eval_options_for_params(ws, {**base_values, param.key: hi})

        win_lo = _winner_option_id(eval_lo, ws.outcome_key) or ""
        win_hi = _winner_option_id(eval_hi, ws.outcome_key) or ""
        flips = win_lo != win_hi

        target_oid = focus_id or best_id or ""
        out_lo = float(eval_lo.get(target_oid, {}).get(ws.outcome_key, 0.0))
        out_hi = float(eval_hi.get(target_oid, {}).get(ws.outcome_key, 0.0))
        spread = round(abs(out_hi - out_lo), 4)

        tornado.append(
            TornadoBar(
                param_key=param.key,
                param_label=param.label,
                unit=param.unit,
                provenance=param.provenance,
                low_value=round(lo, 4),
                high_value=round(hi, 4),
                low_outcome=round(out_lo, 4),
                high_outcome=round(out_hi, 4),
                spread=spread,
                flips_winner=flips,
                winner_at_low=win_lo,
                winner_at_high=win_hi,
            )
        )

        # 对每个非基线方案相对于基线求精确二分盈亏平衡临界值
        if baseline_id:
            for opt in non_base:
                diff_lo = float(eval_lo[opt.option_id].get(ws.outcome_key, 0.0)) - float(eval_lo[baseline_id].get(ws.outcome_key, 0.0))
                diff_hi = float(eval_hi[opt.option_id].get(ws.outcome_key, 0.0)) - float(eval_hi[baseline_id].get(ws.outcome_key, 0.0))
                if diff_lo * diff_hi < 0:
                    a, b = lo, hi
                    fa = diff_lo
                    for _ in range(30):
                        mid = (a + b) / 2.0
                        em = _eval_options_for_params(ws, {**base_values, param.key: mid})
                        fm = float(em[opt.option_id].get(ws.outcome_key, 0.0)) - float(em[baseline_id].get(ws.outcome_key, 0.0))
                        if fa * fm <= 0:
                            b = mid
                        else:
                            a = mid
                            fa = fm
                    thresh = round((a + b) / 2.0, 4)
                    direction = "above" if diff_hi > 0 else "below"
                    dir_cn = "高于" if direction == "above" else "低于"
                    val_str = _format_param_value(thresh, param.unit, param.resolved_dimension())
                    break_evens.append(
                        BreakEven(
                            param_key=param.key,
                            param_label=param.label,
                            unit=param.unit,
                            option_id=opt.option_id,
                            vs_option_id=baseline_id,
                            threshold=thresh,
                            direction=direction,  # type: ignore[arg-type]
                            summary=f"当「{param.label}」{dir_cn} {val_str} 时，{opt.option_id} 才优于维持现状（{baseline_id}）",
                        )
                    )

        if param.provenance == "assumption" and flips:
            decisive_assumptions.append(
                {
                    "param_key": param.key,
                    "param_label": param.label,
                    "source": param.source,
                    "flips_winner": True,
                    "spread": spread,
                    "hint": f"该假设在合理区间内变动会让最优方案在 {win_lo} 与 {win_hi} 之间翻转，建议正式决策前优先补充真实数据。",
                }
            )

    tornado.sort(key=lambda t: (1 if t.flips_winner else 0, t.spread), reverse=True)

    # 若没有任何假设在区间内翻转排序，也把影响幅度最大的前 2 个假设标出，提醒用户验证
    if not decisive_assumptions:
        for bar in tornado:
            if bar.provenance == "assumption" and bar.spread > 0:
                p_obj = next((p for p in ws.parameters if p.key == bar.param_key), None)
                decisive_assumptions.append(
                    {
                        "param_key": bar.param_key,
                        "param_label": bar.param_label,
                        "source": p_obj.source if p_obj else "假设",
                        "flips_winner": False,
                        "spread": bar.spread,
                        "hint": "该假设对最终结果波动幅度最大，建议在固化为受管模型前绑定实测口径或由负责人确认。",
                    }
                )
                if len(decisive_assumptions) >= 2:
                    break

    # 经济学理智提醒（不封锁工作表，只以大白话提示负回报/影子价格风险）
    pseudo_opts = [
        SimpleNamespace(
            option_id=o.option_id,
            is_baseline=o.is_baseline,
            projected_metrics=per_option.get(o.option_id, {}),
        )
        for o in ws.options
    ]
    econ = run_economic_sanity_audit(pseudo_opts, facts=base_values, policy={})
    econ_warnings = [str(f["message"]) for f in econ.get("findings") or [] if f.get("message")]

    out_meta = next((m for m in ws.ui_metrics if m.key == ws.outcome_key), None)
    return ExploreResult(
        worksheet_id=ws.worksheet_id,
        outcome_key=ws.outcome_key,
        outcome_label=out_meta.label if out_meta else ws.outcome_key,
        outcome_unit=out_meta.unit if out_meta else "",
        per_option=per_option,
        best_option_id=best_id,
        baseline_option_id=baseline_id,
        tornado=tornado,
        break_even=break_evens[:6],
        decisive_assumptions=decisive_assumptions,
        economic_warnings=econ_warnings,
    )


def promote_worksheet_to_model(
    ws: Worksheet,
    *,
    model_id: str | None = None,
    title: str | None = None,
    industry: str = "企业自定义",
    approver_role: str = "业务负责人审批",
    fact_bindings: Mapping[str, str] | None = None,
    hard_constraints: list[str] | None = None,
    actor: str | None = None,
) -> DecisionModel:
    """将验证过的路径 A 假设推演工作表升级为路径 B 受管 `DecisionModel` 草稿。"""
    clean_mid = re.sub(r"[^a-z0-9_-]", "-", str(model_id or f"model-{ws.worksheet_id.replace('ws_', '')}").lower()).strip("-")
    if not clean_mid:
        clean_mid = f"model-{uuid.uuid4().hex[:8]}"

    bindings = dict(fact_bindings or {})
    facts: list[FactDef] = []
    for p in ws.parameters:
        binding = bindings.get(p.key)
        if not binding and p.provenance == "measured" and "metric://" in p.source:
            m = re.search(r"(metric://[a-zA-Z0-9_.-]+)", p.source)
            if m:
                binding = m.group(1)
        facts.append(
            FactDef(
                key=p.key,
                label=p.label,
                unit=p.unit,
                dimension=p.resolved_dimension(),
                binding=binding,
                default=p.value,
                required=True,
                is_percent=(p.resolved_dimension() == "rate" or p.unit == "%"),
                hint=p.note or p.source,
            )
        )

    out_eval = evaluate_worksheet(ws)
    golden_facts = {p.key: p.value for p in ws.parameters}
    golden_case = {
        "case_id": f"golden-{clean_mid}-001",
        "facts": golden_facts,
        "expected_status": "RECOMMENDED",
        "expected_recommended": out_eval.best_option_id,
    }

    return DecisionModel(
        model_id=clean_mid,
        version="1.0.0",
        title=(title or "").strip() or ws.problem[:60],
        description=f"由假设推演工作表 `{ws.worksheet_id}` 升级生成的受管决策模型草稿",
        industry=industry.strip()[:40] or "企业自定义",
        decision_domain=f"custom.{clean_mid.replace('-', '_')}",
        status="draft",
        compute="formula",
        execution_engine="deterministic_ast_formula",
        facts=facts,
        options=list(ws.options),
        formulas=dict(ws.formulas),
        ui_metrics=list(ws.ui_metrics),
        objectives=[ObjectiveSpec(name=ws.outcome_key, direction="maximize", weight=1.0)],
        hard_constraints=[str(c).strip() for c in (hard_constraints or []) if str(c).strip()],
        policy={},
        simulation=None,  # 升级草稿默认不跑蒙特卡洛，需构建者显式声明分布后再启用
        approver_role=approver_role.strip() or "业务负责人审批",
        default_autonomy="L2",
        golden_cases=[golden_case],
        source="promoted",
        bound_metrics=[b for b in (f.binding for f in facts) if b and b.startswith("metric://")],
        promoted_from_worksheet_id=ws.worksheet_id,
        created_by=actor,
    )


__all__ = [
    "create_worksheet",
    "evaluate_worksheet",
    "promote_worksheet_to_model",
]
