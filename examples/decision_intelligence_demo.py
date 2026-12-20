"""端到端独立演示：无需 AgentLab 主平台数据库或 `app.*`，直接以纯内核运行企业决策全链路。

演示内容：
1. 统一入口分流（`run_intake`）：无外部 LLM 时平滑回退为 `open_goal`，零正则误拦；
2. 路径 A 假设推演工作表（`create_worksheet` / `evaluate_worksheet` / `promote_worksheet_to_model`）：
   单因素龙卷风敏感性、二分盈亏平衡临界点、决定性假设与一键升级受管模型草稿；
3. 路径 B 受管决策评估（`GovernedDecisionEngine`）：7 阶段门禁、模型声明压测、提交审批、
   完成审批回调与 Stage 7 事后结果偏差校准（Decision Drift）。

运行方式：
    python examples/decision_intelligence_demo.py
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile

from agentlab_harness.decision import (
    GovernedDecisionEngine,
    build_local_ports,
    create_worksheet,
    evaluate_worksheet,
    list_builtin_models,
    promote_worksheet_to_model,
    run_intake,
)
from agentlab_harness.decision.adapters.local import CallableLLMPort


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="agentlab_di_standalone_") as tmp:
        ports = build_local_ports(storage_dir=Path(tmp))
        engine = GovernedDecisionEngine(ports=ports)

        print("1. 内置已发布受管模型：", [m.model_id for m in list_builtin_models()])

        # 2. 统一入口分流（离线模式：零正则阻断，自动进入路径 A）
        intake = await run_intake("如何才能够提升线下门店的周末客流量与复购？", ports=ports, use_llm=False)
        print(f"2. 统一入口分流：intent={intake.intent} judged_by={intake.judged_by}")

        # 3. 路径 A：建立离线示例框架（不可直接升级）与业务专属假设推演工作表（可升级为受管模型）
        ws_tpl = await create_worksheet("如何才能够提升线下门店的周末客流量与复购？", ports=ports, use_llm=False)
        assert ws_tpl.template_mode is True
        try:
            promote_worksheet_to_model(ws_tpl)
        except ValueError as guard_err:
            print(f"3a. 离线示例框架保护生效：{guard_err}")

        async def _demo_llm(_system: str, _user: str) -> dict:
            return {
                "action_title": "线下门店周末客流与毛利提升推演",
                "objectives": [
                    {"key": "net_value_cny", "label": "预计净增量收益", "unit": "元", "direction": "maximize", "weight": 1.0}
                ],
                "hard_constraints": ["action_spend_cny <= max_budget_cny"],
                "assumption_parameters": [
                    {"key": "base_revenue", "label": "周末基准营收", "unit": "元", "value": 400000, "range": [200000, 700000]},
                    {"key": "gross_margin", "label": "边际毛利率", "unit": "%", "value": 0.36, "range": [0.20, 0.55]},
                    {"key": "max_budget_cny", "label": "单月预算上限", "unit": "元", "value": 50000, "range": [20000, 80000]},
                ],
                "lever_meta": {
                    "uplift_pct": {"label": "预期客流拉动率", "unit": "%"},
                    "spend_cny": {"label": "活动预算投入", "unit": "元"},
                },
                "options": [
                    {"option_id": "OPT-1", "summary": "全域联合满减引流", "is_baseline": False, "levers": {"uplift_pct": 0.22, "spend_cny": 45000}, "pros": ["增量空间最大"], "cons": ["预算占用较高"]},
                    {"option_id": "OPT-2", "summary": "老客精准复购券", "is_baseline": False, "levers": {"uplift_pct": 0.14, "spend_cny": 18000}, "pros": ["投入低回本快"], "cons": ["新客拉动有限"]},
                    {"option_id": "OPT-3", "summary": "维持现状不投入", "is_baseline": True, "levers": {"uplift_pct": 0.0, "spend_cny": 0}, "pros": ["零预算敞口"], "cons": ["错失周末增量"]},
                ],
                "formulas": {
                    "inc_rev_cny": "base_revenue * uplift_pct",
                    "action_spend_cny": "spend_cny",
                    "net_value_cny": "inc_rev_cny * gross_margin - action_spend_cny",
                },
                "ui_metrics": [
                    {"key": "net_value_cny", "label": "预计净增量收益", "unit": "元", "format": "currency_cny", "direction": "maximize"},
                    {"key": "action_spend_cny", "label": "活动投入", "unit": "元", "format": "currency_cny", "direction": "minimize"},
                ],
            }

        llm_ports = build_local_ports(storage_dir=Path(tmp), llm=CallableLLMPort(_demo_llm, model_id="demo-llm"))
        ws = await create_worksheet("如何才能够提升线下门店的周末客流量与复购？", ports=llm_ports, use_llm=True)
        ev = evaluate_worksheet(ws)
        print(f"3b. 路径 A 工作表 {ws.worksheet_id}：当前领先={ev.best_option_id}，敏感性项={len(ev.tornado)}，盈亏平衡={len(ev.break_even)}")
        for dec in ev.decisive_assumptions:
            print(f"   - 优先补数：{dec['param_label']}（flips_winner={dec['flips_winner']}）")

        promoted = promote_worksheet_to_model(ws, title="线下门店拉新与复购受管模型", industry="商业零售")
        print(f"   - 一键升级受管模型：{promoted.model_id}@{promoted.version}（status={promoted.status}）")

        # 4. 路径 B：使用内置受管模型执行七阶段评估
        out = await engine.evaluate(
            {
                "request_id": "dec-standalone-001",
                "method_id": "mfg-order-quote-gate",
                "decision_domain": "manufacturing.order_acceptance",
                "autonomy_level": "L2",
                "trigger_event": "客户请求 7 天内紧急加单 500 套组件，目标单价 420 元",
                "facts": {
                    "order_qty": 500,
                    "target_unit_price": 420,
                    "unit_bom_cost": 300,
                    "line_available_hours": 42,
                    "hours_per_unit": 0.12,
                    "material_safety_stock": 300,
                },
            }
        )
        mc_trials = out.simulation_summary.mc_trials if out.simulation_summary else 0
        print(
            f"4. 路径 B 受管决策 {out.decision_id}：status={out.status} 推荐={out.recommended_option_id} "
            f"模型声明压测={mc_trials} 次 自检={sum(1 for c in out.preflight_checks if c.passed)}/{len(out.preflight_checks)}"
        )

        # 5. Stage 6：提交审批待办并完成审批回调
        sub = await engine.submit_approval(out.decision_id, option_id=out.recommended_option_id, actor="ops_lead")
        print(f"5. 提交审批：approval_status={sub['approval_status']} task_id={sub['approval_task_id']}")

        approved_rec = await engine.complete_approval(
            out.decision_id,
            approved=True,
            actor="sales_vp",
            chosen_option_id=out.recommended_option_id,
            comment="核对毛利与工时证据后批准",
        )
        print(f"   审批落账：approval_status={approved_rec['approval_status']} execution_state={approved_rec['execution_state']}")

        # 6. Stage 7：回填实际业务指标并计算预期 vs 实际偏差
        _, drift = await engine.record_outcome(
            out.decision_id,
            {"actual_metrics": {"gross_margin_rate": 0.155, "net_profit_cny": 34000}},
        )
        print(f"6. 事后偏差追踪：drifted={drift.drifted} 最大相对偏差={drift.max_abs_relative_drift * 100:.1f}%")


if __name__ == "__main__":
    asyncio.run(main())
