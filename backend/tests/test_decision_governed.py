"""路径 B 受管决策引擎（`decision.governed` & `decision.approval`）单元测试：

覆盖：
- 内置求解器与公式模型七阶段完整评估、6 项发前自检与 SHA-256 封存；
- 缺数返回 `NEEDS_INPUT`（拒绝编造默认值）；无可行解返回 `REFUSED`；
- 声明式蒙特卡洛：有 `simulation.distributions` 的模型默认 2,000 次（上限 20,000），未声明则 0 次；
- Stage 6 提交审批（改选非推荐方案必须填改选原因）、审批回调与 Stage 7 偏差计算（Decision Drift）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from agentlab_harness.decision.adapters.local import build_local_ports
from agentlab_harness.decision.governed import GovernedDecisionEngine
from agentlab_harness.decision.model import DecisionModel, FactDef, OptionDef, UiMetricSpec
from agentlab_harness.decision.schema import ObjectiveSpec


@pytest.mark.asyncio
async def test_governed_needs_input_and_refused_semantics(tmp_path: Path) -> None:
    ports = build_local_ports(storage_dir=tmp_path)
    engine = GovernedDecisionEngine(ports=ports)

    # 1. 缺关键业务事实 -> NEEDS_INPUT（绝不编造）
    missing_out = await engine.evaluate(
        {
            "method_id": "mfg-order-quote-gate",
            "decision_domain": "manufacturing.order_acceptance",
            "facts": {"order_qty": 500},
        }
    )
    assert missing_out.status == "NEEDS_INPUT"
    assert len(missing_out.missing_inputs) >= 1
    assert missing_out.recommended_option_id is None

    # 2. 不存在的模型/无法匹配 -> REFUSED
    refused_out = await engine.evaluate(
        {
            "method_id": "non-existent-model-xyz",
            "decision_domain": "unknown.domain.xyz",
            "facts": {},
        }
    )
    assert refused_out.status == "REFUSED"
    assert refused_out.refusal_reason


@pytest.mark.asyncio
async def test_governed_monte_carlo_strictly_follows_model_declaration(tmp_path: Path) -> None:
    ports = build_local_ports(storage_dir=tmp_path)
    engine = GovernedDecisionEngine(ports=ports)

    # 1. 内置 mfg-order-quote-gate 显式声明了 simulation.distributions -> 默认 2,000 次，上限 20,000
    out_with_sim = await engine.evaluate(
        {
            "method_id": "mfg-order-quote-gate",
            "decision_domain": "manufacturing.order_acceptance",
            "facts": {
                "order_qty": 500,
                "target_unit_price": 420,
                "unit_bom_cost": 300,
                "line_available_hours": 42,
                "hours_per_unit": 0.12,
                "material_safety_stock": 300,
            },
            # 即使调用方请求 250,000 次，也必须被安全上限 20,000 截断
            "simulation_config": {"mc_trials": 250_000},
        }
    )
    assert out_with_sim.status == "RECOMMENDED"
    assert out_with_sim.simulation_summary is not None
    assert 100 <= (out_with_sim.simulation_summary.mc_trials or 0) <= 20_000

    # 2. 自定义公式模型未声明 simulation -> 严格执行 0 次蒙特卡洛
    pure_model = DecisionModel(
        model_id="pure-deterministic-model",
        version="1.0.0",
        title="纯确定性核算模型",
        status="published",
        compute="formula",
        facts=[
            FactDef(key="base_rev", label="基准营收", unit="元", default=100000),
            FactDef(key="spend", label="投入", unit="元", default=10000),
        ],
        options=[
            OptionDef(option_id="OPT-1", summary="执行活动", levers={"lift": 0.25, "spend_ratio": 1.0}),
            OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"lift": 0.0, "spend_ratio": 0.0}),
        ],
        formulas={"net_profit_cny": "base_rev * lift - spend * spend_ratio"},
        ui_metrics=[UiMetricSpec(key="net_profit_cny", label="净收益", unit="元", format="currency_cny")],
        objectives=[ObjectiveSpec(name="net_profit_cny", direction="maximize", weight=1.0)],
        hard_constraints=["net_profit_cny >= 0"],
        simulation=None,
    )
    await ports.repository.save_model(pure_model.model_dump(mode="json"))

    out_no_sim = await engine.evaluate(
        {
            "method_id": "pure-deterministic-model",
            "facts": {"base_rev": 100000, "spend": 10000},
        }
    )
    assert out_no_sim.status == "RECOMMENDED"
    assert out_no_sim.recommended_option_id == "OPT-1"
    assert out_no_sim.simulation_summary is not None
    assert (out_no_sim.simulation_summary.mc_trials or 0) == 0


@pytest.mark.asyncio
async def test_governed_approval_override_and_outcome_drift(tmp_path: Path) -> None:
    ports = build_local_ports(storage_dir=tmp_path)
    engine = GovernedDecisionEngine(ports=ports)

    out = await engine.evaluate(
        {
            "method_id": "mfg-order-quote-gate",
            "decision_domain": "manufacturing.order_acceptance",
            "autonomy_level": "L2",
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
    assert out.status == "RECOMMENDED"
    assert out.recommended_option_id == "OPT-2"
    assert all(c.passed for c in out.preflight_checks)
    assert len(out.preflight_checks) == 6
    assert out.manifest_hash

    # 改选非推荐方案 OPT-3 但未填原因 -> 必须拒绝
    with pytest.raises(ValueError, match="override_reason_code"):
        await engine.submit_approval(out.decision_id, option_id="OPT-3", actor="ops")

    # 填写改选原因后提交成功
    sub = await engine.submit_approval(
        out.decision_id,
        option_id="OPT-3",
        actor="ops",
        override_reason_code="risk_preference",
        override_reason_note="本季产能优先保障现有大客户",
    )
    assert sub["approval_status"] == "pending"
    assert sub["override_applied"] is True
    assert sub["approval_task_id"]

    # 审批通过回调
    approved = await engine.complete_approval(
        out.decision_id,
        approved=True,
        actor="director",
        chosen_option_id="OPT-2",
        comment="复核后改回采纳 OPT-2",
    )
    assert approved["approval_status"] == "approved"
    assert approved["chosen_option_id"] == "OPT-2"

    # Stage 7 事后结果回填与偏差计算
    updated, drift = await engine.record_outcome(
        out.decision_id,
        {"actual_metrics": {"gross_margin_rate": 0.14, "net_profit_cny": 28000}},
        drift_threshold=0.10,
    )
    assert updated["outcome"] is not None
    assert drift.drifted is True
    assert drift.max_abs_relative_drift > 0.10


@pytest.mark.asyncio
async def test_wave1_autonomy_cap_l3_guardrails_and_sod(tmp_path: Path) -> None:
    """Wave 1A & 1B 内核守卫：max_autonomy 上限封顶、L3 护栏强校验降级、职责分离拦自批。"""
    ports = build_local_ports(storage_dir=tmp_path)
    engine = GovernedDecisionEngine(ports=ports)

    # 1. 内置模型上限统一为 L2：调用方请求 L3 时必须被下调到 L2 且 hitl_required=True
    capped = await engine.evaluate(
        {
            "method_id": "mfg-order-quote-gate",
            "decision_domain": "manufacturing.order_acceptance",
            "autonomy_level": "L3",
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
    assert capped.status == "RECOMMENDED"
    assert capped.autonomy_level == "L2"
    assert capped.max_autonomy == "L2"
    assert capped.hitl_required is True
    assert capped.autonomy_downgrade_reason and "模型上限 L2" in capped.autonomy_downgrade_reason
    assert any("模型上限 L2" in s.detail for s in capped.stage_trace)

    # 2. 自定义模型开放 max_autonomy="L3"，但未配置 l3_guardrails -> 必须降级 L2
    no_guardrail_model = DecisionModel(
        model_id="l3-no-guardrails",
        version="1.0.0",
        title="未配置护栏的 L3 模型",
        status="published",
        compute="formula",
        facts=[FactDef(key="base_rev", label="基准营收", unit="元", default=100000)],
        options=[
            OptionDef(option_id="OPT-1", summary="执行方案", levers={"lift": 0.2, "cost": 5000}),
            OptionDef(option_id="OPT-2", summary="维持现状", is_baseline=True, levers={"lift": 0.0, "cost": 0}),
        ],
        formulas={"net_profit_cny": "base_rev * lift - cost"},
        ui_metrics=[UiMetricSpec(key="net_profit_cny", label="净收益", unit="元", format="currency_cny")],
        objectives=[ObjectiveSpec(name="net_profit_cny", direction="maximize", weight=1.0)],
        hard_constraints=["net_profit_cny >= 0"],
        default_autonomy="L2",
        max_autonomy="L3",
        l3_guardrails=[],
    )
    await ports.repository.save_model(no_guardrail_model.model_dump(mode="json"))
    out_empty_gr = await engine.evaluate(
        {"method_id": "l3-no-guardrails", "autonomy_level": "L3", "facts": {"base_rev": 100000}}
    )
    assert out_empty_gr.status == "RECOMMENDED"
    assert out_empty_gr.autonomy_level == "L2"
    assert out_empty_gr.hitl_required is True
    assert out_empty_gr.l3_guardrail_results and out_empty_gr.l3_guardrail_results[0]["passed"] is False

    # 3. 自定义模型配置了 L3 护栏：超界时降级 L2，全部满足时保持 L3 且发前第 6 项通过
    guarded_model = no_guardrail_model.model_copy(
        update={
            "model_id": "l3-with-guardrails",
            "title": "带护栏的 L3 模型",
            "l3_guardrails": ["net_profit_cny >= 10000", "cost <= 10000"],
        }
    )
    await ports.repository.save_model(guarded_model.model_dump(mode="json"))

    # 护栏失败（base_rev=50000 -> net_profit_cny=5000 < 10000）-> 降为 L2
    out_breached = await engine.evaluate(
        {"method_id": "l3-with-guardrails", "autonomy_level": "L3", "facts": {"base_rev": 50000}}
    )
    assert out_breached.status == "RECOMMENDED"
    assert out_breached.autonomy_level == "L2"
    assert out_breached.hitl_required is True
    assert any(not g["passed"] for g in out_breached.l3_guardrail_results)

    # 护栏全过（base_rev=100000 -> net_profit_cny=15000 >= 10000 & cost=5000 <= 10000）-> 保持 L3 免批
    out_passed = await engine.evaluate(
        {"method_id": "l3-with-guardrails", "autonomy_level": "L3", "facts": {"base_rev": 100000}}
    )
    assert out_passed.status == "RECOMMENDED"
    assert out_passed.autonomy_level == "L3"
    assert out_passed.hitl_required is False
    assert len(out_passed.l3_guardrail_results) == 2
    assert all(g["passed"] for g in out_passed.l3_guardrail_results)
    ck6 = next(c for c in out_passed.preflight_checks if c.item == 6)
    assert ck6.passed is True

    # 4. 职责分离（enforce_sod=True）：发起人不能审批自己的决策
    await engine.submit_approval(out_breached.decision_id, option_id="OPT-1", actor="alice")
    with pytest.raises(PermissionError, match="不能审批自己发起的决策"):
        await engine.complete_approval(out_breached.decision_id, approved=True, actor="alice", enforce_sod=True)
    ok_rec = await engine.complete_approval(out_breached.decision_id, approved=True, actor="bob", enforce_sod=True)
    assert ok_rec["approval_status"] == "approved"
