"""统一入口判断（`decision.intake`）单元测试：

覆盖：
- 单次 LLM 调用正确分类 `not_decision` / `open_goal` / `tradeoff`；
- 严格校验 `matched_model_id`：LLM 幻觉编造不存在的模型 ID 自动置空，不误配；
- 无 LLM 或调用异常时零正则拦截，一律平滑回退 `open_goal`。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentlab_harness.decision.adapters.local import CallableLLMPort, build_local_ports
from agentlab_harness.decision.intake import clear_intake_cache, run_intake


@pytest.mark.asyncio
async def test_intake_fallback_without_llm_never_blocks_with_regex(tmp_path: Path) -> None:
    clear_intake_cache()
    ports = build_local_ports(storage_dir=tmp_path)

    # 即使输入看起来像摘要总结，离线/无 LLM 模式下也绝不使用脆弱正则硬拦
    for q in ("如何才能够提升客流量", "给出最新一个月 AI 总结", ""):
        res = await run_intake(q, ports=ports, use_llm=False)
        assert res.intent == "open_goal"
        assert res.judged_by == "fallback"
        assert res.matched_model_id is None
        assert len(res.available_models) >= 9


@pytest.mark.asyncio
async def test_intake_llm_classifies_not_decision_open_goal_and_tradeoff(tmp_path: Path) -> None:
    clear_intake_cache()
    calls: list[str] = []

    async def fake_llm(system: str, user: str) -> dict[str, Any]:
        calls.append(user)
        q_line = user.split("\n", 1)[-1]
        if '"user_problem": "给出最新一个月总结"' in q_line:
            return {
                "intent": "not_decision",
                "matched_model_id": None,
                "refined_problem": "给出最新一个月业务摘要",
                "reason": "该请求属于信息汇总与回顾，尚未明确需要权衡的行动方案。",
                "rephrase_suggestions": [
                    "对比加大周末促销与优化陈列两种提升客流方案的投入产出",
                    "测算下月营销预算在不同渠道间的分配方案",
                ],
            }
        if '"user_problem": "客户发起 500 套急单' in q_line:
            return {
                "intent": "tradeoff",
                "matched_model_id": "mfg-order-quote-gate@1.0.0",
                "refined_problem": "500 套急单按 420 元是否接单或分批提价交付",
                "reason": "命中制造业急单接单与报价门禁受管模型。",
                "rephrase_suggestions": [],
            }
        return {
            "intent": "open_goal",
            "matched_model_id": None,
            "refined_problem": "提升线下门店客流量与转化",
            "reason": "属于开放式经营改进目标，适合进入假设推演工作表。",
            "rephrase_suggestions": [],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(fake_llm, model_id="test-judge-llm"))

    r1 = await run_intake("给出最新一个月总结", ports=ports, use_llm=True)
    assert r1.intent == "not_decision"
    assert r1.judged_by == "llm"
    assert r1.matched_model_id is None
    assert len(r1.rephrase_suggestions) == 2

    r2 = await run_intake("客户发起 500 套急单，目标价 420 元是否接单", ports=ports, use_llm=True)
    assert r2.intent == "tradeoff"
    assert r2.matched_model_id == "mfg-order-quote-gate"

    r3 = await run_intake("如何才能够提升客流量", ports=ports, use_llm=True)
    assert r3.intent == "open_goal"
    assert r3.matched_model_id is None

    # 同一输入命中缓存，不重复调 LLM
    prev_calls = len(calls)
    r3_cached = await run_intake("如何才能够提升客流量", ports=ports, use_llm=True)
    assert r3_cached.intent == "open_goal"
    assert len(calls) == prev_calls


@pytest.mark.asyncio
async def test_intake_strips_hallucinated_model_id(tmp_path: Path) -> None:
    clear_intake_cache()

    async def hallucinating_llm(system: str, user: str) -> dict[str, Any]:
        return {
            "intent": "tradeoff",
            "matched_model_id": "non-existent-hallucinated-model-999",
            "refined_problem": "自定义渠道定价权衡",
            "reason": "尝试匹配不存在模型",
            "rephrase_suggestions": [],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(hallucinating_llm, model_id="test-llm"))
    res = await run_intake("对比两种新品会员定价策略", ports=ports, use_llm=True)
    assert res.intent == "tradeoff"
    assert res.matched_model_id is None


@pytest.mark.asyncio
async def test_intake_exception_falls_back_cleanly(tmp_path: Path) -> None:
    clear_intake_cache()

    async def broken_llm(system: str, user: str) -> dict[str, Any]:
        raise RuntimeError("upstream timeout")

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(broken_llm))
    res = await run_intake("如何提升复购", ports=ports, use_llm=True)
    assert res.intent == "open_goal"
    assert res.judged_by == "fallback"
