"""端到端演示：使用 AgentLab Decision Harness 执行企业决策 7 阶段治理、有界模拟与六项企业级护栏。

运行方式：
    python examples/decision_intelligence_demo.py
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile

from agentlab_harness import Harness


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="agentlab_di_demo_") as tmp:
        data_dir = Path(tmp) / "data"
        async with Harness(data_dir=data_dir, model={"kind": "mock"}, isolated=True) as h:
            print("1. 已注册决策方法：", [m["method_id"] for m in h.decisions.registry.list_methods()])

            # 2. 运行规范 §6.2 制造业急单评估（含固定种子压力测试、临界安全边际与 OPT-1 最小修复反推）
            d1 = await h.decide(
                {
                    "request_id": "dec-req-demo-001",
                    "decision_domain": "manufacturing.order_acceptance",
                    "autonomy_level": "L2",
                    "trigger_event": "客户请求在 7 天内紧急加单 500 套 A 型组件，目标单价 420 元",
                    "facts": {
                        "order_qty": 500,
                        "target_unit_price": 420,
                        "unit_bom_cost": 300,
                        "line_available_hours": 42,
                        "hours_per_unit": 0.12,
                        "material_safety_stock": 300,
                    },
                    "simulation_config": {"explore_action_space": True, "n_samples": 40, "mc_trials": 80},
                }
            )
            print(f"2. 决策状态={d1['status']} 推荐={d1['recommended_option_id']} 封存={str(d1['manifest_hash'])[:18]}…")
            sim = d1["simulation_summary"]
            print(f"   有界模拟评估 {sim['evaluations']} 次，固定种子={sim['seed']}，最小修复建议：")
            for fix in sim["minimal_fixes"]:
                print("   -", fix["summary"])

            # 3. 并发第二单触发跨决策稀缺资源软预占冲突告警（Guardrail #2）
            d2 = await h.decide(
                {
                    "request_id": "dec-req-demo-002",
                    "decision_domain": "manufacturing.order_acceptance",
                    "facts": {
                        "order_qty": 400,
                        "target_unit_price": 435,
                        "unit_bom_cost": 300,
                        "line_available_hours": 42,
                        "hours_per_unit": 0.12,
                        "material_safety_stock": 300,
                    },
                }
            )
            print(f"3. 并行第二单检测到 {len(d2['contention_warnings'])} 条资源竞争告警：", [w["severity"] for w in d2["contention_warnings"]])

            # 4. TOCTOU 实时事实漂移拦截（Guardrail #3）
            rec_id = d1["recommended_option_id"]
            stale = await h.execute_decision(
                d1["decision_id"],
                option_id=rec_id,
                approved=True,
                live_facts={"unit_bom_cost": 365},
            )
            print(f"4. 执行前 TOCTOU 漂移重验状态={stale['state']}（{stale['message']}）")

            # 5. 人类审批改选 OPT-2 + 结构化改选归因采集 + 协调确认并发预占后落账（Guardrails #2 & #5）
            executed = await h.execute_decision(
                d1["decision_id"],
                option_id="OPT-2",
                approved=True,
                actor="sales_vp",
                override_reason_code="external_negotiation" if rec_id != "OPT-2" else None,
                override_note="客户已口头接受 435 元分批方案" if rec_id != "OPT-2" else "",
                acknowledge_contention=True,
                environment="simulated",
            )
            print(f"5. 审批落账状态={executed['state']}，改选={executed['override_applied']}，ActionRecord 步骤数={len(executed['action_receipts'])}")

            drift = await h.record_decision_outcome(d1["decision_id"], {"gross_margin_rate": 0.145, "net_profit_cny": 31500})
            print(f"6. 事后偏差检测 drifted={drift['drifted']} 最大相对偏差={drift['max_abs_relative_drift']*100:.1f}%")

            cal = h.decisions.logs.generate_calibration_proposals()
            print(f"7. 自动生成校准提案 {len(cal['proposals'])} 条：", [p["title"] for p in cal["proposals"]])

            replay = await h.replay_decision_policy("mfg-order-quote-gate@1.0.0", policy_overrides={"min_margin": 0.20})
            print(f"8. 历史 Policy Replay（毛利红线提至 20%）：回放 {replay['cases_evaluated']} 单，翻转率 {replay['flip_rate']*100:.1f}%")

            # 9. 事件驱动主动触发器（Guardrail #6）
            h.register_decision_trigger(
                {
                    "name": "呆滞料超阈值自动处置",
                    "event_type": "inventory.slow_moving_alert",
                    "condition": "stock_qty >= 500",
                    "decision_domain": "inventory.slow_moving_disposal",
                }
            )
            fired = await h.fire_decision_event(
                "inventory.slow_moving_alert",
                {"stock_qty": 800, "unit_book_cost": 100, "salvage_unit_price": 55, "internal_substitute_qty": 200},
            )
            print(f"9. 主动事件触发命中 {fired['matched_count']} 条规则 -> {fired['triggered'][0]['decision_id']}")


if __name__ == "__main__":
    asyncio.run(main())
