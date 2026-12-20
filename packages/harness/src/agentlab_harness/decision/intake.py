"""统一入口判断（`decision.intake`，纯内核零 `app.*` 依赖）。

设计铁律：
1. **单次 LLM 调用完成意图分类、问题形态识别与受管模型匹配**；
2. **禁止任何正则表达式或关键词词典充当 Gate 1 拦截器**：无 LLM 或调用超时时，直接平滑进入
   路径 A 假设推演工作表（`intent="open_goal"`, `problem_shape="compare_options"`），绝不死拦；
3. **区分四种问题形态（`problem_shape`）**：
   - `compare_options`：少量可列举行动方案对比 → 工作表或受管模型；
   - `combinatorial`：组合优化（排产排序、排班、下料、多产线多订单分配）→ 命中求解器走路径 B，
     未命中则如实告知（`solver_available=False`）并提供降级为少量方案对比的入口；
   - `diagnostic`：归因诊断（良率为什么下降、客流为何下滑）→ 引导回问数「异动归因」；
   - `realtime_control`：毫秒/分钟级实时闭环控制（L4）→ 如实拒答，建议交由 MES/APC/SCADA；
4. **严格验证 `matched_model_id`**：必须是当前已发布受管模型目录中真实存在的 `model_id`。
"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentlab_harness.decision.model import ProblemShape
from agentlab_harness.decision.models.builtin import list_builtin_models
from agentlab_harness.decision.ports import DecisionPorts, TurnContext, get_decision_ports

IntakeIntent = Literal["not_decision", "open_goal", "tradeoff"]

INTAKE_SYSTEM_PROMPT = (
    "你是企业决策智能系统的统一入口路由器。请精简思考过程，判断用户当前输入属于哪类诉求（`intent`）"
    "以及属于哪种问题形态（`problem_shape`），并检查是否精准匹配已发布的企业受管决策模型，只输出单个紧凑 JSON 对象。\n\n"
    "一、问题形态（`problem_shape`，必须严格五选一）：\n"
    "1. `compare_options`：少量可列举行动方案的权衡或目标改进（例如「产能缺口：加班、外协还是延期」「设备大修还是带病运行」"
    "「如何提升客流量」「500 套急单按 420 元是否接单」「预算分配/促销定价」）；纯查数/汇总也归此默认值。\n"
    "2. `combinatorial`：方案空间组合爆炸的离散排程/优化问题（例如「下周 12 张工单在 3 条产线怎么排序」「多班次员工排班」"
    "「卷材下料切割排版」「多车多点路径规划」「多仓库多原料配比优化」）。严禁让 LLM 手列 3 个方案冒充全局最优；若 `published_models` 中存在对应的专用组合求解器模型"
    "（例如 `mfg-job-sequencing` 对应多工单多产线排序排程），必须精准匹配该 `model_id` 并输出 `intent=\"tradeoff\"`；若无对应求解器模型"
    "（例如员工排班、下料配比、车辆路径），必须填 `matched_model_id=null` 并输出 `intent=\"open_goal\"`。\n"
    "3. `diagnostic`：纯归因诊断或原因排查（例如「良率为什么下降」「昨天客流为什么下滑」「毛利率为何下跌」），"
    "尚未提出要权衡哪几个行动方案。\n"
    "4. `forecast`：纯未来数值或趋势预测（例如「下个月销量大概多少」「预测未来 3 个月营收走势」「预计下季度客流能到多少」），"
    "尚未明确基于预测要对比哪些备货、排产或预算行动方案。\n"
    "5. `realtime_control`：毫秒至分钟级实时闭环设备/工艺参数控制（L4 级别，例如「实时自动调节窑炉温度与转速」「PLC 闭环控制」），"
    "超出企业经营与运营决策工作台边界。\n\n"
    "二、诉求分类（`intent`，必须严格三选一）：\n"
    "1. `not_decision`：纯信息查询/历史报表汇总/摘要，或者属于 `diagnostic`（归因诊断）、`forecast`（纯趋势预测）与 `realtime_control`（实时闭环控制）。\n"
    "2. `open_goal`：明确的业务/运营/产线改进目标或行动权衡，但没有精准匹配的已发布受管模型（含未匹配求解器的 `combinatorial` 问题）。\n"
    "3. `tradeoff`：明确的方案权衡、报价、排产、预算分配、促销或处置决策，且精准匹配下方 `published_models` 中的某一个模型。\n\n"
    "三、硬约束：\n"
    "- `matched_model_id` 只能填写 `published_models` 中已有的 `model_id`，严禁凭空编造；没有高度匹配的模型一律填 null。\n"
    "- 严禁把跨行业、产线产能缺口（加班/外协/延期）、设备运维或商业客流问题错配到不相关的受管模型；若无专门模型覆盖，必须返回 `intent=\"open_goal\"`、`matched_model_id=null`，交由路径 A 假设推演工作表按真实目标与硬约束建模。\n"
    "- 当 `problem_shape` 为 `combinatorial` 且无匹配求解器时，`reason` 只需说明该问题属于组合优化、需要专用求解器，**禁止**写「已交由路径 A 工作表建模」（系统会停留在诚实告知卡片由用户决定是否降级）。\n"
    "- 当 `matched_model_id` 不为 null 时，请对照该模型的 `option_summaries`，如果用户原话明确提到了该模型未涵盖的候选行动方案（例如模型只评估扩容和外包，但用户还提了「引导自助渠道」），务必把未涵盖的行动短语写入 `uncovered_actions` 数组（否则填 `[]`）。\n"
    "- 当 `problem_shape` 为 `diagnostic`、`forecast` 或 `realtime_control` 时，`intent` 必须为 `not_decision`，`matched_model_id` 必须为 null。\n"
    "- 当 `intent` 为 `not_decision`（且非 `realtime_control`）时，结合上下文给出 2~3 条具体的 `rephrase_suggestions`（一句话行动决策改写建议）。\n"
    "- `reason` 用一两句自然、直白、不带内部术语的中文说明判定理由。\n"
    "- 只输出单个合法 JSON 对象（字段：intent, problem_shape, matched_model_id, uncovered_actions, refined_problem, reason, rephrase_suggestions）。"
)

_CACHE_MAX = 128
_CACHE_TTL_S = 600.0
_INTAKE_CACHE: OrderedDict[tuple[str, ...], tuple[float, dict[str, Any]]] = OrderedDict()
# 兜底通用财务模板仅保留在模型库供手工选用，不参与入口自动匹配，避免抢走产线/运营等专属场景去路径 A 量身建模
_NON_AUTOMATCH_MODEL_IDS = frozenset({"universal-scenario-decision"})


def clear_intake_cache() -> None:
    _INTAKE_CACHE.clear()


def _cache_get(key: tuple[str, ...]) -> dict[str, Any] | None:
    entry = _INTAKE_CACHE.get(key)
    if entry is None:
        return None
    ts, val = entry
    if time.monotonic() - ts > _CACHE_TTL_S:
        _INTAKE_CACHE.pop(key, None)
        return None
    _INTAKE_CACHE.move_to_end(key)
    return dict(val)


def _cache_put(key: tuple[str, ...], val: dict[str, Any]) -> None:
    _INTAKE_CACHE[key] = (time.monotonic(), dict(val))
    _INTAKE_CACHE.move_to_end(key)
    while len(_INTAKE_CACHE) > _CACHE_MAX:
        _INTAKE_CACHE.popitem(last=False)


class IntakeResult(BaseModel):
    """统一入口判断结果（决定走提示/分流卡片、路径 A 工作表还是路径 B 受管决策）。"""

    intent: IntakeIntent
    problem_shape: ProblemShape = "compare_options"
    solver_available: bool = True
    matched_model_id: str | None = None
    uncovered_actions: list[str] = Field(default_factory=list)
    refined_problem: str = ""
    reason: str
    rephrase_suggestions: list[str] = Field(default_factory=list)
    judged_by: Literal["llm", "fallback"]
    judge_model: str | None = None
    turn_context: dict[str, Any] | None = None
    available_models: list[dict[str, Any]] = Field(default_factory=list)


_COMBINATORIAL_NO_SOLVER_REASON = (
    "该问题属于多约束组合优化问题（排班、配比、多资源分配等），当前系统尚未注册对应的专用求解器，无法保证全局最优。"
    "您可以直接使用下方的「通用约束优化建模（LP/MILP）」起草变量、约束与目标并由确定性求解器算出参考最优分配与瓶颈影子价格，也可降级为少量方案对比工作表。"
)


async def _load_published_models(ports: DecisionPorts) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for m in list_builtin_models():
        if m.status == "published":
            d = m.to_summary_dict()
            d["key_inputs"] = [f.label for f in (m.facts or [])[:5] if f.label]
            d["option_summaries"] = [o.summary[:60] for o in (m.options or [])[:4] if o.summary]
            by_id[m.model_id] = d
    try:
        stored = await ports.repository.list_models(status="published")
        for raw in stored:
            if isinstance(raw, Mapping) and raw.get("model_id"):
                mid = str(raw["model_id"])
                raw_facts = raw.get("facts") or []
                raw_opts = raw.get("options") or []
                key_inputs = [
                    str(f.get("label") or f.get("key") or "")
                    for f in raw_facts[:5]
                    if isinstance(f, Mapping) and (f.get("label") or f.get("key"))
                ]
                option_summaries = [
                    str(o.get("summary") or "")[:60]
                    for o in raw_opts[:4]
                    if isinstance(o, Mapping) and o.get("summary")
                ]
                by_id[mid] = {
                    "model_id": mid,
                    "version": str(raw.get("version") or "1.0.0"),
                    "title": str(raw.get("title") or mid),
                    "description": str(raw.get("description") or ""),
                    "industry": str(raw.get("industry") or ""),
                    "decision_domain": str(raw.get("decision_domain") or ""),
                    "compute": str(raw.get("compute") or "formula"),
                    "solver_key": raw.get("solver_key"),
                    "source": str(raw.get("source") or "custom"),
                    "key_inputs": key_inputs,
                    "option_summaries": option_summaries,
                }
    except Exception:  # noqa: BLE001
        pass
    return list(by_id.values())


def _normalize_intake_payload(
    parsed: Any,
    *,
    clean_problem: str,
    valid_model_ids: set[str],
    model_id_name: str,
    turn_dict: dict[str, Any] | None,
    available_models: list[dict[str, Any]],
) -> IntakeResult | None:
    if not isinstance(parsed, Mapping):
        return None
    raw_intent = str(parsed.get("intent") or "").strip().lower()
    if raw_intent not in ("not_decision", "open_goal", "tradeoff"):
        return None
    intent: IntakeIntent = raw_intent  # type: ignore[assignment]

    raw_shape = str(parsed.get("problem_shape") or "compare_options").strip().lower()
    if raw_shape not in ("compare_options", "combinatorial", "diagnostic", "forecast", "realtime_control"):
        raw_shape = "compare_options"
    problem_shape: ProblemShape = raw_shape  # type: ignore[assignment]

    matched_raw = parsed.get("matched_model_id")
    matched = str(matched_raw).strip() if matched_raw is not None else ""
    if matched and "@" in matched:
        matched = matched.split("@", 1)[0]
    if matched not in valid_model_ids or matched in _NON_AUTOMATCH_MODEL_IDS:
        matched = ""
        if intent == "tradeoff" and raw_shape == "compare_options" and str(matched_raw or "").split("@", 1)[0].strip() in _NON_AUTOMATCH_MODEL_IDS:
            intent = "open_goal"

    # 强制一致性：诊断、纯预测与实时控制不进入决策模型；组合优化未命中求解器时标明 solver_available=False
    if problem_shape in ("diagnostic", "forecast", "realtime_control"):
        intent = "not_decision"
        matched = ""
    elif intent == "not_decision":
        matched = ""
    elif problem_shape == "combinatorial" and not matched:
        intent = "open_goal"

    solver_available = not (problem_shape == "combinatorial" and not matched)

    refined = str(parsed.get("refined_problem") or "").strip()[:240] or clean_problem
    reason = str(parsed.get("reason") or "").strip()[:320]
    # 组合优化且无求解器时统一使用固定诚实文案，杜绝模型输出「已交由路径 A 工作表建模」与界面停留状态自相矛盾
    if problem_shape == "combinatorial" and not matched:
        reason = _COMBINATORIAL_NO_SOLVER_REASON
    elif not reason:
        if problem_shape == "realtime_control":
            reason = "这属于毫秒至分钟级的 L4 实时闭环控制问题，应由现场 MES、APC 或 PLC 控制系统承担，不适合在经营决策工作台直接求解。"
        elif problem_shape == "diagnostic":
            reason = "这属于指标异常的原因诊断与归因排查，建议先在「问数据」中运行异动归因定位根因，再针对根因评估改进方案。"
        elif problem_shape == "forecast":
            reason = "这属于未来趋势或数值预测问题，建议先在「问数据」运行区间预测获得 P10–P90 预测范围，再基于预测区间制定备货、排产或预算决策。"
        elif intent == "not_decision":
            reason = "这更像是一次信息查询或报表总结，尚未明确要权衡的业务行动方案。"
        elif matched:
            reason = f"已识别为结构化权衡决策，匹配到受管模型「{matched}」。"
        else:
            reason = "已识别为可推演的行动改进目标，将为您建立假设推演工作表。"

    uncovered_actions: list[str] = []
    if matched and isinstance(parsed.get("uncovered_actions"), list):
        for item in parsed["uncovered_actions"][:5]:
            txt = str(item or "").strip()
            if txt and txt not in uncovered_actions:
                uncovered_actions.append(txt[:60])

    rephrases: list[str] = []
    if intent == "not_decision" and problem_shape != "realtime_control" and isinstance(parsed.get("rephrase_suggestions"), list):
        for s in parsed["rephrase_suggestions"][:4]:
            txt = str(s or "").strip()
            if txt:
                rephrases.append(txt[:200])

    return IntakeResult(
        intent=intent,
        problem_shape=problem_shape,
        solver_available=solver_available,
        matched_model_id=matched or None,
        uncovered_actions=uncovered_actions,
        refined_problem=refined,
        reason=reason,
        rephrase_suggestions=rephrases,
        judged_by="llm",
        judge_model=model_id_name,
        turn_context=turn_dict,
        available_models=available_models,
    )


async def run_intake(
    problem: str = "",
    *,
    turn_id: str | None = None,
    turn: TurnContext | None = None,
    ports: DecisionPorts | None = None,
    use_llm: bool = True,
) -> IntakeResult:
    """统一入口判断：一次 LLM 调用完成意图分类、问题形态识别与受管模型匹配；无 LLM 时直接进假设推演不拦截。"""
    eff_ports = ports or get_decision_ports()
    principal = eff_ports.current_principal()

    eff_turn = turn
    if eff_turn is None and turn_id:
        try:
            eff_turn = await eff_ports.fact_source.describe_turn(turn_id, principal=principal)
        except Exception:  # noqa: BLE001
            eff_turn = None

    clean_q = str(problem or "").strip()
    if not clean_q and eff_turn is not None:
        clean_q = str(eff_turn.root_question or eff_turn.question or "").strip()

    turn_dict = eff_turn.model_dump(mode="json") if eff_turn is not None else None
    available_models = await _load_published_models(eff_ports)
    valid_model_ids = {str(m["model_id"]) for m in available_models}

    fallback_result = IntakeResult(
        intent="open_goal",
        problem_shape="compare_options",
        solver_available=True,
        matched_model_id=None,
        refined_problem=clean_q,
        reason="已进入假设推演工作表，可直接在工作表中设定目标、硬约束与假设并查看敏感性。",
        rephrase_suggestions=[],
        judged_by="fallback",
        judge_model=None,
        turn_context=turn_dict,
        available_models=available_models,
    )

    if not use_llm or (not clean_q and eff_turn is None):
        return fallback_result

    turn_sig = (eff_turn.turn_id if eff_turn else "") + "|" + ",".join(sorted(eff_turn.tables[:5])) if eff_turn else ""
    models_sig = ",".join(sorted(valid_model_ids))
    cache_key = ("v5", type(eff_ports.llm).__name__, clean_q, turn_sig, models_sig)
    cached = _cache_get(cache_key)
    if cached is not None:
        cached["turn_context"] = turn_dict
        cached["available_models"] = available_models
        return IntakeResult.model_validate(cached)

    matchable_models = [m for m in available_models if str(m.get("model_id") or "") not in _NON_AUTOMATCH_MODEL_IDS]
    user_payload: dict[str, Any] = {
        "user_problem": clean_q[:320],
        "published_models": [
            {
                "model_id": m["model_id"],
                "title": m["title"],
                "industry": m.get("industry", ""),
                "compute": m.get("compute", "formula"),
                "solver_key": m.get("solver_key"),
                "key_inputs": m.get("key_inputs") or [],
                "option_summaries": m.get("option_summaries") or [],
                "description": str(m.get("description") or "")[:160],
            }
            for m in matchable_models[:16]
        ],
    }
    if eff_turn is not None:
        user_payload["ask_data_turn"] = {
            "root_question": (eff_turn.root_question or eff_turn.question)[:180],
            "question": eff_turn.question[:180],
            "answer_excerpt": eff_turn.answer_excerpt[:320],
            "tables": eff_turn.tables[:6],
            "numeric_highlights": eff_turn.numeric_highlights[:4],
            "matched_metrics": [
                {"key": m.get("key"), "name": m.get("name"), "unit": m.get("unit"), "actionable": m.get("actionable")}
                for m in eff_turn.matched_metrics[:5]
                if isinstance(m, Mapping)
            ],
        }

    user_prompt = (
        "请判断以下请求并输出单个 JSON 对象"
        "（字段：intent, problem_shape, matched_model_id, uncovered_actions, refined_problem, reason, rephrase_suggestions）：\n"
        + json.dumps(user_payload, ensure_ascii=False)
    )
    try:
        parsed, model_id, _note = await eff_ports.llm.complete_json(
            INTAKE_SYSTEM_PROMPT,
            user_prompt,
            temperature=0.0,
            timeout_s=30.0,
        )
        normalized = _normalize_intake_payload(
            parsed,
            clean_problem=clean_q,
            valid_model_ids=valid_model_ids,
            model_id_name=model_id or "configured_llm",
            turn_dict=turn_dict,
            available_models=available_models,
        )
        if normalized is None:
            return fallback_result
        to_cache = normalized.model_dump(mode="json")
        to_cache.pop("turn_context", None)
        to_cache.pop("available_models", None)
        _cache_put(cache_key, to_cache)
        return normalized
    except Exception:  # noqa: BLE001
        return fallback_result


__all__ = [
    "INTAKE_SYSTEM_PROMPT",
    "IntakeIntent",
    "IntakeResult",
    "ProblemShape",
    "clear_intake_cache",
    "run_intake",
]
