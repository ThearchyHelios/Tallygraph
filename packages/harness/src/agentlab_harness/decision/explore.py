"""路径 A：通用假设推演工作表（`decision.explore`，纯内核零 `app.*` 依赖）。

先定目标（方向与权重）和硬约束，再比较行动方案——货币只是目标量纲之一，全面支持产线、服务、运营与商业决策：
1. **严格区分来源**：来自问数快照或受管口径的数值标为 `provenance="measured"`，LLM 建议或默认值一律标为
   `provenance="assumption"`（禁止 LLM 伪造 `measured`）；非 ASCII 列名稳定生成 `measured_1` 等合法标识符；
   未进入公式的实测值单独列示，不产生无效滑块；
2. **显式目标与硬约束**：支持单目标与多目标（`maximize` / `minimize`）、加权归一化或主目标优先（词典序）排名、
   帕累托前沿，以及硬约束一票否决（违反硬约束的方案严禁标为领先）；
3. **一致的敏感性与临界点**：龙卷风敏感性、方案间胜负翻转临界点（第 1 名 vs 第 2 名）与基线盈亏平衡共用同一套胜者规则；
4. **可挂载合理性规则包**：自动按量纲挂载通用边界、产能利用率、守恒校核与经济学规则包；
5. **一键升级受管模型**：把验证后的工作表（含目标与硬约束）升级为受管 `DecisionModel` 草稿。
"""
from __future__ import annotations

import ast
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agentlab_harness.decision.constraints import (
    ConstraintSyntaxError,
    evaluate_expression,
    evaluate_hard_constraints,
    evaluate_vectorized_constraints,
    evaluate_vectorized_expression,
    validate_expression_ast,
)
from agentlab_harness.decision.model import (
    BreakEven,
    DecisionModel,
    ExploreResult,
    FactDef,
    OptionDef,
    OptionFeasibility,
    Parameter,
    RankingMode,
    TornadoBar,
    UiMetricSpec,
    Worksheet,
    WorksheetBuildFailure,
    WorksheetObjective,
    WorksheetSimulationResult,
)
from agentlab_harness.decision.plausibility import PlausibilityContext, run_plausibility_checks
from agentlab_harness.decision.ports import DecisionPorts, TurnContext, get_decision_ports
from agentlab_harness.decision.schema import CausalGrade, ObjectiveSpec, utc_iso
from agentlab_harness.decision.semantics import (
    DimensionKind,
    classify_metric_decisionability,
    infer_dimension,
    validate_formula_dimensions,
)

logger = logging.getLogger(__name__)

_WORKSHEET_SYSTEM_PROMPT = (
    "你是企业决策智能假设推演架构师，服务于制造产线、供应链、服务运维、商业运营等全行业决策。\n"
    "请先识别该问题的优化目标（优化什么量、越大越好还是越小越好、单位是什么）与硬约束，再把问题和已查证的实测数据"
    "转化为一份可由确定性 AST 引擎求值的假设推演工作表 JSON。\n\n"
    "三类典型建模范式参考（钱只是目标量纲之一，切勿强行把非货币问题折算成元）：\n"
    "- 产线/制造示例：优化 `delivery_delay_days`（minimize，天）与 `extra_cost_cny`（minimize，元），硬约束 `line_utilization <= 1.0`；\n"
    "- 服务/体验示例：优化 `sla_pass_rate`（maximize，比例）与 `avg_wait_minutes`（minimize，分钟），硬约束 `staff_headcount <= max_headcount`；\n"
    "- 商业/运营示例：若采用货币目标，必须显式写明收益归属方（如平台/街区运营方分成比例 vs 商户全额营收）及真实转化率，避免把商户毛利错算为运营方净利。\n\n"
    "硬性铁律：\n"
    "1. **目标与约束必填**：`objectives` 至少 1 项，明确 `key / label / unit / direction ('maximize'|'minimize') / weight`；"
    "若用户问题中提到产能上限、交期红线、预算封顶、不得延误等限制，必须写入 `hard_constraints`（合法 AST 比较式，如 `line_utilization <= 1.0`）。\n"
    "2. **严禁伪造或重复实测参数**：若上下文给出 `measured_parameters`，务必在公式中直接复用其 `key`，严禁另建同值的假设参数替代；"
    "严禁把不同时间粒度（如单日 vs 60 期均值）或不同空间范围（如单区域峰值 vs 整体合计）的两个实测值直接加减。\n"
    "3. **尊重历史数据，勿妄断瓶颈**：若上下文样本行或极值显示历史上已有更高的实际产出/客流记录，不得把未满载的当前基线假定为供给瓶颈。\n"
    "4. **量纲与百分比铁律**：严禁跨量纲加减或比较（例如严禁把天数/小时与比例、把件数与元直接相加减）；"
    "所有 `format='percent'` 的指标公式**一律输出小数比率**（例如 0.15 表示 15%，严禁在公式末尾乘 100）。\n"
    "5. **统一使用中文单位与精炼参数**：所有 `assumption_parameters`、`lever_meta`、`objectives` 与 `ui_metrics` 的 `unit` 字段"
    "必须使用规范中文单位（如 `元`、`天`、`小时`、`分钟`、`件`、`套`、`单`、`人`、`人次`、`比例`、`%`、`元/小时`、`元/件`、`件/小时`），"
    "严禁输出 `days`、`hours`、`minutes`、`pcs`、`units`、`ratio`、`cny`、`rmb` 等英文单位；`assumption_parameters` 建议聚焦在 6~14 个最关键假设参数。\n"
    "6. **方案与杠杆透明与证据等级标注**：`options` 给出 2~4 个具体可行方案，最后一个必须 `is_baseline=true`（维持现状，且须能算出所有公式指标）；"
    "在 `lever_meta` 中标明每个杠杆的中文名称、中文单位与 `evidence_grade`，对每个效果类假设参数或杠杆（如提升率、降幅、转化率）均须标注 `evidence_grade`（四选一：`deterministic_formula` 确定性公式、`controlled_enrichment` 受控实验/规则校验、`statistical_correlation` 统计相关、`explicit_assumption` 显式假设；无可靠因果依据时诚实标为 `explicit_assumption` 或 `statistical_correlation`），并在每个方案中分别给出 `pros`（优势）和 `cons`（代价/风险）。\n"
    "7. **AST 语法安全**：`formulas` 只用扁平变量名（实测参数、假设参数、方案 levers 或前序公式键），仅用 `+ - * /` 和 `min max abs round clip`，严禁点号属性访问。\n"
    "8. **行动目标标题**：`action_title` 为简洁明确的中文行动推演标题（10~36 字）；若原 `problem` 是纯查数问句，结合实测指标改写为可推演的行动目标。\n"
    "9. 若公式把某个总量拆分为多个部分，可在 `part_of` 中声明守恒关系（如 `{\"total_qty\": [\"inhouse_qty\", \"outsource_qty\"]}`）。\n"
    "10. **对齐上游异动归因证据**：若上下文含 `ask_data_turn.attribution_findings`，优先围绕已确认的 L1 主导因子与 L3 富集事件设计行动方案；若归因判定为 `normal_fluctuation`（常规波动早停），切勿编造紧急抢修或无据大额投入方案，应突出基线观察或低成本常规优化并在方案 `cons` 中标明未检出统计异常。\n"
    "11. 只输出单个合法 JSON 对象，不附带额外解释。"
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
    "加班",
    "外协",
    "延期",
    "大修",
    "改造",
)

_MINIMIZE_HINT_TOKENS = (
    "defect",
    "scrap",
    "delay",
    "downtime",
    "wait",
    "churn",
    "loss",
    "cost",
    "spend",
    "error",
    "complaint",
    "backlog",
    "shortfall",
    "不良",
    "报废",
    "延误",
    "延期",
    "停机",
    "等待",
    "流失",
    "损耗",
    "成本",
    "费用",
    "故障",
    "投诉",
    "缺口",
    "返工",
)

_CURRENCY_PROBLEM_TOKENS = (
    "预算",
    "营收",
    "收入",
    "利润",
    "毛利",
    "净利",
    "净收益",
    "客单",
    "定价",
    "促销",
    "折扣",
    "销售额",
    "现金流",
    "元",
    "万元",
)


_UNCONFIGURED_LLM_NOTE_TOKENS = (
    "未配置语言模型",
    "未启用外部语言模型",
    "仅启用演示模型",
)

_UNIT_NORMALIZATION_MAP: dict[str, str] = {
    "day": "天",
    "days": "天",
    "d": "天",
    "hour": "小时",
    "hours": "小时",
    "hr": "小时",
    "hrs": "小时",
    "h": "小时",
    "minute": "分钟",
    "minutes": "分钟",
    "min": "分钟",
    "mins": "分钟",
    "second": "秒",
    "seconds": "秒",
    "sec": "秒",
    "secs": "秒",
    "s": "秒",
    "week": "周",
    "weeks": "周",
    "wk": "周",
    "month": "月",
    "months": "月",
    "mo": "月",
    "year": "年",
    "years": "年",
    "yr": "年",
    "shift": "班",
    "shifts": "班",
    "man-day": "人天",
    "man-days": "人天",
    "person-day": "人天",
    "person-days": "人天",
    "man-hour": "人时",
    "man-hours": "人时",
    "pc": "件",
    "pcs": "件",
    "piece": "件",
    "pieces": "件",
    "unit": "件",
    "units": "件",
    "set": "套",
    "sets": "套",
    "order": "单",
    "orders": "单",
    "ticket": "单",
    "tickets": "单",
    "case": "单",
    "cases": "单",
    "person": "人",
    "persons": "人",
    "people": "人",
    "headcount": "人",
    "staff": "人",
    "worker": "人",
    "workers": "人",
    "agent": "人",
    "agents": "人",
    "visitor": "人次",
    "visitors": "人次",
    "visit": "人次",
    "visits": "人次",
    "pax": "人次",
    "time": "次",
    "times": "次",
    "batch": "批",
    "batches": "批",
    "sku": "个",
    "skus": "个",
    "item": "件",
    "items": "件",
    "ton": "吨",
    "tons": "吨",
    "t": "吨",
    "ratio": "比例",
    "rate": "比例",
    "proportion": "比例",
    "pct": "%",
    "percent": "%",
    "percentage": "%",
    "％": "%",
    "cny": "元",
    "rmb": "元",
    "yuan": "元",
    "¥": "元",
    "usd": "美元",
    "$": "美元",
    "factor": "倍",
    "multiplier": "倍",
    "x": "倍",
    "point": "分",
    "points": "分",
    "score": "分",
}


def _normalize_unit(unit: str | None) -> str:
    """将英文或混杂单位规范化为简洁中文单位（支持 `a/b` 复合单位，如 `cny/h -> 元/小时`）。"""
    raw = str(unit or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _UNIT_NORMALIZATION_MAP:
        return _UNIT_NORMALIZATION_MAP[low]
    if "/" in raw:
        parts = [p.strip() for p in raw.split("/", 1)]
        left = _UNIT_NORMALIZATION_MAP.get(parts[0].lower(), parts[0])
        right = _UNIT_NORMALIZATION_MAP.get(parts[1].lower(), parts[1])
        return f"{left}/{right}"
    return raw


def _shorten_title(raw: str, max_len: int = 36) -> str:
    """把过长的问题描述裁剪为简洁标题（默认不超过 36 字），完整原话另存在 `source_problem`。"""
    clean = re.sub(r"\s+", " ", str(raw or "").strip())
    if len(clean) <= max_len:
        return clean
    head = clean[:max_len]
    for sep in ("？", "?", "。", "；", ";", "：", ":", "，", ","):
        idx = head.rfind(sep)
        if idx >= 12:
            return head[:idx].rstrip(" ，,：:；;")
    return head[: max_len - 1].rstrip() + "…"


def _is_unconfigured_llm(ports: DecisionPorts, model_id: str | None, note: str | None) -> bool:
    """区分「工作区未配置模型」与「已配置模型但调用/校验失败」。"""
    if model_id is not None:
        return False
    if type(ports.llm).__name__ == "NullLLMPort":
        return True
    note_txt = str(note or "")
    return any(tok in note_txt for tok in _UNCONFIGURED_LLM_NOTE_TOKENS)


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
    """当问题来自问数查数轮次且本身不是行动目标时，改写为清晰的行动推演标题。"""
    clean = str(raw_problem or "").strip()
    if not clean:
        if measured_params:
            return f"围绕「{_extract_metric_subject(measured_params[0])}」的改进方案推演"
        return "行动方案假设推演"
    if turn is None or any(tok in clean for tok in _ACTION_GOAL_TOKENS):
        return clean
    if measured_params:
        subj = _extract_metric_subject(measured_params[0])
        return f"围绕「{subj}」的优化与改进行动推演"
    trimmed = clean.rstrip("？?。！! ")[:28]
    return f"围绕「{trimmed}」的改进方案推演"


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


def _slugify_param_key(col: str, seen_keys: set[str], *, prefix: str = "measured") -> str:
    """将任意列名（含纯中文）转为合法且稳定的 Python AST 标识符，杜绝 `____` 无效键。"""
    ascii_part = re.sub(r"[^a-z0-9]+", "_", str(col or "").strip().lower()).strip("_")[:28]
    if ascii_part and not ascii_part[0].isdigit() and ascii_part not in seen_keys:
        return ascii_part
    idx = 1
    while True:
        cand = f"{prefix}_{idx}"
        if cand not in seen_keys:
            return cand
        idx += 1


def _normalize_percent_scale_if_needed(
    val: float,
    *,
    lo: float | None = None,
    hi: float | None = None,
    std: float | None = None,
    unit: str = "",
    dim: DimensionKind = "scalar",
) -> tuple[float, float | None, float | None, float | None, bool]:
    """将 0–100 百分数口径的纯比率实测指标（如 TEEP=63.088 表示 63.088%）规范化为 0–1 小数比率，
    防止工作表内同一页同时混用 0–1 与 0–100 两种百分比尺度，或前端展示重复乘 100。
    """
    u = str(unit or "").strip()
    if "/" in u or "每" in u:
        return val, lo, hi, std, False
    if dim != "rate" and u not in ("%", "％", "比例"):
        return val, lo, hi, std, False
    peak = max(
        abs(val),
        abs(lo) if lo is not None else 0.0,
        abs(hi) if hi is not None else 0.0,
    )
    if 1.5 < peak <= 1000.0:
        return (
            val / 100.0,
            (lo / 100.0) if lo is not None else None,
            (hi / 100.0) if hi is not None else None,
            (std / 100.0) if std is not None else None,
            True,
        )
    return val, lo, hi, std, False


def _infer_worksheet_param_role(p: Parameter, *, has_binding: bool = False) -> Literal["historical_fact", "effect_assumption", "business_param"]:
    """推断工作表参数在受管模型中的角色：实测基线 / 预期效果假设 / 业务决策参数。"""
    if has_binding or p.provenance == "measured":
        return "historical_fact"
    dim = p.resolved_dimension()
    txt = f"{p.key} {p.label}".lower()
    if dim in ("rate_per_duration", "rate_per_count"):
        return "effect_assumption"
    if any(
        tok in txt
        for tok in (
            "提升",
            "降幅",
            "改善",
            "弹性",
            "转化",
            "流失",
            "波动",
            "每加班",
            "每提高",
            "uplift",
            "lift",
            "gain",
            "elasticity",
            "churn",
            "decay",
            "impact",
            "effect",
            "recovery",
        )
    ):
        return "effect_assumption"
    if any(tok in txt for tok in ("基准", "当前", "历史", "实测", "baseline", "current_")):
        return "historical_fact"
    return "business_param"


def _is_pure_percent_param(p: Parameter) -> bool:
    u = str(p.unit or "").strip()
    if "/" in u or "每" in u:
        return False
    return u in ("%", "％", "比例") or p.resolved_dimension() == "rate"


def _default_range(value: float, dim: DimensionKind) -> tuple[float, float]:
    if dim == "rate":
        lo = max(0.0, round(value - max(0.05, abs(value) * 0.6), 4)) if value >= 0 else max(-0.5, round(value - 0.1, 4))
        hi = min(1.0, round(value + max(0.08, abs(value) * 0.8), 4)) if 0.0 <= value <= 1.0 else min(1.5, round(value + 0.2, 4))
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


def _infer_direction_from_text(key: str, label: str, problem: str = "") -> Literal["maximize", "minimize"]:
    hay = f"{key} {label}".lower()
    if any(tok in hay for tok in _MINIMIZE_HINT_TOKENS):
        return "minimize"
    if any(tok in problem for tok in ("降低", "减少", "缩短", "压缩", "降本")) and any(
        tok in problem for tok in ("不良", "停机", "延误", "等待", "流失", "成本", "损耗", "缺口")
    ):
        return "minimize"
    return "maximize"


def _collect_referenced_names(
    formulas: Mapping[str, str],
    hard_constraints: Sequence[str] = (),
) -> set[str]:
    """收集公式与硬约束 AST 中引用到的全部变量名。"""
    refs: set[str] = set()
    for expr in list(formulas.values()) + list(hard_constraints):
        clean = str(expr or "").strip()
        if not clean:
            continue
        try:
            tree = ast.parse(clean, mode="eval")
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                refs.add(node.id)
    return refs


def _strip_trailing_mul_100(expr: str) -> tuple[str, bool]:
    """若百分比公式顶层乘以 100（如 `a / b * 100`），规范化为小数比率避免前端重复乘 100。"""
    clean = str(expr or "").strip()
    try:
        tree = ast.parse(clean, mode="eval")
    except SyntaxError:
        return clean, False
    body = tree.body
    if isinstance(body, ast.BinOp) and isinstance(body.op, ast.Mult):
        r = body.right
        l = body.left
        if isinstance(r, ast.Constant) and isinstance(r.value, (int, float)) and not isinstance(r.value, bool) and math.isclose(float(r.value), 100.0):
            return ast.unparse(l), True
        if isinstance(l, ast.Constant) and isinstance(l.value, (int, float)) and not isinstance(l.value, bool) and math.isclose(float(l.value), 100.0):
            return ast.unparse(r), True
    return clean, False


async def _collect_measured_parameters(
    problem: str,
    *,
    turn: TurnContext | None,
    ports: DecisionPorts,
) -> tuple[list[Parameter], list[str]]:
    """只从 FactSource / CatalogPort 采集有据可查的实测参数（绝不编造，杜绝 `____` 键名）。"""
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
            if "baseline_metric" not in seen_keys:
                key = "baseline_metric"
            else:
                key = _slugify_param_key(col, seen_keys, prefix="measured")
            seen_keys.add(key)
            dim = infer_dimension(key=col, label=col)
            turn_hint_text = f"{' '.join(turn.tables)} {turn.root_question} {turn.question}".lower()
            if dim == "scalar":
                if any(tok in turn_hint_text for tok in ("footfall", "visitor", "客流", "人次", "产量", "产能", "单量", "件数", "订单")):
                    dim = "count"
                elif any(tok in turn_hint_text for tok in ("revenue", "gmv", "sales", "营收", "销售额", "毛利", "成本")):
                    dim = "currency"
            if dim == "currency":
                unit = "元"
            elif dim == "rate":
                unit = "%"
            elif any(k in f"{col.lower()} {turn_hint_text}" for k in ("footfall", "visitor", "people", "guest", "客流", "人次")):
                unit = "人次"
            else:
                unit = ""
            src_name = str(h.get("source") or "问数查询").strip()
            cnt = int(h.get("count") or 1)
            min_v = _safe_float(h.get("min"))
            max_v = _safe_float(h.get("max"))
            val, min_v, max_v, _, pct_norm = _normalize_percent_scale_if_needed(
                val, lo=min_v, hi=max_v, unit=unit, dim=dim
            )
            range_note = f"（区间 {min_v:g}～{max_v:g}）" if (min_v is not None and max_v is not None and max_v > min_v) else ""
            scale_note = "；已将百分数折算为 0–1 比率" if pct_norm else ""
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
                    note=f"来自问数快照近 {cnt} 期实测{'均值' if cnt > 1 else '值'}{range_note}{scale_note}",
                    evidence_grade="deterministic_formula",
                    evidence_source=f"turn://{turn.turn_id}",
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
        norm_hist_unit = _normalize_unit(hist.unit)

        # 统一百分比实测口径：若 SQL 指标按 0–100 百分数存储（如 TEEP=63.088），规范为 0–1 小数比率
        p10_raw = _safe_float(st.get("p10"))
        p90_raw = _safe_float(st.get("p90"))
        std_raw = _safe_float(st.get("std"))
        val, p10_norm, p90_norm, std_norm, was_pct_scaled = _normalize_percent_scale_if_needed(
            val, lo=p10_raw, hi=p90_raw, std=std_raw, unit=norm_hist_unit, dim=dim
        )

        # C2：优先使用预测区间（未来导向问题）或历史 P10–P90 分位数，取代固定 0.5–1.5 倍区间
        param_range = _default_range(val, dim)
        param_dist: dict[str, Any] | None = None
        dist_source: Any = "ai_assumption"
        dist_note = ""
        hist_count = int(st.get("count") or 1)
        is_future_q = any(tok in q_low for tok in ("下月", "下周", "下季", "未来", "预计", "预测", "明年", "next"))
        fc_obj = None
        fc_fn = getattr(ports.catalog, "forecast_metric", None)
        if callable(fc_fn) and is_future_q:
            try:
                fc_obj = await fc_fn(mk, horizon=1, principal=principal)
            except Exception:  # noqa: BLE001
                fc_obj = None
        if fc_obj is not None and float(getattr(fc_obj, "p90", 0.0)) > float(getattr(fc_obj, "p10", 0.0)):
            fc_p50_raw = float(fc_obj.p50)
            fc_p10_raw = float(fc_obj.p10)
            fc_p90_raw = float(fc_obj.p90)
            fc_std_raw = max(1e-6, float(getattr(fc_obj, "std", (fc_p90_raw - fc_p10_raw) / 3.29)))
            fc_p50_n, fc_p10_n, fc_p90_n, fc_std_n, fc_scaled = _normalize_percent_scale_if_needed(
                fc_p50_raw, lo=fc_p10_raw, hi=fc_p90_raw, std=fc_std_raw, unit=norm_hist_unit, dim=dim
            )
            fc_p10 = round(float(fc_p10_n if fc_p10_n is not None else fc_p10_raw), 4)
            fc_p50 = round(float(fc_p50_n), 4)
            fc_p90 = round(float(fc_p90_n if fc_p90_n is not None else fc_p90_raw), 4)
            fc_std = round(max(1e-6, float(fc_std_n if fc_std_n is not None else fc_std_raw)), 4)
            was_pct_scaled = was_pct_scaled or fc_scaled
            val = fc_p50 if fc_p50 > 0 else val
            param_range = (fc_p10, fc_p90)
            param_dist = {"kind": "normal", "mean": fc_p50, "std": fc_std, "low": fc_p10, "high": fc_p90, "enabled": True}
            dist_source = "forecast"
            dist_note = getattr(fc_obj, "note", "") or "区间预测（P10–P90）"
        else:
            p10_v = p10_norm
            p90_v = p90_norm
            std_v = std_norm
            if hist_count >= 3 and p10_v is not None and p90_v is not None and p90_v > p10_v:
                param_range = (round(p10_v, 4), round(p90_v, 4))
                eff_std = round(std_v if (std_v is not None and std_v > 0) else (p90_v - p10_v) / 3.29, 4)
                param_dist = {
                    "kind": "normal",
                    "mean": round(val, 4),
                    "std": eff_std,
                    "low": round(p10_v, 4),
                    "high": round(p90_v, 4),
                    "enabled": True,
                }
                dist_source = "history"
                dist_note = f"历史 {hist_count} 期（P10–P90）"
        if was_pct_scaled:
            dist_note = f"{dist_note} · 已按 0–1 比率规范化" if dist_note else "已按 0–1 比率规范化"

        target_key = "baseline_metric"
        if target_key in seen_keys:
            # 受管口径优先覆盖同位置问数快照基线（带真实单位和名称）
            if measured and measured[0].key == "baseline_metric" and measured[0].source.startswith("问数轮次"):
                measured[0] = Parameter(
                    key="baseline_metric",
                    label=f"基准{hist.name}",
                    unit=norm_hist_unit,
                    value=round(val, 4),
                    provenance="measured",
                    source=f"受管口径「{hist.name}」（metric://{hist.key}）",
                    range=param_range,
                    dimension=dim,
                    note=dist_note or f"近 {hist_count} 期实测均值",
                    evidence_grade="deterministic_formula",
                    evidence_source=f"metric://{hist.key}",
                    distribution=param_dist,
                    distribution_source=dist_source,
                    distribution_note=dist_note,
                )
                notes.append(f"已绑定受管口径「{hist.name}」（metric://{hist.key}）作为实测基线。")
                continue
            target_key = _slugify_param_key(hist.key, seen_keys, prefix="metric")
        seen_keys.add(target_key)
        measured.append(
            Parameter(
                key=target_key,
                label=f"基准{hist.name}",
                unit=norm_hist_unit,
                value=round(val, 4),
                provenance="measured",
                source=f"受管口径「{hist.name}」（metric://{hist.key}）",
                range=param_range,
                dimension=dim,
                note=dist_note or f"近 {hist_count} 期实测均值",
                evidence_grade="deterministic_formula",
                evidence_source=f"metric://{hist.key}",
                distribution=param_dist,
                distribution_source=dist_source,
                distribution_note=dist_note,
            )
        )
        notes.append(f"已绑定受管口径「{hist.name}」（metric://{hist.key}）作为实测基线。")

    return measured, notes


@dataclass
class _ValidatedDraft:
    parameters: list[Parameter]
    unused_measured: list[Parameter]
    options: list[OptionDef]
    formulas: dict[str, str]
    objectives: list[WorksheetObjective]
    hard_constraints: list[str]
    part_of: dict[str, list[str]]
    outcome_key: str
    ui_metrics: list[UiMetricSpec]
    extra_notes: list[str]


_VALID_EVIDENCE_GRADES = (
    "deterministic_formula",
    "controlled_enrichment",
    "statistical_correlation",
    "explicit_assumption",
)


def _normalize_evidence_grade(raw: Any, default: CausalGrade = "explicit_assumption") -> CausalGrade:
    s = str(raw or "").strip()
    if s in _VALID_EVIDENCE_GRADES:
        return s  # type: ignore[return-value]
    return default


def _validate_worksheet_draft(
    parsed: Any,
    *,
    measured_params: list[Parameter],
) -> tuple[_ValidatedDraft | None, str, dict[str, DimensionKind]]:
    """校验 LLM 生成的工作表草稿：强制保留实测来源、规范中文单位、校验 AST、量纲、目标/约束、百分比比率与干跑可算性。"""
    if not isinstance(parsed, Mapping):
        return None, "返回体不是合法 JSON 对象", {}
    raw_opts = parsed.get("options")
    raw_formulas = parsed.get("formulas")
    if not isinstance(raw_opts, list) or len(raw_opts) < 2:
        return None, "options 至少需要 2 个候选方案（含维持现状基线）", {}
    if not isinstance(raw_formulas, Mapping) or not raw_formulas:
        return None, "formulas 不能为空", {}

    extra_notes: list[str] = []

    # 1. 组装参数：measured 不可被篡改来源；LLM 提出的新参数一律标为 assumption("AI 建议值")，单位统一转中文
    params_by_key: dict[str, Parameter] = {p.key: p for p in measured_params}
    raw_assumps = parsed.get("assumption_parameters") or parsed.get("parameters") or []
    if isinstance(raw_assumps, list):
        for item in raw_assumps[:30]:
            if not isinstance(item, Mapping):
                continue
            key = re.sub(r"[^a-zA-Z0-9_]", "_", str(item.get("key") or "").strip()).strip("_")
            if not key or key[0].isdigit() or key in params_by_key:
                continue
            val = _safe_float(item.get("value"))
            if val is None:
                continue
            unit = _normalize_unit(str(item.get("unit") or "").strip())[:24]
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
                evidence_grade=_normalize_evidence_grade(item.get("evidence_grade"), "explicit_assumption"),
                evidence_source=str(item.get("evidence_source") or "").strip()[:160] or None,
            )
    all_params = list(params_by_key.values())
    if not all_params:
        return None, "至少需要 1 个有效参数", {}

    # 全局 lever_meta（可选）
    global_lever_meta: dict[str, dict[str, str]] = {}
    if isinstance(parsed.get("lever_meta"), Mapping):
        for lk, linfo in parsed["lever_meta"].items():
            if isinstance(linfo, Mapping):
                entry: dict[str, str] = {
                    "label": str(linfo.get("label") or lk).strip()[:32],
                    "unit": _normalize_unit(str(linfo.get("unit") or "").strip())[:16],
                    "evidence_grade": _normalize_evidence_grade(linfo.get("evidence_grade"), "explicit_assumption"),
                }
                if linfo.get("evidence_source"):
                    entry["evidence_source"] = str(linfo.get("evidence_source")).strip()[:160]
                global_lever_meta[str(lk).strip()] = entry

    # 2. 解析方案并强制包含基线方案
    options: list[OptionDef] = []
    for idx, item in enumerate(raw_opts[:6], start=1):
        if not isinstance(item, Mapping):
            continue
        oid = str(item.get("option_id") or f"OPT-{idx}").strip()
        summary = str(item.get("summary") or f"方案 {oid}").strip()[:140]
        raw_levers = item.get("levers") or item.get("params") or {}
        levers: dict[str, float] = {}
        if isinstance(raw_levers, Mapping):
            for lk, lv in raw_levers.items():
                fv = _safe_float(lv)
                if fv is not None:
                    levers[str(lk).strip()] = round(fv, 6)
        opt_lmeta: dict[str, dict[str, str]] = {}
        raw_opt_lm = item.get("lever_meta")
        for lk in levers:
            if isinstance(raw_opt_lm, Mapping) and isinstance(raw_opt_lm.get(lk), Mapping):
                om: dict[str, str] = {
                    "label": str(raw_opt_lm[lk].get("label") or lk).strip()[:32],
                    "unit": _normalize_unit(str(raw_opt_lm[lk].get("unit") or "").strip())[:16],
                    "evidence_grade": _normalize_evidence_grade(raw_opt_lm[lk].get("evidence_grade"), "explicit_assumption"),
                }
                if raw_opt_lm[lk].get("evidence_source"):
                    om["evidence_source"] = str(raw_opt_lm[lk].get("evidence_source")).strip()[:160]
                opt_lmeta[lk] = om
            elif lk in global_lever_meta:
                opt_lmeta[lk] = dict(global_lever_meta[lk])
            else:
                opt_lmeta[lk] = {"label": lk, "unit": "", "evidence_grade": "explicit_assumption"}
        pros = [str(x).strip()[:160] for x in (item.get("pros") or []) if str(x).strip()]
        cons = [str(x).strip()[:160] for x in (item.get("cons") or []) if str(x).strip()]
        trade_offs = [str(t).strip()[:160] for t in (item.get("trade_offs") or []) if str(t).strip()]
        if not trade_offs and (pros or cons):
            trade_offs = [*cons, *pros]
        options.append(
            OptionDef(
                option_id=oid,
                summary=summary,
                is_baseline=bool(item.get("is_baseline", False)),
                levers=levers,
                lever_meta=opt_lmeta,
                trade_offs=trade_offs,
                pros=pros,
                cons=cons,
            )
        )
    if len(options) < 2:
        return None, "有效方案数量不足 2 个", {}
    if not any(o.is_baseline for o in options):
        options[-1].is_baseline = True

    # 预先推导全部变量量纲，便于校验失败时一并回传模型做精准自修
    var_dims: dict[str, DimensionKind] = {p.key: p.resolved_dimension() for p in all_params}
    for o in options:
        for lk in o.levers:
            lm = o.lever_meta.get(lk) or global_lever_meta.get(lk) or {}
            var_dims.setdefault(lk, infer_dimension(unit=lm.get("unit"), key=lk, label=lm.get("label")))

    # 3. 校验公式 AST 安全性
    formulas: dict[str, str] = {}
    for mk, expr in raw_formulas.items():
        k = re.sub(r"[^a-zA-Z0-9_]", "_", str(mk).strip()).strip("_")
        e = str(expr or "").strip()
        if not k or k[0].isdigit() or not e:
            continue
        try:
            validate_expression_ast(e)
        except ConstraintSyntaxError as exc:
            return None, f"公式 `{k} = {e}` AST 校验失败：{exc}", var_dims
        formulas[k] = e
    if not formulas:
        return None, "没有通过 AST 校验的公式", var_dims

    # 4. 解析 ui_metrics，并对百分比公式自动去除末尾 `* 100` 避免前端重复乘 100
    ui_metrics: list[UiMetricSpec] = []
    if isinstance(parsed.get("ui_metrics"), list):
        for item in parsed["ui_metrics"][:10]:
            if not isinstance(item, Mapping) or str(item.get("key") or "") not in formulas:
                continue
            fmt = str(item.get("format") or "number")
            if fmt not in ("number", "currency_cny", "percent", "days"):
                fmt = "number"
            direction: Literal["maximize", "minimize"] = "minimize" if item.get("direction") == "minimize" else "maximize"
            ui_metrics.append(
                UiMetricSpec(
                    key=str(item["key"]),
                    label=str(item.get("label") or item["key"])[:32],
                    unit=_normalize_unit(str(item.get("unit") or ""))[:16],
                    format=fmt,  # type: ignore[arg-type]
                    direction=direction,
                )
            )
    if not ui_metrics:
        for fk in list(formulas.keys())[:5]:
            d = infer_dimension(key=fk)
            ui_metrics.append(
                UiMetricSpec(
                    key=fk,
                    label=fk,
                    unit="元" if d == "currency" else ("%" if d == "rate" else ""),
                    format="currency_cny" if d == "currency" else ("percent" if d == "rate" else "number"),
                    direction="minimize" if any(t in fk.lower() for t in _MINIMIZE_HINT_TOKENS) else "maximize",
                )
            )

    pct_keys = {m.key for m in ui_metrics if m.format == "percent" or m.unit.strip() == "%"}
    for pk in pct_keys:
        if pk in formulas:
            norm_expr, stripped = _strip_trailing_mul_100(formulas[pk])
            if stripped:
                formulas[pk] = norm_expr
                extra_notes.append(f"已自动将百分比公式 `{pk}` 规范为小数比率口径，避免展示重复乘 100。")

    # 5. 解析硬约束并做 AST 校验
    hard_constraints: list[str] = []
    if isinstance(parsed.get("hard_constraints"), list):
        for raw_c in parsed["hard_constraints"][:12]:
            c_str = str(raw_c or "").strip()
            if not c_str:
                continue
            try:
                validate_expression_ast(c_str)
            except ConstraintSyntaxError as exc:
                return None, f"硬约束 `{c_str}` 语法校验失败：{exc}", var_dims
            hard_constraints.append(c_str)

    # 6. 编译期量纲一致性校验（含硬约束，报错精确指出出错公式原文）
    dim_check = validate_formula_dimensions(formulas, var_dims, hard_constraints)
    if not dim_check["ok"]:
        err_parts = [
            f"「{i.get('expr', '')}」{i['message']}" if i.get("expr") else str(i["message"])
            for i in dim_check["issues"]
            if i.get("severity") == "error"
        ]
        return None, f"公式或约束量纲不一致：{'；'.join(err_parts)}", var_dims

    # 7. 解析显式优化目标（objectives），兼容仅提供 outcome_key 的旧草稿
    ui_by_key = {m.key: m for m in ui_metrics}
    objectives: list[WorksheetObjective] = []
    raw_objs = parsed.get("objectives")
    if isinstance(raw_objs, list):
        for item in raw_objs[:6]:
            if not isinstance(item, Mapping):
                continue
            ok_key = str(item.get("key") or item.get("name") or "").strip()
            if ok_key not in formulas:
                continue
            meta = ui_by_key.get(ok_key)
            raw_dir = str(item.get("direction") or (meta.direction if meta else "maximize")).strip().lower()
            direction_val: Literal["maximize", "minimize"] = "minimize" if raw_dir == "minimize" else "maximize"
            w = _safe_float(item.get("weight"))
            objectives.append(
                WorksheetObjective(
                    key=ok_key,
                    label=str(item.get("label") or (meta.label if meta else ok_key))[:36],
                    unit=_normalize_unit(str(item.get("unit") or (meta.unit if meta else "")))[:16],
                    direction=direction_val,
                    weight=round(max(0.05, w if w is not None else 1.0), 4),
                )
            )
    if not objectives:
        out_k = str(parsed.get("outcome_key") or "").strip()
        if out_k not in formulas:
            out_k = next(iter(formulas.keys()))
        meta = ui_by_key.get(out_k)
        objectives = [
            WorksheetObjective(
                key=out_k,
                label=meta.label if meta else out_k,
                unit=_normalize_unit(meta.unit if meta else ""),
                direction=meta.direction if meta else "maximize",
                weight=1.0,
            )
        ]

    # 确保所有目标的 direction 与对应 ui_metric 同步
    obj_by_key = {o.key: o for o in objectives}
    for idx, m in enumerate(ui_metrics):
        if m.key in obj_by_key and m.direction != obj_by_key[m.key].direction:
            ui_metrics[idx] = m.model_copy(update={"direction": obj_by_key[m.key].direction})

    outcome_key = max(objectives, key=lambda o: o.weight).key

    # 8. 干跑试算：确保全部方案能算出有限数字，且硬约束引用变量均存在
    base_env = {p.key: p.value for p in all_params}
    for opt in options:
        env = {**base_env, **opt.levers}
        for fk, fexpr in formulas.items():
            try:
                val = float(evaluate_expression(fexpr, env))
                if not math.isfinite(val):
                    return None, f"方案 `{opt.option_id}` 计算 `{fk} = {fexpr}` 结果非有限数值", var_dims
                env[fk] = val
            except KeyError as miss:
                return None, f"方案 `{opt.option_id}` 计算 `{fk} = {fexpr}` 缺少变量 `{miss.args[0]}`", var_dims
            except Exception as exc:  # noqa: BLE001
                return None, f"方案 `{opt.option_id}` 计算 `{fk} = {fexpr}` 失败：{exc}", var_dims
        for c_expr in hard_constraints:
            try:
                evaluate_expression(c_expr, env)
            except KeyError as miss:
                return None, f"硬约束 `{c_expr}` 引用了未定义变量 `{miss.args[0]}`", var_dims
            except Exception as exc:  # noqa: BLE001
                return None, f"硬约束 `{c_expr}` 干跑失败：{exc}", var_dims

    # 9. 解析可选守恒声明 part_of
    part_of: dict[str, list[str]] = {}
    if isinstance(parsed.get("part_of"), Mapping):
        for tk, pks in parsed["part_of"].items():
            if isinstance(pks, list) and pks:
                clean_pks = [str(x).strip() for x in pks if str(x).strip()]
                if clean_pks:
                    part_of[str(tk).strip()] = clean_pks

    # 10. 剥离未被公式或约束引用的实测参数（避免页面出现 ¥0 死滑块）
    refs = _collect_referenced_names(formulas, hard_constraints)
    used_params: list[Parameter] = []
    unused_measured: list[Parameter] = []
    for p in all_params:
        if p.provenance == "measured" and p.key not in refs:
            unused_measured.append(p)
        else:
            used_params.append(p)
    if unused_measured:
        labels = "、".join(p.label for p in unused_measured)
        extra_notes.append(f"以下已带入实测数据未参与当前公式计算，已单独展示供参考：{labels}。")

    return (
        _ValidatedDraft(
            parameters=used_params,
            unused_measured=unused_measured,
            options=options,
            formulas=formulas,
            objectives=objectives,
            hard_constraints=hard_constraints,
            part_of=part_of,
            outcome_key=outcome_key,
            ui_metrics=ui_metrics,
            extra_notes=extra_notes,
        ),
        "",
        var_dims,
    )


def _build_honest_deterministic_worksheet(
    problem: str,
    *,
    measured_params: list[Parameter],
) -> _ValidatedDraft:
    """无 LLM 或校验失败时的去商业偏向通用假设工作表：
    - 非货币实测指标直接优化该指标本身（支持越大越好 / 越小越好）+ 资源消耗与上限约束，不强行折算成元；
    - 仅当实测基线为货币或问题本身涉及预算/营收/利润时，使用货币收益模板。
    """
    budget = _parse_explicit_budget(problem)
    primary = measured_params[0] if measured_params else None
    extra_unused = list(measured_params[1:])
    wants_currency = (primary is not None and _is_currency_dim(primary.resolved_dimension(), primary.unit)) or (
        primary is None and (budget is not None or any(tok in problem for tok in _CURRENCY_PROBLEM_TOKENS))
    )

    # 分支 1：非货币指标或非商业运营/产线问题 —— 直接按目标指标 + 资源上限推演，绝不硬塞“元/单位”
    if not wants_currency:
        if primary is not None:
            subj = _extract_metric_subject(primary)
            unit_label = primary.unit or "单位"
            direction = _infer_direction_from_text(primary.key, primary.label, problem)
            base_param = primary
            base_key = primary.key
        else:
            direction = _infer_direction_from_text("target_kpi", problem, problem)
            subj = "核心运营指标"
            unit_label = "单位"
            base_key = "baseline_metric"
            base_param = Parameter(
                key=base_key,
                label="当前基线水平",
                unit=unit_label,
                value=100.0,
                provenance="assumption",
                source="默认参考假设",
                range=(50.0, 200.0),
                dimension="count",
                note="未绑定实测数据，请替换为产线/业务真实基线",
            )

        sign_op = "-" if direction == "minimize" else "+"
        action_word = "降幅" if direction == "minimize" else "提升幅度"
        params = [
            base_param,
            Parameter(
                key="target_change_rate",
                label=f"全面方案预期{action_word}",
                unit="%",
                value=0.18,
                provenance="assumption",
                source="默认参考假设",
                range=(0.02, 0.40),
                dimension="rate",
                note="待结合历史试验或产线测算数据校准",
            ),
            Parameter(
                key="full_effort_units",
                label="全面方案所需资源投入",
                unit="人天",
                value=80.0,
                provenance="assumption",
                source="默认参考假设",
                range=(30.0, 150.0),
                dimension="duration",
                note="衡量加班工时、人力或专项资源消耗（不强制折算为货币）",
            ),
            Parameter(
                key="max_effort_cap",
                label="可用资源上限（硬约束）",
                unit="人天",
                value=100.0,
                provenance="assumption",
                source="默认参考假设",
                range=(30.0, 160.0),
                dimension="duration",
                note="超过此上限的方案将标记为不可行，不参与推荐排名",
            ),
        ]
        lever_meta = {
            "effect_factor": {"label": f"预期{action_word}达成系数", "unit": "倍"},
            "effort_ratio": {"label": "资源投入比例", "unit": "倍"},
        }
        options = [
            OptionDef(
                option_id="OPT-1",
                summary="全面改进行动方案（100% 计划资源投入）",
                levers={"effect_factor": 1.0, "effort_ratio": 1.0},
                lever_meta=lever_meta,
                pros=[f"{subj}改善幅度最大"],
                cons=["资源消耗最高，资源上限收紧时可能触发硬约束"],
                trade_offs=[f"{subj}改善幅度最大，但资源消耗最高，受可用资源上限约束"],
            ),
            OptionDef(
                option_id="OPT-2",
                summary="定向试点方案（55% 资源投入，优先低阻力环节）",
                levers={"effect_factor": 0.72, "effort_ratio": 0.55},
                lever_meta=lever_meta,
                pros=["资源占用减半，更容易满足班次与人力硬约束"],
                cons=[f"单期{subj}绝对改善幅度低于全面方案"],
                trade_offs=["资源占用减半且更稳健，但绝对改善幅度低于全面方案"],
            ),
            OptionDef(
                option_id="OPT-3",
                summary="维持现状不新增投入（基线方案）",
                is_baseline=True,
                levers={"effect_factor": 0.0, "effort_ratio": 0.0},
                lever_meta=lever_meta,
                pros=["零额外资源消耗与现场扰动"],
                cons=[f"{subj}维持现状无改善"],
                trade_offs=["零新增资源消耗，但无法改善当前业务表现"],
            ),
        ]
        formulas = {
            "projected_metric": f"{base_key} * (1 {sign_op} target_change_rate * effect_factor)",
            "metric_improvement": (
                f"{base_key} - projected_metric" if direction == "minimize" else f"projected_metric - {base_key}"
            ),
            "effort_used": "full_effort_units * effort_ratio",
            "resource_utilization": "effort_used / max(max_effort_cap, 1)",
        }
        objectives = [
            WorksheetObjective(
                key="projected_metric",
                label=f"预计{subj}",
                unit=unit_label,
                direction=direction,
                weight=0.7,
            ),
            WorksheetObjective(
                key="effort_used",
                label="所需资源投入",
                unit="人天",
                direction="minimize",
                weight=0.3,
            ),
        ]
        hard_constraints = ["effort_used <= max_effort_cap"]
        ui_metrics = [
            UiMetricSpec(key="projected_metric", label=f"预计{subj}", unit=unit_label, format="number", direction=direction),
            UiMetricSpec(key="metric_improvement", label="预计改善幅度", unit=unit_label, format="number", direction="maximize"),
            UiMetricSpec(key="effort_used", label="所需资源投入", unit="人天", format="number", direction="minimize"),
            UiMetricSpec(key="resource_utilization", label="资源占用率", unit="%", format="percent", direction="minimize"),
        ]
        return _ValidatedDraft(
            parameters=params,
            unused_measured=extra_unused,
            options=options,
            formulas=formulas,
            objectives=objectives,
            hard_constraints=hard_constraints,
            part_of={},
            outcome_key="projected_metric",
            ui_metrics=ui_metrics,
            extra_notes=[],
        )

    # 分支 2：货币基线或明确财务/预算问题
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
            note="未绑定实测数据，请先替换为真实业务基线",
        )
    ref_inv = budget if (budget is not None and budget > 0) else round(base_rev * 0.08, -2)
    params = [
        base_rev_param,
        Parameter(
            key="gross_margin_rate",
            label="本方归属边际毛利率",
            unit="%",
            value=0.35,
            provenance="assumption",
            source="默认参考假设",
            range=(0.10, 0.65),
            dimension="rate",
            note="按本方实际分成或自营边际毛利口径填写",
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
    lever_meta = {
        "uplift_factor": {"label": "预期增长达成系数", "unit": "倍"},
        "budget_ratio": {"label": "预算投入比例", "unit": "倍"},
    }
    options = [
        OptionDef(
            option_id="OPT-1",
            summary="全量投入方案（100% 计划预算）",
            levers={"uplift_factor": 1.0, "budget_ratio": 1.0},
            lever_meta=lever_meta,
            pros=["增长上限最高"],
            cons=["一次性现金投入敞口最大"],
            trade_offs=["增长上限更高，但一次性投入敞口最大"],
        ),
        OptionDef(
            option_id="OPT-2",
            summary="分阶段试点方案（55% 计划预算）",
            levers={"uplift_factor": 0.70, "budget_ratio": 0.55},
            lever_meta=lever_meta,
            pros=["预算占用减半，回撤风险更低"],
            cons=["绝对增量低于全量方案"],
            trade_offs=["回撤风险可控，但绝对增量低于全量方案"],
        ),
        OptionDef(
            option_id="OPT-3",
            summary="维持现状不新增投入（基线方案）",
            is_baseline=True,
            levers={"uplift_factor": 0.0, "budget_ratio": 0.0},
            lever_meta=lever_meta,
            pros=["零新增预算消耗"],
            cons=["错失潜在业务增量"],
            trade_offs=["零新增预算消耗，但维持原状"],
        ),
    ]
    formulas = {
        "incremental_revenue_cny": "base_revenue * target_uplift_pct * uplift_factor",
        "action_spend_cny": "investment_cny * budget_ratio",
        "net_value_cny": "incremental_revenue_cny * gross_margin_rate - action_spend_cny",
    }
    objectives = [
        WorksheetObjective(key="net_value_cny", label="预计净增量收益", unit="元", direction="maximize", weight=1.0),
    ]
    ui_metrics = [
        UiMetricSpec(key="net_value_cny", label="预计净增量收益", unit="元", format="currency_cny", direction="maximize"),
        UiMetricSpec(key="incremental_revenue_cny", label="预计增量营收", unit="元", format="currency_cny", direction="maximize"),
        UiMetricSpec(key="action_spend_cny", label="投入预算", unit="元", format="currency_cny", direction="minimize"),
    ]
    return _ValidatedDraft(
        parameters=params,
        unused_measured=extra_unused,
        options=options,
        formulas=formulas,
        objectives=objectives,
        hard_constraints=[],
        part_of={},
        outcome_key="net_value_cny",
        ui_metrics=ui_metrics,
        extra_notes=[],
    )


def _compact_turn_samples(turn: TurnContext) -> list[dict[str, Any]]:
    """提取问数查询的紧凑样本行（每条查询最多 12 行、8 列），帮助模型看清历史极值与分布。"""
    out: list[dict[str, Any]] = []
    for q in (turn.queries or [])[:3]:
        if not isinstance(q, Mapping):
            continue
        rows = q.get("sample_rows") or []
        compact_rows = [dict(list(r.items())[:8]) for r in rows[:12] if isinstance(r, Mapping)]
        if not compact_rows:
            continue
        out.append(
            {
                "source": q.get("source"),
                "columns": list(q.get("columns") or [])[:8],
                "row_count": q.get("row_count"),
                "sample_rows": compact_rows,
            }
        )
    return out


async def create_worksheet(
    problem: str = "",
    *,
    turn_id: str | None = None,
    turn: TurnContext | None = None,
    ports: DecisionPorts | None = None,
    owner_key: str | None = None,
    use_llm: bool = True,
    persist: bool = True,
    degraded_from_combinatorial: bool = False,
    existing_worksheet_id: str | None = None,
    created_at: str | None = None,
    timeout_s: float = 90.0,
    progress_cb: Callable[[int, str], None] | None = None,
) -> Worksheet:
    """由问题或问数轮次构建一份通用假设推演工作表，并持久化至仓库。

    硬约束：
    - 当工作区已配置外部语言模型但调用超时、返回空/异常或两次校验均未通过时，**绝不静默替换为通用占位模板**，
      而是如实保存为 `build_status="failed"` 并记录 `build_failure`（阶段、可读原因、模型名、耗时与草稿节选）以便重试与排障；
    - 仅当 `use_llm=False` 或工作区未配置外部模型时，才返回标记为 `template_mode=True` 的通用示例框架。
    """
    def _emit(pct: int, phase: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(pct, phase)
            except Exception:  # noqa: BLE001
                pass

    eff_ports = ports or get_decision_ports()
    principal = eff_ports.current_principal()
    _emit(15, "正在拉取实测口径与业务上下文…")

    eff_turn = turn
    if eff_turn is None and turn_id:
        try:
            eff_turn = await eff_ports.fact_source.describe_turn(turn_id, principal=principal)
        except Exception:  # noqa: BLE001
            eff_turn = None

    eff_root_question = str((eff_turn.root_question or eff_turn.question) if eff_turn is not None else "").strip()
    raw_input = str(problem or "").strip()
    if eff_turn is not None and eff_root_question and (not raw_input or raw_input == eff_turn.question.strip()):
        clean_problem = eff_root_question
    else:
        clean_problem = raw_input or eff_root_question or "行动方案假设推演"

    measured_params, notes = await _collect_measured_parameters(clean_problem, turn=eff_turn, ports=eff_ports)

    attr_summaries = list(eff_turn.attribution_summaries or []) if eff_turn is not None else []
    for att in attr_summaries[:2]:
        m_lbl = str(att.get("metric_name") or att.get("metric_key") or "目标指标")
        sc_lbl = str(att.get("scope_label") or "").strip()
        scope_part = f"（范围：{sc_lbl}）" if sc_lbl else ""
        verd = str(att.get("verdict") or "")
        if verd == "normal_fluctuation":
            notes.append(
                f"上游异动归因提示：指标「{m_lbl}」{scope_part}当前判定处于历史稳健正常波动区间（已早停），"
                "建议谨慎评估是否需要投入新增预算，或先回到问数页执行强制下钻确认根因。"
            )
        elif att.get("l1_factors") or att.get("enriched_events"):
            dom_f = [
                f"{f.get('metric_name') or f.get('metric_key')}({round(float(f.get('share') or 0) * 100)}%)"
                for f in (att.get("l1_factors") or [])
                if not f.get("pruned")
            ][:3]
            ev_s = [str(e.get("event_type") or "") for e in (att.get("enriched_events") or []) if e.get("event_type")][:3]
            clue_bits = []
            if dom_f:
                clue_bits.append("主导因子：" + "、".join(dom_f))
            if ev_s:
                clue_bits.append("富集异常事件：" + "、".join(ev_s))
            if clue_bits:
                notes.append(f"已带入上游归因线索「{m_lbl}」{scope_part}：{'；'.join(clue_bits)}。")
        for dq in (att.get("data_quality_warnings") or [])[:2]:
            dq_msg = str(dq.get("message") or "").strip()
            if dq_msg:
                notes.append(f"上游归因口径/数据质量警示：{dq_msg}")

    turn_summary = (
        {
            "turn_id": eff_turn.turn_id,
            "question": eff_turn.question,
            "root_question": eff_root_question or eff_turn.question,
            "query_count": eff_turn.query_count,
            "tables": eff_turn.tables[:6],
            **({"attribution": attr_summaries[:2]} if attr_summaries else {}),
        }
        if eff_turn is not None
        else None
    )

    ws_id = existing_worksheet_id or f"ws_{uuid.uuid4().hex[:12]}"
    now = utc_iso()
    generated_by: Literal["llm", "deterministic"] = "deterministic"
    draft: _ValidatedDraft | None = None
    llm_action_title: str = ""
    template_mode = False

    if not use_llm:
        template_mode = True
        draft = _build_honest_deterministic_worksheet(clean_problem, measured_params=measured_params)
        notes.append("已按离线示例模式生成通用示例框架（方案与默认参数并非从当前问题推导）。")
    else:
        ctx_payload: dict[str, Any] = {
            "problem": clean_problem,
            "measured_parameters": [
                {"key": p.key, "label": p.label, "value": p.value, "unit": p.unit, "source": p.source, "note": p.note}
                for p in measured_params
            ],
        }
        if eff_turn is not None:
            ctx_payload["ask_data_turn"] = {
                "root_question": eff_root_question[:180],
                "question": eff_turn.question[:180],
                "answer_excerpt": eff_turn.answer_excerpt[:600],
                "tables": eff_turn.tables[:6],
                "numeric_highlights": eff_turn.numeric_highlights[:6],
                "query_samples": _compact_turn_samples(eff_turn),
                **({"attribution_findings": attr_summaries[:2]} if attr_summaries else {}),
            }
        user_prompt = (
            "请为以下业务问题生成假设推演工作表 JSON（字段："
            "action_title: str, "
            "objectives: [{key, label, unit, direction: 'maximize'|'minimize', weight}], "
            "hard_constraints: [ast_bool_expr], "
            "part_of?: {total_key: [part_key, ...]}, "
            "assumption_parameters: [{key, label, unit, value, range: [low, high], note}], "
            "lever_meta: {lever_key: {label, unit}}, "
            "options: [{option_id, summary, is_baseline, levers: {k: num}, pros: [str], cons: [str]}], "
            "formulas: {metric_key: ast_expr}, "
            "ui_metrics: [{key, label, unit, format: 'number'|'currency_cny'|'percent'|'days', direction: 'maximize'|'minimize'}]）：\n"
            + json.dumps(ctx_payload, ensure_ascii=False)
        )
        _emit(35, "正在调用模型构建目标、约束与候选方案…")
        t0 = time.monotonic()
        parsed: dict[str, Any] | None = None
        model_id: str | None = None
        llm_note = ""
        try:
            parsed, model_id, llm_note = await eff_ports.llm.complete_json(
                _WORKSHEET_SYSTEM_PROMPT,
                user_prompt,
                temperature=0.1,
                timeout_s=timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            parsed = None
            model_id = None
            llm_note = f"模型调用异常（{type(exc).__name__}：{str(exc)[:120]}）"

        if parsed is None and _is_unconfigured_llm(eff_ports, model_id, llm_note):
            template_mode = True
            draft = _build_honest_deterministic_worksheet(clean_problem, measured_params=measured_params)
            notes.append("当前工作区未配置外部语言模型，已展示通用示例框架；如需按问题自动建模，请先配置模型后重新建模。")
        else:
            failure_stage: Literal["initial_generate", "repair_retry", "validation", "unexpected"] = "initial_generate"
            failure_reason = ""
            failed_model_id = model_id
            draft_excerpt: str | None = None

            if parsed is None:
                failure_reason = str(llm_note or "模型未返回有效工作表结构").strip()
            else:
                _emit(65, "正在校验公式语法、量纲与约束干跑…")
                raw_title = str(parsed.get("action_title") or "").strip()[:120]
                if len(raw_title) >= 4:
                    llm_action_title = raw_title
                draft, err_reason, var_dims = _validate_worksheet_draft(parsed, measured_params=measured_params)
                # 校验失败时，把具体出错公式原文 + 变量量纲推断一并回传模型定向自修 1 次
                if draft is None:
                    failure_stage = "repair_retry"
                    draft_excerpt = json.dumps(parsed, ensure_ascii=False)[:4000]
                    _emit(75, "初稿未通过公式或量纲校验，正在自动定向修复…")
                    repair_payload = {
                        "context": ctx_payload,
                        "variable_dimensions": var_dims,
                        "previous_draft": parsed,
                    }
                    repair_prompt = (
                        "你刚才生成的工作表 JSON 未通过确定性校验。\n"
                        f"具体失败公式与原因：{err_reason}\n"
                        "请对照 `variable_dimensions` 中的各变量物理量纲，仅修正出错的公式、约束或单位"
                        "（确保中文单位、禁止跨量纲加减或比较、禁止百分比公式末尾乘 100），"
                        "重新输出完整合法的单个 JSON 对象（不要改变用户的业务意图、候选方案和硬约束）：\n"
                        + json.dumps(repair_payload, ensure_ascii=False)[:16000]
                    )
                    parsed_retry: dict[str, Any] | None = None
                    model_id_retry: str | None = None
                    retry_note = ""
                    try:
                        parsed_retry, model_id_retry, retry_note = await eff_ports.llm.complete_json(
                            _WORKSHEET_SYSTEM_PROMPT,
                            repair_prompt,
                            temperature=0.0,
                            timeout_s=timeout_s,
                        )
                    except Exception as exc:  # noqa: BLE001
                        parsed_retry = None
                        model_id_retry = None
                        retry_note = f"自修重试异常（{type(exc).__name__}：{str(exc)[:120]}）"

                    if parsed_retry is not None:
                        failed_model_id = model_id_retry or model_id
                        draft_excerpt = json.dumps(parsed_retry, ensure_ascii=False)[:4000]
                        retry_title = str(parsed_retry.get("action_title") or "").strip()[:120]
                        if len(retry_title) >= 4:
                            llm_action_title = retry_title
                        draft, err_reason_retry, _ = _validate_worksheet_draft(parsed_retry, measured_params=measured_params)
                        if draft is not None:
                            model_id = model_id_retry or model_id
                        else:
                            failure_reason = err_reason_retry or err_reason or "自修重试后仍未通过确定性校验"
                    else:
                        failure_reason = (
                            f"初稿未通过校验（{err_reason}），自动修复阶段失败：{retry_note or '模型未返回有效结果'}"
                        )

            if draft is not None:
                generated_by = "llm"
                notes.append(f"已由模型「{model_id or 'LLM'}」生成目标、硬约束与方案结构，并通过 AST 与量纲校验。")
            else:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                logger.warning(
                    "worksheet_build_failed worksheet_id=%s stage=%s model=%s elapsed_ms=%d reason=%s",
                    ws_id,
                    failure_stage,
                    failed_model_id or "unknown",
                    elapsed_ms,
                    failure_reason,
                )
                short_title = _shorten_title(
                    _rewrite_lookup_problem_to_action_title(
                        clean_problem,
                        measured_params=measured_params,
                        turn=eff_turn,
                    ),
                    max_len=36,
                )
                failure_obj = WorksheetBuildFailure(
                    stage=failure_stage,
                    reason=failure_reason,
                    retryable=True,
                    model_id=failed_model_id,
                    failed_at=now,
                    elapsed_ms=elapsed_ms,
                    draft_excerpt=draft_excerpt,
                )
                failed_ws = Worksheet(
                    worksheet_id=ws_id,
                    problem=short_title,
                    source_problem=clean_problem,
                    turn_id=eff_turn.turn_id if eff_turn is not None else turn_id,
                    turn_summary=turn_summary,
                    build_status="failed",
                    build_failure=failure_obj,
                    template_mode=False,
                    parameters=measured_params,
                    unused_measured_parameters=[],
                    options=[],
                    formulas={},
                    objectives=[],
                    hard_constraints=[],
                    part_of={},
                    ranking_mode="weighted",
                    problem_shape="combinatorial" if degraded_from_combinatorial else "compare_options",
                    degraded_from_combinatorial=degraded_from_combinatorial,
                    outcome_key="",
                    ui_metrics=[],
                    notes=[*notes, f"建模未成功：{failure_reason}"],
                    generated_by="llm",
                    owner_key=owner_key,
                    created_at=created_at or now,
                    updated_at=now,
                )
                if persist:
                    await eff_ports.repository.save_worksheet(failed_ws.model_dump(mode="json"))
                _emit(100, "建模未成功，已保存记录以便重试")
                return failed_ws

    assert draft is not None
    notes.extend(draft.extra_notes)
    if degraded_from_combinatorial:
        notes.append("本工作表由组合优化问题降级而来：仅对比已列出的有限候选方案，不代表全局最优解。")

    final_problem = (
        llm_action_title
        if llm_action_title
        else _shorten_title(
            _rewrite_lookup_problem_to_action_title(
                clean_problem,
                measured_params=measured_params,
                turn=eff_turn,
            ),
            max_len=36,
        )
    )
    if eff_turn is not None and final_problem != clean_problem:
        notes.append(f"已将原问数问题「{clean_problem[:40]}」自动转化为行动推演议题。")

    _emit(90, "正在保存工作表并计算初始推演结果…")
    ws = Worksheet(
        worksheet_id=ws_id,
        problem=final_problem,
        source_problem=clean_problem,
        turn_id=eff_turn.turn_id if eff_turn is not None else turn_id,
        turn_summary=turn_summary,
        build_status="ready",
        build_failure=None,
        template_mode=template_mode,
        parameters=draft.parameters,
        unused_measured_parameters=draft.unused_measured,
        options=draft.options,
        formulas=draft.formulas,
        objectives=draft.objectives,
        hard_constraints=draft.hard_constraints,
        part_of=draft.part_of,
        ranking_mode="weighted",
        problem_shape="combinatorial" if degraded_from_combinatorial else "compare_options",
        degraded_from_combinatorial=degraded_from_combinatorial,
        outcome_key=draft.outcome_key,
        ui_metrics=draft.ui_metrics,
        notes=notes,
        generated_by=generated_by,
        owner_key=owner_key,
        created_at=created_at or now,
        updated_at=now,
    )
    if persist:
        await eff_ports.repository.save_worksheet(ws.model_dump(mode="json"))
    _emit(100, "假设推演工作表已生成")
    return ws


async def rebuild_worksheet(
    worksheet_id: str,
    *,
    ports: DecisionPorts | None = None,
    use_llm: bool = True,
    timeout_s: float = 90.0,
    progress_cb: Callable[[int, str], None] | None = None,
) -> Worksheet:
    """基于同一工作表编号重新建模（保留原问题全文、问数轮次与归属），用于失败重试或配置模型后替换示例框架。"""
    eff_ports = ports or get_decision_ports()
    raw = await eff_ports.repository.get_worksheet(worksheet_id)
    if raw is None:
        raise LookupError(f"未找到假设推演工作表 `{worksheet_id}`")
    existing = Worksheet.model_validate(raw)
    return await create_worksheet(
        problem=existing.source_problem or existing.problem,
        turn_id=existing.turn_id,
        ports=eff_ports,
        owner_key=existing.owner_key,
        use_llm=use_llm,
        persist=True,
        degraded_from_combinatorial=existing.degraded_from_combinatorial,
        existing_worksheet_id=existing.worksheet_id,
        created_at=existing.created_at,
        timeout_s=timeout_s,
        progress_cb=progress_cb,
    )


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


def _eval_feasibility(
    ws: Worksheet,
    param_values: Mapping[str, float],
    per_option: Mapping[str, Mapping[str, float]],
) -> dict[str, OptionFeasibility]:
    result: dict[str, OptionFeasibility] = {}
    for opt in ws.options:
        if not ws.hard_constraints:
            result[opt.option_id] = OptionFeasibility(feasible=True, violations=[])
            continue
        env = {**param_values, **opt.levers, **per_option.get(opt.option_id, {})}
        ok, violations, _ = evaluate_hard_constraints(ws.hard_constraints, env)
        result[opt.option_id] = OptionFeasibility(feasible=ok, violations=violations)
    return result


def _dominates_metrics(
    ma: Mapping[str, float],
    mb: Mapping[str, float],
    objectives: Sequence[WorksheetObjective],
) -> bool:
    if not objectives:
        return False
    strictly_better = False
    for obj in objectives:
        va = ma.get(obj.key)
        vb = mb.get(obj.key)
        if va is None or vb is None:
            return False
        if obj.direction == "maximize":
            if va < vb - 1e-9:
                return False
            if va > vb + 1e-9:
                strictly_better = True
        else:
            if va > vb + 1e-9:
                return False
            if va < vb - 1e-9:
                strictly_better = True
    return strictly_better


def _compute_pareto_frontier(
    feasible_ids: list[str],
    per_option: Mapping[str, Mapping[str, float]],
    objectives: Sequence[WorksheetObjective],
) -> list[str]:
    if not feasible_ids:
        return []
    if not objectives:
        return list(feasible_ids)
    return [
        oid
        for oid in feasible_ids
        if not any(
            _dominates_metrics(per_option[other], per_option[oid], objectives)
            for other in feasible_ids
            if other != oid
        )
    ]


@dataclass
class _PointEvaluation:
    per_option: dict[str, dict[str, float]]
    feasibility: dict[str, OptionFeasibility]
    scores: dict[str, float | None]
    pareto_option_ids: list[str]
    best_option_id: str | None
    baseline_option_id: str | None
    no_feasible_option: bool
    no_feasible_improvement: bool


def _evaluate_point(
    ws: Worksheet,
    param_values: Mapping[str, float],
    objectives: Sequence[WorksheetObjective],
    ranking_mode: RankingMode,
) -> _PointEvaluation:
    per_option = _eval_options_for_params(ws, param_values)
    feasibility = _eval_feasibility(ws, param_values, per_option)
    baseline_opt = next((o for o in ws.options if o.is_baseline), ws.options[-1] if ws.options else None)
    baseline_id = baseline_opt.option_id if baseline_opt else None
    is_baseline_map = {o.option_id: o.is_baseline for o in ws.options}

    feasible_ids = [o.option_id for o in ws.options if feasibility[o.option_id].feasible]
    pareto_ids = _compute_pareto_frontier(feasible_ids, per_option, objectives)

    scores: dict[str, float | None] = {o.option_id: None for o in ws.options}
    if not feasible_ids:
        return _PointEvaluation(
            per_option=per_option,
            feasibility=feasibility,
            scores=scores,
            pareto_option_ids=[],
            best_option_id=None,
            baseline_option_id=baseline_id,
            no_feasible_option=True,
            no_feasible_improvement=True,
        )

    eff_objs = list(objectives)
    if not eff_objs:
        best_id = next((oid for oid in feasible_ids if not is_baseline_map.get(oid)), feasible_ids[0])
        for oid in feasible_ids:
            scores[oid] = 1.0
        non_base_feasible = any(not is_baseline_map.get(oid) for oid in feasible_ids)
        return _PointEvaluation(
            per_option=per_option,
            feasibility=feasibility,
            scores=scores,
            pareto_option_ids=pareto_ids,
            best_option_id=best_id,
            baseline_option_id=baseline_id,
            no_feasible_option=False,
            no_feasible_improvement=not non_base_feasible and baseline_id in feasible_ids,
        )

    # 计算归一化加权得分（即使在 lexicographic 模式下也保留作展示参考）
    total_w = sum(max(0.0, float(o.weight)) for o in eff_objs) or 1.0
    ranges: dict[str, tuple[float, float]] = {}
    for obj in eff_objs:
        vals = [float(per_option[oid].get(obj.key, 0.0)) for oid in feasible_ids]
        ranges[obj.key] = (min(vals), max(vals)) if vals else (0.0, 0.0)

    for oid in feasible_ids:
        s = 0.0
        for obj in eff_objs:
            w = max(0.0, float(obj.weight)) / total_w
            lo, hi = ranges[obj.key]
            raw = float(per_option[oid].get(obj.key, 0.0))
            if math.isclose(hi, lo, abs_tol=1e-12):
                norm = 1.0
            else:
                norm = (raw - lo) / (hi - lo)
                if obj.direction == "minimize":
                    norm = 1.0 - norm
            s += w * norm
        scores[oid] = round(s, 6)

    pareto_set = set(pareto_ids)

    if len(eff_objs) == 1:
        obj = eff_objs[0]

        def _single_key(oid: str) -> tuple[float, int, str]:
            val = float(per_option[oid].get(obj.key, 0.0))
            signed = val if obj.direction == "maximize" else -val
            return (-signed, 1 if is_baseline_map.get(oid) else 0, oid)

        best_id = min(feasible_ids, key=_single_key)
    elif ranking_mode == "lexicographic":
        ordered_objs = sorted(enumerate(eff_objs), key=lambda pair: (-float(pair[1].weight), pair[0]))

        def _lex_key(oid: str) -> tuple[Any, ...]:
            parts: list[Any] = []
            for _, obj in ordered_objs:
                raw = float(per_option[oid].get(obj.key, 0.0))
                # 以 1e-6 量化避免浮点尾差破坏打平次目标比较
                signed = raw if obj.direction == "maximize" else -raw
                parts.append(-round(signed, 6))
            parts.append(0 if oid in pareto_set else 1)
            parts.append(1 if is_baseline_map.get(oid) else 0)
            parts.append(oid)
            return tuple(parts)

        best_id = min(feasible_ids, key=_lex_key)
    else:
        def _weighted_key(oid: str) -> tuple[float, int, int, str]:
            return (
                -(scores[oid] if scores[oid] is not None else -1.0),
                0 if oid in pareto_set else 1,
                1 if is_baseline_map.get(oid) else 0,
                oid,
            )

        best_id = min(feasible_ids, key=_weighted_key)

    non_base_exists = any(not o.is_baseline for o in ws.options)
    non_base_feasible = any(not is_baseline_map.get(oid) for oid in feasible_ids)
    no_feasible_improvement = non_base_exists and not non_base_feasible and (best_id == baseline_id)

    return _PointEvaluation(
        per_option=per_option,
        feasibility=feasibility,
        scores=scores,
        pareto_option_ids=pareto_ids,
        best_option_id=best_id,
        baseline_option_id=baseline_id,
        no_feasible_option=False,
        no_feasible_improvement=no_feasible_improvement,
    )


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
    ranking_mode: RankingMode | None = None,
    objective_weights: Mapping[str, float] | None = None,
    objective_directions: Mapping[str, Literal["maximize", "minimize"]] | None = None,
) -> ExploreResult:
    """同步确定性计算单点结果、硬约束可行性、帕累托前沿、龙卷风敏感性、胜负翻转临界点与合理性审查（毫秒级）。"""
    if ws.build_status == "failed" or not ws.options or not ws.formulas:
        return ExploreResult(
            worksheet_id=ws.worksheet_id,
            build_status="failed" if ws.build_status == "failed" else ws.build_status,
            template_mode=ws.template_mode,
            outcome_key=ws.outcome_key or "",
            outcome_label="",
            outcome_unit="",
            outcome_direction="maximize",
            objectives=[],
            ranking_mode=ranking_mode or ws.ranking_mode or "weighted",
            per_option={},
            feasibility={},
            scores={},
            pareto_option_ids=[],
            best_option_id=None,
            baseline_option_id=None,
            no_feasible_option=False,
            no_feasible_improvement=False,
            tornado=[],
            break_even=[],
            decisive_assumptions=[],
            plausibility_findings=[],
            unused_measured_keys=[],
            economic_warnings=[],
        )

    for expr in ws.formulas.values():
        validate_expression_ast(expr)
    for c_expr in ws.hard_constraints:
        validate_expression_ast(c_expr)

    eff_ranking: RankingMode = ranking_mode or ws.ranking_mode or "weighted"
    eff_objectives: list[WorksheetObjective] = []
    for obj in ws.objectives:
        new_w = _safe_float((objective_weights or {}).get(obj.key))
        raw_d = (objective_directions or {}).get(obj.key)
        new_d = raw_d if raw_d in ("maximize", "minimize") else obj.direction
        eff_objectives.append(
            obj.model_copy(
                update={
                    "weight": round(max(0.0, new_w), 4) if new_w is not None else obj.weight,
                    "direction": new_d,
                }
            )
        )
    if not eff_objectives and ws.outcome_key:
        meta = next((m for m in ws.ui_metrics if m.key == ws.outcome_key), None)
        eff_objectives = [
            WorksheetObjective(
                key=ws.outcome_key,
                label=meta.label if meta else ws.outcome_key,
                unit=meta.unit if meta else "",
                direction=meta.direction if meta else "maximize",
                weight=1.0,
            )
        ]

    primary_obj = max(eff_objectives, key=lambda o: o.weight) if eff_objectives else WorksheetObjective(
        key=ws.outcome_key, label=ws.outcome_key, unit="", direction="maximize", weight=1.0
    )

    base_values: dict[str, float] = {p.key: float(p.value) for p in ws.parameters}
    for k, v in (overrides or {}).items():
        fv = _safe_float(v)
        if fv is not None and k in base_values:
            base_values[k] = fv

    pt = _evaluate_point(ws, base_values, eff_objectives, eff_ranking)
    per_option = pt.per_option
    best_id = pt.best_option_id
    baseline_id = pt.baseline_option_id

    # 检测仍残留在 parameters 中但未被任何公式/约束引用的实测参数（兼容旧工作表如 ws_6581264997a2）
    referenced = _collect_referenced_names(ws.formulas, ws.hard_constraints)
    unused_measured_keys = [
        p.key for p in ws.parameters if p.provenance == "measured" and p.key not in referenced
    ]

    non_base = [o for o in ws.options if not o.is_baseline]

    def _primary_signed(oid: str, pm: Mapping[str, Mapping[str, float]]) -> float:
        raw = float(pm.get(oid, {}).get(primary_obj.key, 0.0))
        return raw if primary_obj.direction == "maximize" else -raw

    focus_id = (
        best_id
        if (best_id and best_id != baseline_id)
        else (max((o.option_id for o in non_base), key=lambda oid: _primary_signed(oid, per_option)) if non_base else best_id)
    )

    tornado: list[TornadoBar] = []
    break_evens: list[BreakEven] = []
    decisive_assumptions: list[dict[str, Any]] = []
    unused_set = set(unused_measured_keys)

    for param in ws.parameters:
        if param.key in unused_set:
            continue
        lo, hi = float(param.range[0]), float(param.range[1])
        if hi <= lo:
            lo, hi = _default_range(base_values[param.key], param.resolved_dimension())

        pt_lo = _evaluate_point(ws, {**base_values, param.key: lo}, eff_objectives, eff_ranking)
        pt_hi = _evaluate_point(ws, {**base_values, param.key: hi}, eff_objectives, eff_ranking)

        win_lo = pt_lo.best_option_id or ""
        win_hi = pt_hi.best_option_id or ""
        flips = win_lo != win_hi

        target_oid = focus_id or best_id or (ws.options[0].option_id if ws.options else "")
        out_lo = float(pt_lo.per_option.get(target_oid, {}).get(primary_obj.key, 0.0))
        out_hi = float(pt_hi.per_option.get(target_oid, {}).get(primary_obj.key, 0.0))
        spread = round(abs(out_hi - out_lo), 4)

        norm_unit = _normalize_unit(param.unit)
        tornado.append(
            TornadoBar(
                param_key=param.key,
                param_label=param.label,
                unit=norm_unit,
                provenance=param.provenance,
                low_value=round(lo, 4),
                high_value=round(hi, 4),
                low_outcome=round(out_lo, 4),
                high_outcome=round(out_hi, 4),
                spread=spread,
                flips_winner=flips,
                winner_at_low=win_lo or "无可行解",
                winner_at_high=win_hi or "无可行解",
            )
        )

        # 1. 方案间胜负翻转临界点（与龙卷风使用同一套完整胜者规则，彻底消除左右卡片矛盾）
        param_rank_flip_keys: list[tuple[str, str, float]] = []
        if flips:
            a, b = lo, hi
            for _ in range(30):
                mid = (a + b) / 2.0
                pt_m = _evaluate_point(ws, {**base_values, param.key: mid}, eff_objectives, eff_ranking)
                if (pt_m.best_option_id or "") == win_lo:
                    a = mid
                else:
                    b = mid
            thresh = round((a + b) / 2.0, 4)
            dim_p = param.resolved_dimension()
            val_str = _format_param_value(thresh, norm_unit, dim_p)
            cur_val = base_values[param.key]
            cur_str = _format_param_value(cur_val, norm_unit, dim_p)
            span = max(abs(hi - lo), 1e-9)
            near_boundary = abs(cur_val - thresh) <= span * 0.01
            near_note = "，当前值正处在临界点附近，结论对该参数非常敏感" if near_boundary else ""
            lo_name = win_lo or "无可行解"
            hi_name = win_hi or "无可行解"
            if not win_hi:
                summary = f"「{param.label}」低于 {val_str} 时最优为 {lo_name}，高于 {val_str} 时无可行方案（当前值 {cur_str}{near_note}）"
            elif not win_lo:
                summary = f"「{param.label}」低于 {val_str} 时无可行方案，高于 {val_str} 时最优为 {hi_name}（当前值 {cur_str}{near_note}）"
            else:
                summary = f"「{param.label}」低于 {val_str} 时最优为 {lo_name}，高于 {val_str} 时最优为 {hi_name}（当前值 {cur_str}{near_note}）"
            break_evens.append(
                BreakEven(
                    param_key=param.key,
                    param_label=param.label,
                    unit=norm_unit,
                    option_id=hi_name,
                    vs_option_id=lo_name,
                    threshold=thresh,
                    direction="above",
                    kind="rank_flip",
                    summary=summary,
                )
            )
            param_rank_flip_keys.append((hi_name, lo_name, thresh))

        # 2. 各非基线方案相对于基线的主目标盈亏平衡点（尊重 maximize / minimize 方向）
        if baseline_id:
            for opt in non_base:
                diff_lo = _primary_signed(opt.option_id, pt_lo.per_option) - _primary_signed(baseline_id, pt_lo.per_option)
                diff_hi = _primary_signed(opt.option_id, pt_hi.per_option) - _primary_signed(baseline_id, pt_hi.per_option)
                if diff_lo * diff_hi < 0:
                    a, b = lo, hi
                    fa = diff_lo
                    for _ in range(30):
                        mid = (a + b) / 2.0
                        em = _eval_options_for_params(ws, {**base_values, param.key: mid})
                        fm = _primary_signed(opt.option_id, em) - _primary_signed(baseline_id, em)
                        if fa * fm <= 0:
                            b = mid
                        else:
                            a = mid
                            fa = fm
                    thresh = round((a + b) / 2.0, 4)
                    # 若已存在同一参数且同一方案对基线的几乎相同门槛，不重复展示
                    dup = any(
                        {opt.option_id, baseline_id} == {h_n, l_n}
                        and abs(thresh - t_ref) <= max(1e-6, abs(hi - lo) * 0.02)
                        for h_n, l_n, t_ref in param_rank_flip_keys
                    )
                    if dup:
                        continue
                    direction_cmp: Literal["above", "below"] = "above" if diff_hi > 0 else "below"
                    dir_cn = "高于" if direction_cmp == "above" else "低于"
                    val_str = _format_param_value(thresh, norm_unit, param.resolved_dimension())
                    break_evens.append(
                        BreakEven(
                            param_key=param.key,
                            param_label=param.label,
                            unit=norm_unit,
                            option_id=opt.option_id,
                            vs_option_id=baseline_id,
                            threshold=thresh,
                            direction=direction_cmp,
                            kind="vs_baseline",
                            summary=f"当「{param.label}」{dir_cn} {val_str} 时，{opt.option_id} 在「{primary_obj.label}」上优于维持现状（{baseline_id}）",
                        )
                    )

        if param.provenance == "assumption" and flips:
            corr_warn = (
                "仅统计相关，未验证因果，建议先做小范围试点"
                if param.evidence_grade == "statistical_correlation"
                else None
            )
            base_hint = f"该假设在合理区间内变动会让最优方案在 {win_lo or '无可行解'} 与 {win_hi or '无可行解'} 之间翻转，建议正式决策前优先补充真实数据。"
            decisive_assumptions.append(
                {
                    "param_key": param.key,
                    "param_label": param.label,
                    "source": param.source,
                    "flips_winner": True,
                    "spread": spread,
                    "evidence_grade": param.evidence_grade,
                    "evidence_source": param.evidence_source,
                    "correlation_warning": corr_warn,
                    "hint": f"{base_hint}（{corr_warn}）" if corr_warn else base_hint,
                }
            )

    tornado.sort(key=lambda t: (1 if t.flips_winner else 0, t.spread), reverse=True)
    break_evens.sort(key=lambda b: (0 if b.kind == "rank_flip" else 1, b.param_label))

    # 若没有任何假设在区间内翻转排序，也把影响幅度最大的前 2 个假设标出，提醒用户验证
    if not decisive_assumptions:
        for bar in tornado:
            if bar.provenance == "assumption" and bar.spread > 0:
                p_obj = next((p for p in ws.parameters if p.key == bar.param_key), None)
                p_grade = p_obj.evidence_grade if p_obj else "explicit_assumption"
                corr_warn = (
                    "仅统计相关，未验证因果，建议先做小范围试点"
                    if p_grade == "statistical_correlation"
                    else None
                )
                base_hint = "该假设对主目标波动幅度最大，建议在固化为受管模型前绑定实测口径或由负责人确认。"
                decisive_assumptions.append(
                    {
                        "param_key": bar.param_key,
                        "param_label": bar.param_label,
                        "source": p_obj.source if p_obj else "假设",
                        "flips_winner": False,
                        "spread": bar.spread,
                        "evidence_grade": p_grade,
                        "evidence_source": p_obj.evidence_source if p_obj else None,
                        "correlation_warning": corr_warn,
                        "hint": f"{base_hint}（{corr_warn}）" if corr_warn else base_hint,
                    }
                )
                if len(decisive_assumptions) >= 2:
                    break

    # 按量纲与目标自动挂载的合理性规则包
    plausibility_findings = run_plausibility_checks(
        PlausibilityContext(
            parameters=ws.parameters,
            param_values=base_values,
            options=ws.options,
            formulas=ws.formulas,
            per_option=per_option,
            objectives=eff_objectives,
            ui_metrics=ws.ui_metrics,
            hard_constraints=ws.hard_constraints,
            part_of=ws.part_of,
            baseline_option_id=baseline_id,
        )
    )
    econ_warnings = [f.message for f in plausibility_findings]

    out_meta = next((m for m in ws.ui_metrics if m.key == primary_obj.key), None)
    return ExploreResult(
        worksheet_id=ws.worksheet_id,
        build_status=ws.build_status,
        template_mode=ws.template_mode,
        outcome_key=primary_obj.key,
        outcome_label=primary_obj.label or (out_meta.label if out_meta else primary_obj.key),
        outcome_unit=_normalize_unit(primary_obj.unit or (out_meta.unit if out_meta else "")),
        outcome_direction=primary_obj.direction,
        objectives=eff_objectives,
        ranking_mode=eff_ranking,
        per_option=per_option,
        feasibility=pt.feasibility,
        scores=pt.scores,
        pareto_option_ids=pt.pareto_option_ids,
        best_option_id=best_id,
        baseline_option_id=baseline_id,
        no_feasible_option=pt.no_feasible_option,
        no_feasible_improvement=pt.no_feasible_improvement,
        tornado=tornado,
        break_even=break_evens[:8],
        decisive_assumptions=decisive_assumptions,
        plausibility_findings=plausibility_findings,
        unused_measured_keys=unused_measured_keys,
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
    """将验证过的路径 A 假设推演工作表（含目标与硬约束）升级为路径 B 受管 `DecisionModel`。"""
    if ws.build_status == "failed" or not ws.options or not ws.formulas:
        raise ValueError("当前工作表建模未成功，无法升级为受管决策模型；请先重新建模。")
    if ws.template_mode:
        raise ValueError("通用示例框架不可直接升级为受管决策模型，请先替换为业务专属方案与公式，或配置模型后重新建模。")
    clean_mid = re.sub(r"[^a-z0-9_-]", "-", str(model_id or f"model-{ws.worksheet_id.replace('ws_', '')}").lower()).strip("-")
    if not clean_mid:
        clean_mid = f"model-{uuid.uuid4().hex[:8]}"

    bindings = dict(fact_bindings or {})
    facts: list[FactDef] = []
    for p in ws.parameters:
        binding = bindings.get(p.key)
        if not binding and p.provenance == "measured":
            for src_cand in (p.evidence_source or "", p.source or ""):
                m = re.search(r"(metric://[a-zA-Z0-9_.-]+)", src_cand)
                if m:
                    binding = m.group(1)
                    break
        pure_pct = _is_pure_percent_param(p) and abs(float(p.value)) <= 2.0
        role = _infer_worksheet_param_role(p, has_binding=bool(binding))
        facts.append(
            FactDef(
                key=p.key,
                label=p.label,
                unit="%" if pure_pct else p.unit,
                dimension=p.resolved_dimension(),
                role=role,
                binding=binding,
                default=p.value,
                required=True,
                is_percent=pure_pct,
                min=-1.0 if pure_pct else None,
                max=5.0 if pure_pct else None,
                hint=p.note or p.source,
                evidence_grade=p.evidence_grade,
                evidence_source=p.evidence_source or (p.source if p.provenance == "measured" else None),
            )
        )

    merged_constraints: list[str] = []
    for c in list(ws.hard_constraints) + list(hard_constraints or []):
        cs = str(c or "").strip()
        if cs and cs not in merged_constraints:
            merged_constraints.append(cs)

    model_objectives = [
        ObjectiveSpec(name=o.key, direction=o.direction, weight=o.weight)
        for o in (ws.objectives or [])
    ] or [ObjectiveSpec(name=ws.outcome_key, direction="maximize", weight=1.0)]

    out_eval = evaluate_worksheet(ws)
    golden_facts = {p.key: p.value for p in ws.parameters}
    golden_case = {
        "case_id": f"golden-{clean_mid}-001",
        "facts": golden_facts,
        "expected_status": "RECOMMENDED" if out_eval.best_option_id else "REFUSED",
        "expected_recommended": out_eval.best_option_id,
    }

    return DecisionModel(
        model_id=clean_mid,
        version="1.0.0",
        title=(title or "").strip() or ws.problem[:60],
        description=f"由假设推演工作表 `{ws.worksheet_id}` 升级生成的受管决策模型",
        industry=industry.strip()[:40] or "企业自定义",
        decision_domain=f"custom.{clean_mid.replace('-', '_')}",
        status="draft",
        compute="formula",
        execution_engine="deterministic_ast_formula",
        facts=facts,
        options=list(ws.options),
        formulas=dict(ws.formulas),
        ui_metrics=list(ws.ui_metrics),
        objectives=model_objectives,
        ranking_mode=ws.ranking_mode,
        hard_constraints=merged_constraints,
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


def simulate_worksheet(
    ws: Worksheet,
    *,
    trials: int = 10000,
    seed: int = 42,
    distributions: Mapping[str, Mapping[str, Any]] | None = None,
    overrides: Mapping[str, float] | None = None,
    ranking_mode: RankingMode | None = None,
    objective_weights: Mapping[str, float] | None = None,
    objective_directions: Mapping[str, Literal["maximize", "minimize"]] | None = None,
    max_trials: int = 20000,
    progress_cb: Callable[[int, str], None] | None = None,
) -> WorksheetSimulationResult:
    """路径 A 工作表向量化蒙特卡洛模拟（独立假设分布抽样，支持分块运行至 200,000 次且同种子可复现）。"""
    import numpy as np

    if ws.build_status == "failed" or not ws.options or not ws.formulas:
        raise ValueError("当前工作表建模未成功，无法执行不确定性模拟；请先重新建模。")
    for expr in ws.formulas.values():
        validate_expression_ast(expr)
    for c_expr in ws.hard_constraints:
        validate_expression_ast(c_expr)

    t0 = time.monotonic()
    eff_trials = max(100, min(int(max_trials), int(trials)))
    eff_seed = int(seed)
    eff_ranking: RankingMode = ranking_mode or ws.ranking_mode or "weighted"

    eff_objectives: list[WorksheetObjective] = []
    for obj in ws.objectives:
        new_w = _safe_float((objective_weights or {}).get(obj.key))
        raw_d = (objective_directions or {}).get(obj.key)
        new_d = raw_d if raw_d in ("maximize", "minimize") else obj.direction
        eff_objectives.append(
            obj.model_copy(
                update={
                    "weight": round(max(0.0, new_w), 4) if new_w is not None else obj.weight,
                    "direction": new_d,
                }
            )
        )
    if not eff_objectives and ws.outcome_key:
        meta = next((m for m in ws.ui_metrics if m.key == ws.outcome_key), None)
        eff_objectives = [
            WorksheetObjective(
                key=ws.outcome_key,
                label=meta.label if meta else ws.outcome_key,
                unit=meta.unit if meta else "",
                direction=meta.direction if meta else "maximize",
                weight=1.0,
            )
        ]

    primary_obj = max(eff_objectives, key=lambda o: o.weight) if eff_objectives else WorksheetObjective(
        key=ws.outcome_key, label=ws.outcome_key, unit="", direction="maximize", weight=1.0
    )
    ordered_objs = sorted(eff_objectives, key=lambda o: -float(o.weight))

    # 解析每个参数的抽样配置：假设类默认三角分布 (lo, val, hi)；实测类默认不扰动（可显式开启）
    base_values: dict[str, float] = {p.key: float(p.value) for p in ws.parameters}
    for k, v in (overrides or {}).items():
        fv = _safe_float(v)
        if fv is not None and k in base_values:
            base_values[k] = fv

    dist_specs: list[dict[str, Any]] = []
    perturbed_meta: list[dict[str, Any]] = []
    for p in ws.parameters:
        cfg_src: Mapping[str, Any] = {}
        if isinstance(p.distribution, Mapping):
            cfg_src = dict(p.distribution)
        if distributions and isinstance(distributions.get(p.key), Mapping):
            cfg_src = {**cfg_src, **dict(distributions[p.key])}
        default_enabled = p.provenance == "assumption" or p.distribution_source in ("history", "forecast")
        enabled = bool(cfg_src.get("enabled", default_enabled))
        cur_val = base_values[p.key]
        lo = _safe_float(cfg_src.get("low"))
        hi = _safe_float(cfg_src.get("high"))
        if lo is None:
            lo = float(p.range[0])
        if hi is None:
            hi = float(p.range[1])
        if hi < lo:
            lo, hi = hi, lo
        kind = str(cfg_src.get("kind") or ("normal" if p.distribution_source in ("history", "forecast") else "triangular")).strip().lower()
        if kind not in ("triangular", "normal", "uniform"):
            kind = "triangular"
        if not enabled or (kind in ("triangular", "uniform") and math.isclose(hi, lo, abs_tol=1e-12)):
            continue
        mode_val = _safe_float(cfg_src.get("mode"))
        if mode_val is None:
            mode_val = cur_val
        mode_val = max(lo, min(hi, mode_val))
        mean_val = _safe_float(cfg_src.get("mean"))
        if mean_val is None:
            mean_val = cur_val
        std_val = _safe_float(cfg_src.get("std"))
        if std_val is None or std_val <= 0:
            std_val = max((hi - lo) / 6.0, abs(cur_val) * 0.05, 1e-6)
        spec_item = {
            "key": p.key,
            "label": p.label,
            "provenance": p.provenance,
            "distribution_source": p.distribution_source,
            "distribution_note": p.distribution_note,
            "kind": kind,
            "low": lo,
            "high": hi,
            "mode": mode_val,
            "mean": mean_val,
            "std": std_val,
        }
        dist_specs.append(spec_item)
        perturbed_meta.append(
            {
                "key": p.key,
                "label": p.label,
                "provenance": p.provenance,
                "distribution_source": p.distribution_source,
                "distribution_note": p.distribution_note,
                "kind": kind,
                "low": round(lo, 6),
                "high": round(hi, 6),
                "mode": round(mode_val, 6) if kind == "triangular" else None,
                "mean": round(mean_val, 6) if kind == "normal" else None,
                "std": round(std_val, 6) if kind == "normal" else None,
            }
        )

    rng = np.random.default_rng(eff_seed)
    chunk_size = 50_000
    n_chunks = max(1, (eff_trials + chunk_size - 1) // chunk_size)
    opts = list(ws.options)
    n_opts = len(opts)
    opt_ids = [o.option_id for o in opts]
    is_base_flags = np.array([1 if o.is_baseline else 0 for o in opts], dtype=np.int32)

    win_counts = np.zeros(n_opts, dtype=np.int64)
    breach_counts = np.zeros(n_opts, dtype=np.int64)
    primary_chunks: list[list[Any]] = [[] for _ in range(n_opts)]

    total_done = 0
    for c_idx in range(n_chunks):
        cur_n = min(chunk_size, eff_trials - total_done)
        if cur_n <= 0:
            break
        if progress_cb is not None:
            pct = 10 + int(80 * c_idx / n_chunks)
            try:
                progress_cb(pct, f"正在执行蒙特卡洛抽样与求解（{total_done:,}/{eff_trials:,} 次）…")
            except Exception:  # noqa: BLE001
                pass

        sampled_env: dict[str, Any] = {k: v for k, v in base_values.items()}
        for ds in dist_specs:
            k = ds["key"]
            kind = ds["kind"]
            if kind == "uniform":
                sampled_env[k] = rng.uniform(ds["low"], ds["high"], size=cur_n)
            elif kind == "normal":
                arr = rng.normal(ds["mean"], ds["std"], size=cur_n)
                sampled_env[k] = np.clip(arr, ds["low"], ds["high"])
            else:
                sampled_env[k] = rng.triangular(ds["low"], ds["mode"], ds["high"], size=cur_n)

        feas_mat = np.ones((n_opts, cur_n), dtype=np.bool_)
        obj_mats: dict[str, Any] = {
            o.key: np.zeros((n_opts, cur_n), dtype=np.float64) for o in eff_objectives
        }

        for oi, opt in enumerate(opts):
            env: dict[str, Any] = {**sampled_env, **opt.levers}
            for mk, expr in ws.formulas.items():
                try:
                    arr_v = evaluate_vectorized_expression(expr, env, cur_n)
                    arr_f = np.asarray(arr_v, dtype=np.float64)
                    if arr_f.ndim == 0:
                        arr_f = np.full(cur_n, float(arr_f), dtype=np.float64)
                    arr_f = np.where(np.isfinite(arr_f), arr_f, np.nan)
                except Exception:  # noqa: BLE001
                    arr_f = np.full(cur_n, np.nan, dtype=np.float64)
                env[mk] = arr_f
            if ws.hard_constraints:
                feas_mask = evaluate_vectorized_constraints(ws.hard_constraints, env, cur_n)
                feas_mat[oi] = np.asarray(feas_mask, dtype=np.bool_)
            for obj in eff_objectives:
                v_arr = env.get(obj.key)
                if isinstance(v_arr, np.ndarray):
                    obj_mats[obj.key][oi] = v_arr
                else:
                    obj_mats[obj.key][oi] = float(v_arr or 0.0)
            pm_arr = obj_mats[primary_obj.key][oi]
            primary_chunks[oi].append(pm_arr.copy())
            breach_counts[oi] += int(cur_n - int(np.count_nonzero(feas_mat[oi])))

        # 计算每轮样本的胜出方案（与标量 ranking_mode 一致，不可行方案一票否决）
        if len(eff_objectives) <= 1 or eff_ranking == "lexicographic":
            # 词典序 / 单目标：按主目标方向比较，打平再比次目标，优先非基线
            primary_signed = obj_mats[ordered_objs[0].key].copy()
            if ordered_objs[0].direction == "minimize":
                primary_signed = -primary_signed
            primary_signed = np.where(np.logical_and(feas_mat, np.isfinite(primary_signed)), primary_signed, -np.inf)
            if len(ordered_objs) >= 2:
                sec = ordered_objs[1]
                sec_signed = obj_mats[sec.key].copy()
                if sec.direction == "minimize":
                    sec_signed = -sec_signed
                sec_finite = np.where(np.isfinite(sec_signed), sec_signed, 0.0)
                span = np.maximum(np.nanmax(np.abs(sec_finite), axis=0), 1.0)
                score_mat = primary_signed + (sec_finite / span) * 1e-6 - is_base_flags[:, None] * 1e-9
            else:
                score_mat = primary_signed - is_base_flags[:, None] * 1e-9
        else:
            total_w = sum(max(0.0, float(o.weight)) for o in eff_objectives) or 1.0
            score_mat = np.zeros((n_opts, cur_n), dtype=np.float64)
            for obj in eff_objectives:
                w = max(0.0, float(obj.weight)) / total_w
                raw_m = np.where(feas_mat, obj_mats[obj.key], np.nan)
                with np.errstate(all="ignore"):
                    lo_v = np.nanmin(raw_m, axis=0)
                    hi_v = np.nanmax(raw_m, axis=0)
                span = hi_v - lo_v
                safe_span = np.where(span > 1e-12, span, 1.0)
                norm = np.where(span > 1e-12, (raw_m - lo_v) / safe_span, 1.0)
                if obj.direction == "minimize":
                    norm = 1.0 - norm
                score_mat += w * np.where(np.isfinite(norm), norm, 0.0)
            score_mat = np.where(feas_mat, score_mat - is_base_flags[:, None] * 1e-9, -np.inf)

        any_feas = np.any(feas_mat, axis=0)
        if np.any(any_feas):
            winners = np.argmax(score_mat[:, any_feas], axis=0)
            counts = np.bincount(winners, minlength=n_opts)
            win_counts += counts

        total_done += cur_n

    win_probs: dict[str, float] = {}
    breach_probs: dict[str, float] = {}
    percentiles: dict[str, dict[str, float]] = {}
    for oi, oid in enumerate(opt_ids):
        win_probs[oid] = round(float(win_counts[oi]) / float(eff_trials), 4)
        breach_probs[oid] = round(float(breach_counts[oi]) / float(eff_trials), 4)
        all_p = np.concatenate(primary_chunks[oi]) if primary_chunks[oi] else np.array([], dtype=np.float64)
        finite_p = all_p[np.isfinite(all_p)]
        if finite_p.size > 0:
            p10, p50, p90 = np.percentile(finite_p, [10, 50, 90])
            percentiles[oid] = {
                "p10": round(float(p10), 4),
                "p50": round(float(p50), 4),
                "p90": round(float(p90), 4),
                "mean": round(float(np.mean(finite_p)), 4),
            }
        else:
            percentiles[oid] = {"p10": 0.0, "p50": 0.0, "p90": 0.0, "mean": 0.0}

    out_meta = next((m for m in ws.ui_metrics if m.key == primary_obj.key), None)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if progress_cb is not None:
        try:
            progress_cb(98, f"蒙特卡洛模拟完成（{eff_trials:,} 次，耗时 {elapsed_ms} ms）")
        except Exception:  # noqa: BLE001
            pass

    ai_cnt = sum(1 for m in perturbed_meta if m.get("distribution_source") == "ai_assumption")
    hist_cnt = sum(1 for m in perturbed_meta if m.get("distribution_source") == "history")
    fc_cnt = sum(1 for m in perturbed_meta if m.get("distribution_source") == "forecast")
    note_parts = ["参数之间按相互独立处理"]
    if hist_cnt > 0 or fc_cnt > 0:
        note_parts.append(f"含历史统计分布 {hist_cnt} 项、区间预测分布 {fc_cnt} 项")
    if ai_cnt > 0:
        note_parts.append(f"其中有 {ai_cnt} 个关键参数的波动区间仍是 AI 假设，并非实测分布")
    else:
        note_parts.append("全部扰动区间均来自历史统计或区间预测")

    return WorksheetSimulationResult(
        worksheet_id=ws.worksheet_id,
        trials=eff_trials,
        seed=eff_seed,
        elapsed_ms=elapsed_ms,
        outcome_key=primary_obj.key,
        outcome_label=primary_obj.label or (out_meta.label if out_meta else primary_obj.key),
        outcome_unit=_normalize_unit(primary_obj.unit or (out_meta.unit if out_meta else "")),
        outcome_direction=primary_obj.direction,
        ranking_mode=eff_ranking,
        win_probability_by_option=win_probs,
        breach_probability_by_option=breach_probs,
        percentiles_by_option=percentiles,
        perturbed_parameters=perturbed_meta,
        ai_assumption_param_count=ai_cnt,
        history_param_count=hist_cnt,
        forecast_param_count=fc_cnt,
        assumptions_note="；".join(note_parts) + "。",
    )


def _promo_tokenize(text: str) -> set[str]:
    low = str(text or "").lower()
    parts = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{1,}", low)
    stop = {
        "基准",
        "当前",
        "现状",
        "历史",
        "实测",
        "指标",
        "周期",
        "口径",
        "默认",
        "参数",
        "平均",
        "加权",
        "比例",
        "率",
        "月度",
        "日均",
        "合计",
        "总计",
        "rate",
        "pct",
        "ratio",
        "cnt",
        "count",
        "num",
        "qty",
        "val",
        "value",
        "cny",
        "amt",
        "amount",
        "total",
        "avg",
        "mean",
        "sum",
        "daily",
        "monthly",
        "weekly",
        "annual",
        "baseline",
        "base",
        "current",
        "metric",
        "max",
        "min",
    }
    out: set[str] = set()
    for p in parts:
        if p in stop:
            continue
        if len(p) == 1 and re.match(r"^[\u4e00-\u9fff]$", p):
            continue
        out.add(p)
        if re.match(r"^[\u4e00-\u9fff]{3,}$", p):
            for i in range(len(p) - 1):
                bg = p[i : i + 2]
                if bg not in stop:
                    out.add(bg)
    return out


def _promo_dims_compatible(p_dim: DimensionKind, m_dim: DimensionKind, *, p_unit: str, m_unit: str) -> bool:
    if "/" in p_unit or "每" in p_unit:
        return p_dim == m_dim and ("/" in m_unit or "每" in m_unit)
    if p_dim == m_dim:
        return True
    if p_dim == "rate" or m_dim == "rate":
        return p_dim == m_dim or (p_dim == "rate" and m_dim in ("scalar", "unknown"))
    if p_dim in ("scalar", "unknown") or m_dim in ("scalar", "unknown"):
        return True
    if p_dim == "unit_value" and m_dim == "currency":
        return True
    return False


def _infer_domain_and_approver(problem: str, param_labels: list[str]) -> tuple[str, str]:
    hay = f"{problem} {' '.join(param_labels)}".lower()
    if any(k in hay for k in ("产线", "排产", "排程", "teep", "oee", "达成率", "工单", "产能", "班次", "外协", "良率")):
        return "制造业与生产运营", "生产计划经理与制造总监联合审批"
    if any(k in hay for k in ("库存", "呆滞", "采购", "供应商", "物料", "交期", "bom")):
        return "供应链与采购管理", "供应链总监与财务经理联合审批"
    if any(k in hay for k in ("客流", "门店", "园区", "活动", "促销", "定价", "客单", "复购", "续费")):
        return "商业运营与增长", "运营负责人与财务分析联合审批"
    if any(k in hay for k in ("sla", "客服", "工单响应", "排班", "算力", "延迟", "故障")):
        return "运营服务与基础设施", "运营交付总监与技术负责人审批"
    return "企业自定义", "业务负责人与财务分析联合审批"


async def suggest_worksheet_promotion(
    ws: Worksheet,
    *,
    ports: DecisionPorts | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """智能识别工作表升级为受管模型所需的名称、领域、审批角色、受管语义指标绑定与硬约束，
    所有建议均经过目录存在性、量纲兼容性与 AST 语法确定性校验，最终交由人工确认后生效。
    """
    eff_ports = ports or get_decision_ports()
    principal = eff_ports.current_principal()

    try:
        all_metrics = [m for m in await eff_ports.catalog.list_metrics(principal=principal) if m.actionable]
    except Exception:  # noqa: BLE001
        all_metrics = []
    try:
        all_entities = await eff_ports.catalog.list_entities(principal=principal)
    except Exception:  # noqa: BLE001
        all_entities = []

    metric_by_key = {m.key: m for m in all_metrics}
    metric_dims = {
        m.key: infer_dimension(unit=m.unit, key=m.key, label=m.name) for m in all_metrics
    }
    param_by_key = {p.key: p for p in ws.parameters}
    param_roles = {p.key: _infer_worksheet_param_role(p) for p in ws.parameters}

    # 1. 识别已内嵌在工作表来源/证据中的受管口径（metric://...）
    existing_metric_by_param: dict[str, str] = {}
    for p in ws.parameters:
        for src_cand in (p.evidence_source or "", p.source or ""):
            m_hit = re.search(r"metric://([a-zA-Z0-9_.-]+)", src_cand)
            if m_hit and m_hit.group(1) in metric_by_key:
                existing_metric_by_param[p.key] = m_hit.group(1)
                break

    def_industry, def_approver = _infer_domain_and_approver(ws.problem, [p.label for p in ws.parameters])
    out_title = _shorten_title(ws.problem, max_len=36) or ws.problem[:36]
    out_industry = def_industry
    out_approver = def_approver
    generated_by: Literal["llm", "deterministic"] = "deterministic"
    llm_bindings: dict[str, dict[str, Any]] = {}
    llm_constraints: list[dict[str, str]] = []

    # 2. 可选单次 LLM 语义识别（仅允许从真实目录 metric_key 中挑选，严禁编造指标）
    if use_llm and ws.parameters:
        sys_prompt = (
            "你是企业决策治理架构师。请分析这份假设推演工作表，为其升级为「受管决策模型」提供建议配置。\n"
            "硬性规则：\n"
            "1. `bindings` 里的 `metric_key` 必须严格来自给定 `catalog_metrics` 的 `key`，严禁编造不存在的指标。\n"
            "2. 仅给 `role == 'historical_fact'`（基准/历史实测类）参数绑定语义指标；"
            "`role == 'effect_assumption'`（每加班1小时提升、外协改善幅度等行动效果假设）严禁绑定历史指标。\n"
            "3. 绑定前必须核对量纲一致（例如百分比/比率不能绑定人次或金额）。\n"
            "4. `hard_constraints` 里的 `expr` 必须是合法比较式且只引用给定 `formula_vars` 中的变量。\n"
            "只输出单个 JSON 对象：{\"title\": \"...\", \"industry\": \"...\", \"approver_role\": \"...\", "
            "\"bindings\": [{\"param_key\": \"...\", \"metric_key\": \"...\", \"confidence\": \"high|medium|low\", \"reason\": \"...\"}], "
            "\"hard_constraints\": [{\"expr\": \"...\", \"reason\": \"...\"}]}。"
        )
        formula_vars = sorted(
            {p.key for p in ws.parameters}
            | set(ws.formulas.keys())
            | {lk for o in ws.options for lk in o.levers}
        )
        user_payload = {
            "problem": ws.problem[:240],
            "parameters": [
                {
                    "key": p.key,
                    "label": p.label,
                    "unit": p.unit,
                    "dimension": p.resolved_dimension(),
                    "provenance": p.provenance,
                    "role": param_roles[p.key],
                    "current_source": p.source[:100],
                    "already_metric_key": existing_metric_by_param.get(p.key),
                }
                for p in ws.parameters
            ],
            "formulas": ws.formulas,
            "formula_vars": formula_vars,
            "existing_hard_constraints": ws.hard_constraints,
            "catalog_metrics": [
                {
                    "key": m.key,
                    "name": m.name,
                    "unit": m.unit,
                    "dimension": metric_dims[m.key],
                    "description": (m.description or "")[:80],
                }
                for m in all_metrics[:40]
            ],
            "catalog_entities": [
                {"key": e.key, "label": e.label, "description": (e.description or "")[:60]}
                for e in all_entities[:20]
            ],
        }
        try:
            parsed, model_id, _ = await eff_ports.llm.complete_json(
                sys_prompt,
                json.dumps(user_payload, ensure_ascii=False),
                temperature=0.0,
                timeout_s=25.0,
            )
            if isinstance(parsed, Mapping) and model_id is not None:
                generated_by = "llm"
                if isinstance(parsed.get("title"), str) and parsed["title"].strip():
                    out_title = parsed["title"].strip()[:60]
                if isinstance(parsed.get("industry"), str) and parsed["industry"].strip():
                    out_industry = parsed["industry"].strip()[:40]
                if isinstance(parsed.get("approver_role"), str) and parsed["approver_role"].strip():
                    out_approver = parsed["approver_role"].strip()[:60]
                if isinstance(parsed.get("bindings"), list):
                    for item in parsed["bindings"]:
                        if not isinstance(item, Mapping):
                            continue
                        pk = str(item.get("param_key") or "").strip()
                        mk = str(item.get("metric_key") or "").strip()
                        if pk in param_by_key and mk in metric_by_key:
                            llm_bindings[pk] = {
                                "metric_key": mk,
                                "confidence": str(item.get("confidence") or "medium").lower(),
                                "reason": str(item.get("reason") or "由模型语义匹配推荐").strip()[:120],
                            }
                if isinstance(parsed.get("hard_constraints"), list):
                    for item in parsed["hard_constraints"][:8]:
                        if isinstance(item, Mapping):
                            expr = str(item.get("expr") or "").strip()
                            reason = str(item.get("reason") or "建议补充业务硬红线").strip()[:120]
                            if expr:
                                llm_constraints.append({"expr": expr, "reason": reason})
                        elif isinstance(item, str) and item.strip():
                            llm_constraints.append({"expr": item.strip(), "reason": "建议补充业务硬红线"})
        except Exception:  # noqa: BLE001
            pass

    # 3. 确定性校验与兜底匹配（确保零幻觉、量纲一致、效果假设不误绑）
    suggested_bindings: list[dict[str, Any]] = []
    unmatched_params: list[dict[str, Any]] = []
    used_metric_keys: set[str] = set()

    for p in ws.parameters:
        role = param_roles[p.key]
        p_dim = p.resolved_dimension()
        ex_mk = existing_metric_by_param.get(p.key)

        if ex_mk and ex_mk in metric_by_key:
            m = metric_by_key[ex_mk]
            m_dim = metric_dims[ex_mk]
            dim_ok = _promo_dims_compatible(p_dim, m_dim, p_unit=p.unit, m_unit=m.unit)
            used_metric_keys.add(ex_mk)
            suggested_bindings.append(
                {
                    "param_key": p.key,
                    "param_label": p.label,
                    "param_unit": p.unit,
                    "param_dimension": p_dim,
                    "param_role": "historical_fact",
                    "binding": f"metric://{m.key}",
                    "metric_key": m.key,
                    "metric_name": m.name,
                    "metric_unit": m.unit,
                    "metric_dimension": m_dim,
                    "dimension_ok": dim_ok,
                    "confidence": "high",
                    "already_bound": True,
                    "recommended": dim_ok,
                    "reason": f"工作表已引用该受管口径「{m.name}」，升级后评估将自动拉取最新实测值",
                }
            )
            continue

        if role == "effect_assumption":
            unmatched_params.append(
                {
                    "param_key": p.key,
                    "param_label": p.label,
                    "param_role": role,
                    "reason": "属于行动效果假设（非历史实测指标），建议保持手工设定或结合试点实验校准，不绑定历史口径",
                }
            )
            continue

        chosen_mk: str | None = None
        chosen_conf = "medium"
        chosen_reason = ""

        llm_pick = llm_bindings.get(p.key)
        if llm_pick:
            mk = llm_pick["metric_key"]
            m = metric_by_key[mk]
            m_dim = metric_dims[mk]
            if _promo_dims_compatible(p_dim, m_dim, p_unit=p.unit, m_unit=m.unit):
                chosen_mk = mk
                chosen_conf = llm_pick["confidence"] if llm_pick["confidence"] in ("high", "medium", "low") else "medium"
                chosen_reason = llm_pick["reason"]

        if chosen_mk is None and role == "historical_fact" and all_metrics:
            # 若 LLM 已成功识别且未绑定该参数，仅允许精确 key 匹配兜底，避免无关词元误绑
            exact_m = next(
                (
                    m
                    for m in all_metrics
                    if m.key not in used_metric_keys
                    and m.key.lower() == p.key.lower()
                    and _promo_dims_compatible(p_dim, metric_dims[m.key], p_unit=p.unit, m_unit=m.unit)
                ),
                None,
            )
            if exact_m is not None:
                chosen_mk = exact_m.key
                chosen_conf = "high"
                chosen_reason = f"参数键名与受管口径「{exact_m.name}」完全一致且量纲匹配"
            elif generated_by != "llm":
                p_toks = _promo_tokenize(f"{p.key} {p.label}")
                best: tuple[int, str] | None = None
                for m in all_metrics:
                    if m.key in used_metric_keys:
                        continue
                    if not _promo_dims_compatible(p_dim, metric_dims[m.key], p_unit=p.unit, m_unit=m.unit):
                        continue
                    m_toks = _promo_tokenize(f"{m.key} {m.name} {' '.join(m.aliases or [])}")
                    ov = len(p_toks & m_toks)
                    if ov > 0 and (best is None or ov > best[0]):
                        best = (ov, m.key)
                if best is not None:
                    chosen_mk = best[1]
                    chosen_conf = "high" if best[0] >= 3 else "medium"
                    chosen_reason = f"按名称与量纲（{p_dim}）自动匹配受管口径「{metric_by_key[chosen_mk].name}」"

        if chosen_mk and chosen_mk in metric_by_key:
            m = metric_by_key[chosen_mk]
            m_dim = metric_dims[chosen_mk]
            used_metric_keys.add(chosen_mk)
            suggested_bindings.append(
                {
                    "param_key": p.key,
                    "param_label": p.label,
                    "param_unit": p.unit,
                    "param_dimension": p_dim,
                    "param_role": role,
                    "binding": f"metric://{m.key}",
                    "metric_key": m.key,
                    "metric_name": m.name,
                    "metric_unit": m.unit,
                    "metric_dimension": m_dim,
                    "dimension_ok": True,
                    "confidence": chosen_conf,
                    "already_bound": False,
                    "recommended": True,
                    "reason": chosen_reason,
                }
            )
        else:
            unmatched_params.append(
                {
                    "param_key": p.key,
                    "param_label": p.label,
                    "param_role": role,
                    "reason": (
                        "目录中暂未找到量纲与语义完全匹配的受管指标，升级后可在评估表单中手工填报"
                        if role == "historical_fact"
                        else "属于业务配置参数（如预算、单价、工时上限），评估时按具体场景由业务人员输入"
                    ),
                }
            )

    # 4. 校验并合并硬约束（保留原工作表硬约束 + 过滤掉语法或变量非法的 AI 建议）
    known_vars = {p.key for p in ws.parameters} | set(ws.formulas.keys()) | {lk for o in ws.options for lk in o.levers}
    var_dims_all: dict[str, DimensionKind] = {p.key: p.resolved_dimension() for p in ws.parameters}
    for o in ws.options:
        for lk in o.levers:
            lm = o.lever_meta.get(lk) or {}
            var_dims_all.setdefault(lk, infer_dimension(unit=lm.get("unit"), key=lk, label=lm.get("label")))

    suggested_constraints: list[dict[str, Any]] = []
    seen_exprs: set[str] = set()
    for c_expr in ws.hard_constraints:
        cs = str(c_expr or "").strip()
        if cs and cs not in seen_exprs:
            seen_exprs.add(cs)
            suggested_constraints.append({"expr": cs, "reason": "继承自当前工作表已验证硬约束", "existing": True})
    for item in llm_constraints:
        cs = item["expr"]
        if not cs or cs in seen_exprs:
            continue
        try:
            validate_expression_ast(cs)
            refs = _collect_referenced_names({}, [cs])
            if not refs or not refs.issubset(known_vars):
                continue
            dim_chk = validate_formula_dimensions(ws.formulas, var_dims_all, [cs])
            if not dim_chk.get("ok"):
                continue
            seen_exprs.add(cs)
            suggested_constraints.append({"expr": cs, "reason": item["reason"], "existing": False})
        except ConstraintSyntaxError:
            continue

    rec_cnt = sum(1 for b in suggested_bindings if b["recommended"])
    summary = (
        f"已识别 {rec_cnt} 项可绑定受管语义指标（升级后评估自动取数）、"
        f"{len(unmatched_params)} 项建议保持手工/场景填报，请逐项核对确认后再创建受管模型草稿。"
    )
    return {
        "worksheet_id": ws.worksheet_id,
        "generated_by": generated_by,
        "title": out_title,
        "industry": out_industry,
        "approver_role": out_approver,
        "suggested_bindings": suggested_bindings,
        "unmatched_params": unmatched_params,
        "suggested_hard_constraints": suggested_constraints,
        "summary": summary,
    }


__all__ = [
    "create_worksheet",
    "evaluate_worksheet",
    "promote_worksheet_to_model",
    "rebuild_worksheet",
    "simulate_worksheet",
    "suggest_worksheet_promotion",
]
