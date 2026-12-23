"""诚实性回归测试：
1. 管理概览 GET /api/decisions/summary 必须如实统计高风险假设（非零且匹配参数）并拆分已签批/已执行；
2. 发前自检第 4、5 项必须能真正失败（不再恒为真）；
3. 受管决策追踪 fact_sources，示例值强制 data_basis=example + L1 + 第 5 项失败 + submit-approval 返回 409 decision_example_facts；
   替换为实测/手填后可通过自检并正常提交审批。
"""
from __future__ import annotations

import pytest

from agentlab_harness.decision.governed import run_preflight_checks
from agentlab_harness.decision.model import OptionDef, Parameter, Worksheet, WorksheetObjective
from agentlab_harness.decision.schema import DecisionOption, DecisionOutput, MethodUsed
from agentlab_sdk import AsyncHarnessClient
from app.main import app
from app.notify import service as notify


def test_preflight_items_4_and_5_actually_fail_when_evidence_or_example_facts_missing() -> None:
    """伪造一条无来源证据、无假设的 RECOMMENDED 决策单时，第 4、5 项均应失败；含示例值未入假设清单时第 4、5 项均失败。"""
    hollow = DecisionOutput(
        decision_id="dec_hollow_test",
        request_id="req_hollow",
        decision_domain="general.test",
        status="RECOMMENDED",
        autonomy_level="L2",
        method_used=MethodUsed(method_id="m@1.0.0", execution_engine="deterministic_python_solver"),
        recommended_option_id="OPT-1",
        baseline_option_id="OPT-2",
        options=[
            DecisionOption(option_id="OPT-1", summary="执行", feasible=True, projected_metrics={"v": 10.0}),
            DecisionOption(option_id="OPT-2", summary="基线", is_baseline=True, feasible=True, projected_metrics={"v": 0.0}),
        ],
        assumptions=[],
        evidence_refs=[],
        required_approver_role="负责人",
    )
    checks = {c.item: c for c in run_preflight_checks(hollow)}
    assert checks[4].passed is False, checks[4]
    assert checks[5].passed is False, checks[5]

    undeclared_example = hollow.model_copy(
        update={
            "data_basis": "example",
            "example_fact_keys": ["order_qty"],
            "assumption_fact_count": 1,
        }
    )
    checks2 = {c.item: c for c in run_preflight_checks(undeclared_example)}
    assert checks2[4].passed is False, checks2[4]
    assert checks2[5].passed is False, checks2[5]
    assert "order_qty" in checks2[5].message


@pytest.mark.asyncio
async def test_summary_high_risk_assumptions_nonzero_and_example_facts_blocked_409() -> None:
    """A1 + A2 + A3 端到端接口验收。"""
    from agentlab_harness.decision.ports import get_decision_ports

    ports = get_decision_ports()
    # 写入一张明确存在翻转结论假设的 ready 非示例工作表
    ws = Worksheet(
        worksheet_id="ws_high_risk_assumptions",
        problem="产线加班与外协对比（验证概览高风险假设真值）",
        build_status="ready",
        template_mode=False,
        parameters=[
            Parameter(
                key="demand_qty",
                label="下月订单缺口",
                unit="件",
                value=500.0,
                range=(100.0, 1200.0),
                provenance="assumption",
                source="业务估算",
                evidence_grade="statistical_correlation",
            ),
            Parameter(
                key="outsource_unit_cost",
                label="外协单件加工费",
                unit="元/件",
                value=45.0,
                range=(20.0, 80.0),
                provenance="assumption",
                source="询价初估",
            ),
        ],
        options=[
            OptionDef(option_id="OPT-1", summary="外部协作加工", levers={"fixed_cost": 1000.0, "unit_mult": 1.0}),
            OptionDef(option_id="OPT-2", summary="内部周末加班", levers={"fixed_cost": 18000.0, "unit_mult": 0.35}),
            OptionDef(option_id="OPT-3", summary="维持现状（基线）", is_baseline=True, levers={"fixed_cost": 0.0, "unit_mult": 1.4}),
        ],
        formulas={"total_cost": "fixed_cost + demand_qty * outsource_unit_cost * unit_mult"},
        objectives=[WorksheetObjective(key="total_cost", label="总成本", unit="元", direction="minimize", weight=1.0)],
        hard_constraints=["total_cost >= 0"],
    )
    await ports.repository.save_worksheet(ws.model_dump(mode="json"))

    async with AsyncHarnessClient.embedded(app=app) as sdk:
        summary = await sdk.decisions.summary()
        assert summary["high_risk_assumptions_count"] >= 1, summary
        assert any(
            item["worksheet_id"] == "ws_high_risk_assumptions" and item["flips_winner"] is True
            for item in summary["high_risk_assumptions"]
        ), summary["high_risk_assumptions"]
        assert "approved_this_month_count" in summary
        assert "executed_this_month_count" in summary

        # 带 model_example 来源评估 → 仍返回计算结果，但 data_basis=example、降级 L1、第 5 项失败、submit-approval 409
        base_facts = {
            "order_qty": 500,
            "target_unit_price": 420,
            "unit_bom_cost": 300,
            "line_available_hours": 42,
            "hours_per_unit": 0.12,
            "material_safety_stock": 300,
        }
        ex_out = await sdk.decisions.evaluate(
            {
                "method_id": "mfg-order-quote-gate",
                "decision_domain": "manufacturing.order_acceptance",
                "autonomy_level": "L2",
                "trigger_event": "示例值禁批验证",
                "facts": base_facts,
                "fact_sources": {k: "model_example" for k in base_facts},
            }
        )
        assert ex_out["status"] == "RECOMMENDED"
        assert ex_out["data_basis"] == "example"
        assert ex_out["autonomy_level"] == "L1"
        assert set(ex_out["example_fact_keys"]) == set(base_facts.keys())
        checks_ex = {c["item"]: c for c in ex_out["preflight_checks"]}
        assert checks_ex[4]["passed"] is True
        assert checks_ex[5]["passed"] is False, checks_ex[5]
        assert any(e["source"].startswith("model://example/") for e in ex_out["evidence_refs"])

        # 提交审批必须返回 HTTP 409 + decision_example_facts
        r_409 = await sdk._client.post(
            f"/api/decisions/{ex_out['decision_id']}/submit-approval",
            json={"option_id": "OPT-2"},
        )
        assert r_409.status_code == 409, r_409.text
        detail_409 = r_409.json().get("detail") or {}
        assert detail_409.get("code") == "decision_example_facts", detail_409

        # 改为人工核对/问数带入后 → L2、自检 6/6 全过、提交审批成功
        real_out = await sdk.decisions.evaluate(
            {
                "method_id": "mfg-order-quote-gate",
                "decision_domain": "manufacturing.order_acceptance",
                "autonomy_level": "L2",
                "trigger_event": "真实输入审批放行验证",
                "turn_id": "turn_real_inputs",
                "facts": base_facts,
                "fact_sources": {
                    "order_qty": "turn",
                    "target_unit_price": "user_entered",
                    "unit_bom_cost": "turn",
                    "line_available_hours": "user_entered",
                    "hours_per_unit": "user_entered",
                    "material_safety_stock": "turn",
                },
            }
        )
        assert real_out["status"] == "RECOMMENDED"
        assert real_out["data_basis"] == "mixed"
        assert real_out["measured_fact_count"] == 3
        assert real_out["assumption_fact_count"] == 3
        assert real_out["autonomy_level"] == "L2"
        assert all(c["passed"] for c in real_out["preflight_checks"]), real_out["preflight_checks"]
        assert any(e["source"].startswith("turn://turn_real_inputs#") for e in real_out["evidence_refs"])

        try:
            r_ok = await sdk._client.post(
                f"/api/decisions/{real_out['decision_id']}/submit-approval",
                json={"option_id": "OPT-2"},
            )
            assert r_ok.status_code == 200, r_ok.text
        finally:
            # 送审会异步通知审批人，退出嵌入式应用前让通知归还连接。
            await notify.drain()
