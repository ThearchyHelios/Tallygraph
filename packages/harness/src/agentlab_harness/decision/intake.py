"""统一决策入口判断（`decision.intake`，纯内核零 `app.*` 依赖）。

彻底取代旧架构中彼此割裂的 LLM Gate 1、正则 Gate 1 与关键词原型路由：
1. **单次 LLM 调用**：同时完成「意图分类（`not_decision` / `open_goal` / `tradeoff`）」与「已发布受管模型匹配」；
2. **严格模型校验**：LLM 返回的 `matched_model_id` 必须存在于已发布模型集合中，否则自动置空并进入路径 A；
3. **无 LLM 或异常时零正则拦截**：一律回退为 `open_goal`，直接进入路径 A 假设推演工作表，永不误拦用户。
"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentlab_harness.decision.models.builtin import list_builtin_models
from agentlab_harness.decision.ports import DecisionPorts, TurnContext, get_decision_ports

IntakeIntent = Literal["not_decision", "open_goal", "tradeoff"]

INTAKE_SYSTEM_PROMPT = (
    "你是企业决策智能系统的统一入口路由器。请精简思考过程，判断用户当前输入属于哪类诉求，"
    "并检查是否精准匹配已发布的企业受管决策模型，只输出单个紧凑 JSON 对象。\n"
    "分类标准（intent 必须严格三选一）：\n"
    "1. not_decision：纯信息查询、历史报表汇总、数据核对或摘要总结"
    "（例如「给出最新一个月 AI 总结」「上月销售额是多少」「列出前 10 大客户」），"
    "没有任何业务行动或经营改进诉求。\n"
    "2. open_goal：明确的经营改进、增长、降本、提效、风控等行动目标"
    "（例如「如何才能够提升客流量」「怎么降低客户流失」「怎样减少库存积压」），"
    "或者用户要权衡的行动问题没有匹配的已发布受管模型。系统会带入假设推演工作表。\n"
    "3. tradeoff：用户提出明确的方案权衡、定价、报价、排产、预算分配、促销或处置决策，"
    "且精准匹配下方 `published_models` 中的某一个模型。\n"
    "硬约束：\n"
    "- `matched_model_id` 只能填写 `published_models` 中已有的 `model_id`，严禁凭空编造；若没有高度匹配的模型，一律填 null。\n"
    "- 严禁把跨行业或商业运营问题错配到制造业急单报价模型。\n"
    "- 当 `intent` 为 `not_decision` 时，结合上下文真实数据给出 2~3 条具体的 `rephrase_suggestions`（一句话行动决策改写建议）。\n"
    "- `reason` 用一两句自然、直白、不带内部术语的中文说明判定理由。\n"
    "- 只输出单个合法 JSON 对象（字段：intent, matched_model_id, refined_problem, reason, rephrase_suggestions）。"
)

_CACHE_MAX = 128
_CACHE_TTL_S = 600.0
_INTAKE_CACHE: OrderedDict[tuple[str, ...], tuple[float, dict[str, Any]]] = OrderedDict()


def clear_intake_cache() -> None:
    _INTAKE_CACHE.clear()


def _cache_get(key: tuple[str, ...]) -> dict[str, Any] | None:
    item = _INTAKE_CACHE.get(key)
    if item is None:
        return None
    ts, val = item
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
    """统一入口判断结果（决定走提示改写、路径 A 工作表还是路径 B 受管决策）。"""

    intent: IntakeIntent
    matched_model_id: str | None = None
    refined_problem: str = ""
    reason: str
    rephrase_suggestions: list[str] = Field(default_factory=list)
    judged_by: Literal["llm", "fallback"]
    judge_model: str | None = None
    turn_context: dict[str, Any] | None = None
    available_models: list[dict[str, Any]] = Field(default_factory=list)


async def _load_published_models(ports: DecisionPorts) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for m in list_builtin_models():
        if m.status == "published":
            by_id[m.model_id] = m.to_summary_dict()
    try:
        stored = await ports.repository.list_models(status="published")
        for raw in stored:
            if isinstance(raw, Mapping) and raw.get("model_id"):
                mid = str(raw["model_id"])
                by_id[mid] = {
                    "model_id": mid,
                    "version": str(raw.get("version") or "1.0.0"),
                    "title": str(raw.get("title") or mid),
                    "description": str(raw.get("description") or ""),
                    "industry": str(raw.get("industry") or ""),
                    "decision_domain": str(raw.get("decision_domain") or ""),
                    "source": str(raw.get("source") or "custom"),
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

    matched_raw = parsed.get("matched_model_id")
    matched = str(matched_raw).strip() if matched_raw is not None else ""
    if matched and "@" in matched:
        matched = matched.split("@", 1)[0]
    if matched not in valid_model_ids:
        matched = ""
    if intent == "not_decision":
        matched = ""

    refined = str(parsed.get("refined_problem") or "").strip()[:240] or clean_problem
    reason = str(parsed.get("reason") or "").strip()[:320]
    if not reason:
        if intent == "not_decision":
            reason = "这更像是一次信息查询或报表总结，尚未明确要权衡的业务行动方案。"
        elif matched:
            reason = f"已识别为结构化权衡决策，匹配到受管模型「{matched}」。"
        else:
            reason = "已识别为开放式经营改进目标，将为您建立假设推演工作表。"

    rephrases: list[str] = []
    if intent == "not_decision" and isinstance(parsed.get("rephrase_suggestions"), list):
        for s in parsed["rephrase_suggestions"][:4]:
            txt = str(s or "").strip()
            if txt:
                rephrases.append(txt[:200])

    return IntakeResult(
        intent=intent,
        matched_model_id=matched or None,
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
    """统一入口判断：一次 LLM 调用完成意图分类与受管模型匹配；无 LLM 时直接进假设推演不拦截。"""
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
        clean_q = str(eff_turn.question or "").strip()

    turn_dict = eff_turn.model_dump(mode="json") if eff_turn is not None else None
    available_models = await _load_published_models(eff_ports)
    valid_model_ids = {str(m["model_id"]) for m in available_models}

    fallback_result = IntakeResult(
        intent="open_goal",
        matched_model_id=None,
        refined_problem=clean_q,
        reason="已进入假设推演工作表，可直接在工作表中调整假设并查看敏感性与盈亏平衡。",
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
    cache_key = (type(eff_ports.llm).__name__, clean_q, turn_sig, models_sig)
    cached = _cache_get(cache_key)
    if cached is not None:
        cached["turn_context"] = turn_dict
        cached["available_models"] = available_models
        return IntakeResult.model_validate(cached)

    user_payload: dict[str, Any] = {
        "user_problem": clean_q[:320],
        "published_models": [
            {
                "model_id": m["model_id"],
                "title": m["title"],
                "industry": m.get("industry", ""),
                "description": str(m.get("description") or "")[:160],
            }
            for m in available_models[:16]
        ],
    }
    if eff_turn is not None:
        user_payload["ask_data_turn"] = {
            "question": eff_turn.question[:180],
            "answer_excerpt": eff_turn.answer_excerpt[:260],
            "tables": eff_turn.tables[:6],
            "numeric_highlights": eff_turn.numeric_highlights[:4],
            "matched_metrics": [
                {"key": m.get("key"), "name": m.get("name"), "unit": m.get("unit"), "actionable": m.get("actionable")}
                for m in eff_turn.matched_metrics[:5]
                if isinstance(m, Mapping)
            ],
        }

    user_prompt = (
        "请判断以下请求并输出单个 JSON 对象（字段：intent, matched_model_id, refined_problem, reason, rephrase_suggestions）：\n"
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
    "clear_intake_cache",
    "run_intake",
]
