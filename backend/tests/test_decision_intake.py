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
    assert res.problem_shape == "compare_options"
    assert res.solver_available is True
    assert res.judged_by == "fallback"


@pytest.mark.asyncio
async def test_intake_classifies_four_problem_shapes_and_unregistered_combinatorial(tmp_path: Path) -> None:
    clear_intake_cache()

    async def shape_llm(system: str, user: str) -> dict[str, Any]:
        if "12 张工单" in user:
            return {
                "intent": "open_goal",
                "problem_shape": "combinatorial",
                "matched_model_id": None,
                "refined_problem": "下周 12 张工单在 3 条产线的最优排产排序",
                "reason": "多工单多产线排程属于组合优化问题，当前尚未注册排产求解器。",
                "rephrase_suggestions": [],
            }
        if "良率为什么下降" in user:
            return {
                "intent": "not_decision",
                "problem_shape": "diagnostic",
                "matched_model_id": "mfg-order-quote-gate",  # 故意返回模型，校验器必须清空
                "refined_problem": "排查产线良率下降根因",
                "reason": "该请求属于异常原因诊断，建议先在问数据中运行异动归因。",
                "rephrase_suggestions": ["对比更换原料批次与调整工艺参数的良率改善方案"],
            }
        if "毫秒级" in user:
            return {
                "intent": "open_goal",  # 故意返回 open_goal，校验器必须强制归为 not_decision
                "problem_shape": "realtime_control",
                "matched_model_id": None,
                "refined_problem": "毫秒级实时闭环调节炉温",
                "reason": "属于 L4 实时工艺闭环控制，应由 MES/APC 承担。",
                "rephrase_suggestions": [],
            }
        return {
            "intent": "open_goal",
            "problem_shape": "compare_options",
            "matched_model_id": None,
            "refined_problem": "B 线产能缺口 600 件：加班、外协还是延期",
            "reason": "属于少量可列举行动方案对比，适合进入假设推演工作表。",
            "rephrase_suggestions": [],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(shape_llm, model_id="shape-llm"))

    r_comb = await run_intake("下周 12 张工单在 3 条产线怎么排序？", ports=ports, use_llm=True)
    assert r_comb.problem_shape == "combinatorial"
    assert r_comb.solver_available is False
    assert r_comb.matched_model_id is None
    assert r_comb.intent == "open_goal"
    # 服务端用固定诚实文案覆盖模型自写理由，不会误称「已交由工作表建模」
    assert "未注册" in r_comb.reason
    assert "已交由路径 A" not in r_comb.reason

    r_diag = await run_intake("良率为什么下降？", ports=ports, use_llm=True)
    assert r_diag.problem_shape == "diagnostic"
    assert r_diag.intent == "not_decision"
    assert r_diag.matched_model_id is None
    assert len(r_diag.rephrase_suggestions) == 1

    r_rt = await run_intake("请对 3 号炉做毫秒级实时闭环温控", ports=ports, use_llm=True)
    assert r_rt.problem_shape == "realtime_control"
    assert r_rt.intent == "not_decision"
    assert r_rt.matched_model_id is None

    r_cmp = await run_intake("B 线下周产能缺口 600 件：加班、外协还是延期？", ports=ports, use_llm=True)
    assert r_cmp.problem_shape == "compare_options"
    assert r_cmp.solver_available is True
    assert r_cmp.intent == "open_goal"


@pytest.mark.asyncio
async def test_intake_never_automatches_generic_catchall_model(tmp_path: Path) -> None:
    clear_intake_cache()

    async def catchall_llm(system: str, user: str) -> dict[str, Any]:
        # 确认兜底通用财务模板不会作为自动匹配候选送给模型
        assert "universal-scenario-decision" not in user
        # 即使模型强行返回 universal-scenario-decision，也必须被剥离并转入 open_goal
        return {
            "intent": "tradeoff",
            "problem_shape": "compare_options",
            "matched_model_id": "universal-scenario-decision@1.0.0",
            "refined_problem": "B 线下周产能缺口 600 件：加班、外协还是延期",
            "reason": "尝试匹配通用财务模板",
            "rephrase_suggestions": [],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(catchall_llm, model_id="test-llm"))
    res = await run_intake("B 线下周产能缺口 600 件：加班、外协还是延期？", ports=ports, use_llm=True)
    assert res.matched_model_id is None
    assert res.intent == "open_goal"
    assert res.problem_shape == "compare_options"


@pytest.mark.asyncio
async def test_intake_passes_option_summaries_and_returns_uncovered_actions(tmp_path: Path) -> None:
    clear_intake_cache()

    async def partial_match_llm(system: str, user: str) -> dict[str, Any]:
        # 确认每个候选模型已携带方案摘要 option_summaries 供模型核对覆盖范围
        assert "option_summaries" in user
        return {
            "intent": "tradeoff",
            "problem_shape": "compare_options",
            "matched_model_id": "service-capacity-sla",
            "uncovered_actions": ["引导自助渠道", "智能客服分流"],
            "refined_problem": "客服排队超 15 分钟：加派坐席、外包还是引导自助渠道",
            "reason": "命中服务产能与 SLA 模型，但未覆盖用户提到的自助渠道分流。",
            "rephrase_suggestions": [],
        }

    ports = build_local_ports(storage_dir=tmp_path, llm=CallableLLMPort(partial_match_llm, model_id="test-llm"))
    res = await run_intake("客服排队超 15 分钟，加派坐席、外包还是引导自助渠道？", ports=ports, use_llm=True)
    assert res.matched_model_id == "service-capacity-sla"
    assert res.uncovered_actions == ["引导自助渠道", "智能客服分流"]

    # 组合优化无求解器时即使模型写出「已交由路径 A 工作表建模」，服务端也必须覆盖为诚实固定文案
    clear_intake_cache()

    async def misleading_comb_llm(system: str, user: str) -> dict[str, Any]:
        return {
            "intent": "open_goal",
            "problem_shape": "combinatorial",
            "matched_model_id": None,
            "refined_problem": "12 张工单跨产线排序",
            "reason": "已交由路径 A 工作表建模，生成最优排程。",
            "rephrase_suggestions": [],
        }

    ports_comb = build_local_ports(storage_dir=tmp_path / "comb", llm=CallableLLMPort(misleading_comb_llm, model_id="test-llm"))
    res_comb = await run_intake("12 张工单在 3 条产线怎么排产最优？", ports=ports_comb, use_llm=True)
    assert res_comb.problem_shape == "combinatorial"
    assert res_comb.solver_available is False
    assert "已交由路径 A" not in res_comb.reason
    assert "无法保证全局最优" in res_comb.reason


