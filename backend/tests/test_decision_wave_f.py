"""Wave F 验收测试：通用 LP/MILP 建模求解与影子价格（F1）、预测型路由（F2）、试点实验设计器（F3）。"""
from __future__ import annotations

import math
from typing import Any

import httpx
import pytest

from agentlab_harness.decision import (
    DecisionPorts,
    OptConstraint,
    OptObjective,
    OptTerm,
    OptVariable,
    OptimizationDraft,
    PilotCompleteRequest,
    PilotDesignRequest,
    apply_pilot_completion,
    build_local_ports,
    clear_intake_cache,
    create_worksheet,
    design_pilot_experiment,
    run_intake,
    solve_optimization_draft,
    validate_optimization_draft,
)


def test_f1_continuous_lp_optimal_and_exact_shadow_prices() -> None:
    """F1: 连续 LP（配比/预算分配）返回精确最优解与绑定约束的对偶影子价格。"""
    # Maximize 3x + 2y subject to: x + y <= 4, 2x + y <= 5, x >= 0, y >= 0
    # Optimum: x=1, y=3, obj=9; binding constraints duals: c1=1.0, c2=1.0; non-binding c3: dual=0.0
    draft = OptimizationDraft(
        problem="两类原料配比最大化收益",
        title="原料配比线性规划",
        variables=[
            OptVariable(key="x_kg", label="A 原料用量", unit="kg", low=0.0, high=100.0, is_integer=False),
            OptVariable(key="y_kg", label="B 原料用量", unit="kg", low=0.0, high=100.0, is_integer=False),
        ],
        objective=OptObjective(
            label="总毛利",
            unit="元",
            direction="maximize",
            terms=[OptTerm(var="x_kg", coeff=3.0), OptTerm(var="y_kg", coeff=2.0)],
        ),
        constraints=[
            OptConstraint(
                key="cap_total",
                label="总投料上限",
                unit="kg",
                sense="<=",
                rhs=4.0,
                terms=[OptTerm(var="x_kg", coeff=1.0), OptTerm(var="y_kg", coeff=1.0)],
            ),
            OptConstraint(
                key="cap_hours",
                label="反应釜工时上限",
                unit="小时",
                sense="<=",
                rhs=5.0,
                terms=[OptTerm(var="x_kg", coeff=2.0), OptTerm(var="y_kg", coeff=1.0)],
            ),
            OptConstraint(
                key="cap_loose",
                label="宽松仓储上限",
                unit="kg",
                sense="<=",
                rhs=50.0,
                terms=[OptTerm(var="x_kg", coeff=1.0), OptTerm(var="y_kg", coeff=1.0)],
            ),
        ],
    )
    sol = solve_optimization_draft(draft)
    assert sol.status == "OPTIMAL"
    assert sol.autonomy_level == "L1"
    assert sol.objective_value == pytest.approx(9.0, abs=1e-4)
    assert sol.values["x_kg"] == pytest.approx(1.0, abs=1e-4)
    assert sol.values["y_kg"] == pytest.approx(3.0, abs=1e-4)

    sp_by_key = {s.constraint_key: s for s in sol.shadow_prices}
    assert sp_by_key["cap_total"].binding is True
    assert sp_by_key["cap_total"].shadow_price == pytest.approx(1.0, abs=1e-4)
    assert sp_by_key["cap_hours"].binding is True
    assert sp_by_key["cap_hours"].shadow_price == pytest.approx(1.0, abs=1e-4)
    assert sp_by_key["cap_loose"].binding is False
    assert sp_by_key["cap_loose"].shadow_price == pytest.approx(0.0, abs=1e-4)


def test_f1_milp_shift_rostering_integer_solution() -> None:
    """F1: 混合整数规划（班次排班）产出严格整数解并标注线性松弛参考影子价格。"""
    # Minimize 400*day_staff + 520*night_staff
    # s.t. day_staff >= 3, night_staff >= 2, day_staff + night_staff >= 7 (all integers)
    # Optimum: day_staff=5, night_staff=2 -> 5*400 + 2*520 = 3040
    draft = OptimizationDraft(
        problem="最小化白班与夜班排班人力成本",
        title="产线排班混合整数规划",
        variables=[
            OptVariable(key="day_staff", label="白班人数", unit="人", low=0, high=20, is_integer=True),
            OptVariable(key="night_staff", label="夜班人数", unit="人", low=0, high=20, is_integer=True),
        ],
        objective=OptObjective(
            label="日排班人工成本",
            unit="元",
            direction="minimize",
            terms=[OptTerm(var="day_staff", coeff=400.0), OptTerm(var="night_staff", coeff=520.0)],
        ),
        constraints=[
            OptConstraint(key="min_day", label="白班最低人数", unit="人", sense=">=", rhs=3.0, terms=[OptTerm(var="day_staff", coeff=1.0)]),
            OptConstraint(key="min_night", label="夜班最低人数", unit="人", sense=">=", rhs=2.0, terms=[OptTerm(var="night_staff", coeff=1.0)]),
            OptConstraint(
                key="min_total",
                label="全天总人手下限",
                unit="人",
                sense=">=",
                rhs=7.0,
                terms=[OptTerm(var="day_staff", coeff=1.0), OptTerm(var="night_staff", coeff=1.0)],
            ),
        ],
    )
    sol = solve_optimization_draft(draft)
    assert sol.status == "OPTIMAL"
    assert sol.has_integers is True
    assert sol.values["day_staff"] == 5.0
    assert sol.values["night_staff"] == 2.0
    assert sol.objective_value == pytest.approx(3040.0, abs=1e-4)
    assert all(s.is_lp_relaxation for s in sol.shadow_prices)


def test_f1_validation_guards_size_and_dimension() -> None:
    """F1: 超出 2000 变量上限与跨物理量纲纯加和必须被硬拦截。"""
    too_many_vars = OptimizationDraft(
        problem="超大模型测试",
        variables=[OptVariable(key=f"v_{i}", label=f"变量{i}", low=0, high=10) for i in range(2001)],
        objective=OptObjective(terms=[OptTerm(var="v_0", coeff=1.0)]),
        constraints=[],
    )
    with pytest.raises(ValueError, match="2000"):
        validate_optimization_draft(too_many_vars)

    bad_dim = OptimizationDraft(
        problem="跨量纲错误约束测试",
        variables=[
            OptVariable(key="cost_cny", label="费用", unit="元", low=0, high=1000),
            OptVariable(key="work_hours", label="工时", unit="小时", low=0, high=100),
        ],
        objective=OptObjective(terms=[OptTerm(var="cost_cny", coeff=1.0)]),
        constraints=[
            OptConstraint(
                key="bad_mix",
                label="错误混合约束",
                sense="<=",
                rhs=500.0,
                terms=[OptTerm(var="cost_cny", coeff=1.0), OptTerm(var="work_hours", coeff=1.0)],
            )
        ],
    )
    with pytest.raises(ValueError, match="跨物理量纲"):
        validate_optimization_draft(bad_dim)


@pytest.mark.asyncio
async def test_f2_forecast_intent_routing(tmp_path) -> None:
    """F2: 入口路由将纯预测类问题归类为 `problem_shape='forecast'` 与 `intent='not_decision'`。"""
    clear_intake_cache()

    class _ForecastStubLLM:
        async def complete_json(self, system: str, user: str, **kwargs: Any) -> tuple[dict[str, Any], str, str]:
            return (
                {
                    "intent": "not_decision",
                    "problem_shape": "forecast",
                    "matched_model_id": None,
                    "uncovered_actions": [],
                    "refined_problem": "预测下个月华东大区销量区间",
                    "reason": "这是未来趋势预测问题，建议先在问数据生成区间预测再决策。",
                    "rephrase_suggestions": ["基于下月销量预测区间，制定安全库存备货方案"],
                },
                "stub-forecast-judge",
                "ok",
            )

    base_ports = build_local_ports(storage_dir=tmp_path)
    ports = DecisionPorts(
        fact_source=base_ports.fact_source,
        catalog=base_ports.catalog,
        llm=_ForecastStubLLM(),
        repository=base_ports.repository,
        jobs=base_ports.jobs,
        approval=base_ports.approval,
        net_resolver=base_ports.net_resolver,
        principal_provider=base_ports.principal_provider,
    )
    res = await run_intake("下个月华东大区销量大概能到多少？", ports=ports, use_llm=True)
    assert res.problem_shape == "forecast"
    assert res.intent == "not_decision"
    assert res.matched_model_id is None
    assert len(res.rephrase_suggestions) >= 1


@pytest.mark.asyncio
async def test_f3_pilot_design_formula_and_evidence_upgrade(tmp_path) -> None:
    """F3: 试点样本量确定性公式精度校验 + 试点完成后证据等级升级为 controlled_enrichment。"""
    # 比例检验：p0=0.10, mde=0.02 (p1=0.12), alpha=0.05, power=0.80, 50/50 分流
    # 教科书两样本双侧比例 Z 检验每组约 3835~3845 人
    plan = design_pilot_experiment(
        PilotDesignRequest(
            param_key="conversion_lift",
            param_label="转化率提升",
            metric_kind="proportion",
            baseline_value=0.10,
            mde=0.02,
            daily_traffic=1000,
            alpha=0.05,
            power=0.80,
        )
    )
    assert 3800 <= plan.sample_size_per_arm <= 3860
    assert plan.total_sample_size == plan.treatment_sample_size + plan.control_sample_size
    assert plan.estimated_days == math.ceil(plan.total_sample_size / 1000)

    # 均值检验：baseline=100, mde=5, std_dev=25, alpha=0.05, power=0.80 -> 每组约 393
    mean_plan = design_pilot_experiment(
        PilotDesignRequest(
            param_key="aov",
            param_label="客单价",
            metric_kind="mean",
            baseline_value=100.0,
            mde=5.0,
            std_dev=25.0,
            daily_traffic=200,
        )
    )
    assert 385 <= mean_plan.sample_size_per_arm <= 405

    # 工作表回填试点结果 -> 证据等级升级为 controlled_enrichment
    ports = build_local_ports(storage_dir=tmp_path)
    ws = await create_worksheet("评估满减券与会员积分两种客流提升方案", ports=ports, use_llm=False, persist=True)
    target_key = ws.parameters[0].key
    updated_ws, upgraded = apply_pilot_completion(
        ws,
        PilotCompleteRequest(
            param_key=target_key,
            observed_value=0.125,
            sample_size=7700,
            p_value=0.012,
            passed=True,
            notes="华东试点 8 天显著通过",
        ),
    )
    assert upgraded["evidence_grade"] == "controlled_enrichment"
    assert upgraded["provenance"] == "measured"
    assert upgraded["evidence_source"] == f"pilot://{ws.worksheet_id}/{target_key}"
    assert updated_ws.parameters[0].value == 0.125


@pytest.mark.asyncio
async def test_f1_and_f3_http_routes_end_to_end() -> None:
    """验证 Wave F 新增 HTTP 接口（optimize/solve/promote + pilot-design/pilot-complete）均可正常调用。"""
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1) POST /api/decisions/optimize（无 LLM 模式使用可编辑通用框架并确定性求解）
        opt_resp = await client.post(
            "/api/decisions/optimize",
            json={"problem": "三班次产线排班最小化加班成本", "use_llm": False},
        )
        assert opt_resp.status_code == 200
        opt_data = opt_resp.json()
        assert opt_data["solution"]["status"] == "OPTIMAL"
        assert opt_data["solution"]["autonomy_level"] == "L1"
        assert len(opt_data["solution"]["shadow_prices"]) >= 1

        # 2) POST /api/decisions/optimize/solve（修改约束后重算）
        edited = dict(opt_data["draft"])
        edited["confirmed"] = True
        edited["constraints"][0]["rhs"] = 4500.0
        solve_resp = await client.post("/api/decisions/optimize/solve", json=edited)
        assert solve_resp.status_code == 200
        assert solve_resp.json()["solution"]["status"] == "OPTIMAL"

        # 3) 创建工作表 -> pilot-design -> pilot-complete
        ws_resp = await client.post(
            "/api/decisions/worksheets",
            json={"problem": "门店促销方案对比", "use_llm": False},
        )
        assert ws_resp.status_code == 200
        ws = ws_resp.json()["worksheet"]
        ws_id = ws["worksheet_id"]
        pkey = ws["parameters"][0]["key"]

        pd_resp = await client.post(
            f"/api/decisions/worksheets/{ws_id}/pilot-design",
            json={
                "param_key": pkey,
                "metric_kind": "proportion",
                "baseline_value": 0.12,
                "mde": 0.03,
                "daily_traffic": 600,
            },
        )
        assert pd_resp.status_code == 200
        assert pd_resp.json()["total_sample_size"] > 0

        pc_resp = await client.post(
            f"/api/decisions/worksheets/{ws_id}/pilot-complete",
            json={
                "param_key": pkey,
                "observed_value": 0.15,
                "sample_size": pd_resp.json()["total_sample_size"],
                "p_value": 0.02,
                "passed": True,
            },
        )
        assert pc_resp.status_code == 200
        assert pc_resp.json()["upgraded_param"]["evidence_grade"] == "controlled_enrichment"
