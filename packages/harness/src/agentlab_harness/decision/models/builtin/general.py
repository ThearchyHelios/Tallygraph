"""跨行业通用内置受管决策模型（`general`）。

收敛原 `universal-scenario-decision`、`universal-resource-allocation`、
`channel_budget_alloc`、`service_capacity_sla` 四项定义为统一 `DecisionModel` 数据。
"""
from __future__ import annotations

from agentlab_harness.decision.model import (
    DecisionModel,
    FactDef,
    OptionDef,
    PolicyDef,
    SimulationDistribution,
    SimulationSpec,
    UiMetricSpec,
)
from agentlab_harness.decision.schema import ObjectiveSpec


def builtin_general_models() -> list[DecisionModel]:
    return [
        DecisionModel(
            model_id="universal-scenario-decision",
            version="1.0.0",
            title="跨行业通用多目标情景决策",
            description="适用于任意行业（SaaS、运营、零售、金融、研发、资本开支等）：支持自定义候选方案、AST 确定性公式、硬约束与有界蒙特卡洛风险分布模拟。",
            industry="全行业通用",
            decision_domain="general.scenario_decision",
            status="published",
            compute="formula",
            execution_engine="deterministic_vectorized_ast_solver",
            facts=[
                FactDef(key="base_revenue", label="基准周期收入/产出", unit="元", dimension="currency", role="historical_fact", default=2000000.0, required=True, min=1, step=50000, hint="任意受管营收/业务口径或数据表"),
                FactDef(key="base_cost", label="基准周期成本", unit="元", dimension="currency", role="historical_fact", default=1350000.0, required=True, min=0, step=50000, hint="财务/业务成本口径"),
                FactDef(key="investment_cny", label="计划新增投入", unit="元", dimension="currency", role="business_param", default=180000.0, required=False, min=0, step=10000, hint="项目预算/营销/扩编投入"),
                FactDef(key="expected_uplift_pct", label="目标收入/产出提升率", unit="%", dimension="rate", role="effect_assumption", default=0.16, required=False, is_percent=True, min=-0.5, max=2.0, step=0.01, hint="历史实验或行业基准"),
                FactDef(key="churn_risk_pct", label="潜在流失/违约损耗率", unit="%", dimension="rate", role="effect_assumption", default=0.03, required=False, is_percent=True, min=0.0, max=0.5, step=0.01, hint="历史留存/违约统计"),
                FactDef(key="cost_delta_pct", label="配套变动成本增幅", unit="%", dimension="rate", role="effect_assumption", default=0.04, required=False, is_percent=True, min=-0.3, max=1.0, step=0.01, hint="变动成本弹性"),
            ],
            options=[],  # 空表示允许请求传入自定义 options_spec，或按默认全量/灰度/基线生成
            formulas={},  # 默认回退 DEFAULT_UNIVERSAL_FORMULAS
            ui_metrics=[
                UiMetricSpec(key="net_value_cny", label="预计净价值/净利", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="margin_rate", label="净利率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="roi_ratio", label="边际 ROI", unit="倍", format="number", direction="maximize"),
                UiMetricSpec(key="cash_outflow_cny", label="投入预算", unit="元", format="currency_cny", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="net_value_cny", direction="maximize", weight=0.65),
                ObjectiveSpec(name="margin_rate", direction="maximize", weight=0.35),
            ],
            hard_constraints=[
                "margin_rate >= policy_min_margin_rate",
                "cash_outflow_cny <= policy_max_investment_cny",
            ],
            policy={"min_margin_rate": 0.12, "max_investment_cny": 500000.0},
            policy_defs=[
                PolicyDef(key="min_margin_rate", label="最低净利率红线", unit="%", default=0.12, is_percent=True, min=0.0, max=0.8, step=0.02, hint="低于该净利率的方案将被否决"),
                PolicyDef(key="max_investment_cny", label="单次行动预算上限", unit="元", default=500000.0, min=0, step=25000, hint="超过预算上限的方案不可推荐"),
            ],
            default_assumptions={"demand_shock": 0.0, "cost_shock": 0.0, "risk_shock": 0.0},
            l3_guardrails=["cash_outflow_cny <= 100000", "margin_rate >= 0.20"],
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="demand_shock", label="需求/收入不确定性", kind="normal", mean=0.0, std=0.12, low=-0.45, high=0.45),
                    SimulationDistribution(variable="cost_shock", label="成本/投入波动", kind="triangular", mean=0.05, std=0.08, low=-0.10, mode=0.02, high=0.30),
                    SimulationDistribution(variable="risk_shock", label="风险/流失波动", kind="normal", mean=0.0, std=0.18, low=-0.40, high=0.80),
                ],
            ),
            approver_role="业务负责人与财务分析联合审批",
            default_autonomy="L2",
            freshness_ttl_seconds=1800,
            ttl_seconds=28800,
            golden_cases=[
                {
                    "case_id": "golden-universal-001",
                    "facts": {
                        "base_revenue": 2000000,
                        "base_cost": 1350000,
                        "investment_cny": 180000,
                        "expected_uplift_pct": 0.16,
                        "churn_risk_pct": 0.03,
                        "cost_delta_pct": 0.04,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="universal-resource-allocation",
            version="1.0.0",
            title="多渠道预算与资源最优分配",
            description="基于边际收益递减 KKT 凹优化求解器，在单渠道份额红线与综合 ROI 约束下求取多方向最优资金或资源配置。",
            industry="全行业通用",
            decision_domain="general.resource_allocation",
            status="published",
            compute="solver",
            solver_key="lp_allocation",
            execution_engine="deterministic_concave_optimizer",
            facts=[
                FactDef(key="total_budget_cny", label="待分配总预算/资源额", unit="元", dimension="currency", role="business_param", default=1000000.0, required=True, min=1000, step=50000),
                FactDef(key="bucket_a_name", label="方向 A 名称", unit="", dimension="scalar", role="business_param", value_type="string", default="核心搜索与内容增长", required=False),
                FactDef(key="bucket_a_roi", label="方向 A 基准 ROI", unit="倍", dimension="scalar", role="effect_assumption", default=3.2, required=False, min=0.1, max=20.0, step=0.1),
                FactDef(key="bucket_b_name", label="方向 B 名称", unit="", dimension="scalar", role="business_param", value_type="string", default="老客留存与复购运营", required=False),
                FactDef(key="bucket_b_roi", label="方向 B 基准 ROI", unit="倍", dimension="scalar", role="effect_assumption", default=2.6, required=False, min=0.1, max=20.0, step=0.1),
                FactDef(key="bucket_c_name", label="方向 C 名称", unit="", dimension="scalar", role="business_param", value_type="string", default="新渠道探索与孵化", required=False),
                FactDef(key="bucket_c_roi", label="方向 C 基准 ROI", unit="倍", dimension="scalar", role="effect_assumption", default=2.1, required=False, min=0.1, max=20.0, step=0.1),
            ],
            ui_metrics=[
                UiMetricSpec(key="net_value_cny", label="预计净回报", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="blended_roi", label="综合 ROI", unit="倍", format="number", direction="maximize"),
                UiMetricSpec(key="expected_return_cny", label="预计总产出", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="portfolio_volatility", label="组合波动率", unit="%", format="percent", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="net_value_cny", direction="maximize", weight=0.82),
                ObjectiveSpec(name="portfolio_volatility", direction="minimize", weight=0.18),
            ],
            hard_constraints=[
                "max_bucket_share <= policy_max_single_bucket_share",
                "blended_roi >= policy_min_blended_roi",
            ],
            policy={"max_single_bucket_share": 0.55, "min_blended_roi": 1.5},
            policy_defs=[
                PolicyDef(key="max_single_bucket_share", label="单一方向最大占比红线", unit="%", default=0.55, is_percent=True, min=0.25, max=1.0, step=0.05),
                PolicyDef(key="min_blended_roi", label="最低综合 ROI 红线", unit="倍", default=1.5, min=0.5, max=10.0, step=0.1),
            ],
            default_assumptions={"roi_env_shock_pct": 0.0, "execution_cost_overrun_pct": 0.0},
            l3_guardrails=["max_bucket_share <= 0.55", "blended_roi >= 2.0"],
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="roi_env_shock_pct", label="大盘回报率波动", kind="normal", mean=0.0, std=0.14, low=-0.45, high=0.45),
                    SimulationDistribution(variable="execution_cost_overrun_pct", label="执行成本超支波动", kind="triangular", mean=0.03, std=0.06, low=-0.05, mode=0.01, high=0.20),
                ],
            ),
            approver_role="业务总监与财务预算委员会审批",
            default_autonomy="L2",
            freshness_ttl_seconds=3600,
            ttl_seconds=28800,
            golden_cases=[
                {
                    "case_id": "golden-alloc-001",
                    "facts": {
                        "total_budget_cny": 1000000,
                        "bucket_a_roi": 3.2,
                        "bucket_b_roi": 2.6,
                        "bucket_c_roi": 2.1,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="service-capacity-sla",
            version="1.0.0",
            title="服务 / 排班 / 算力扩容与 SLA 违约权衡",
            description="面对业务峰值波动，对比全量固定扩容、核心扩容加弹性外包与维持现状在成本与违约损失间的平衡。",
            industry="运营服务与基础设施",
            decision_domain="operations.service_capacity_sla",
            status="published",
            compute="formula",
            execution_engine="deterministic_vectorized_ast_solver",
            facts=[
                FactDef(key="base_revenue", label="基准周期业务收入", unit="元", dimension="currency", role="historical_fact", default=2000000.0, required=True, min=1.0),
                FactDef(key="base_cost", label="基准周期运营成本", unit="元", dimension="currency", role="historical_fact", default=1300000.0, required=True, min=0.0),
                FactDef(key="sla_penalty_base", label="峰值 SLA 违约/客诉风险敞口", unit="元", dimension="currency", role="historical_fact", default=160000.0, required=True, min=0.0),
            ],
            options=[
                OptionDef(
                    option_id="OPT-1",
                    summary="全量固定扩容（+35% 容量，最大化消除高峰违约）",
                    levers={"fixed_expand_cost": 208000.0, "sla_reduction": 0.88, "revenue_capture": 0.09},
                    trade_offs=["服务最稳，但淡季固定闲置成本偏高"],
                ),
                OptionDef(
                    option_id="OPT-2",
                    summary="核心扩容 + 弹性外包/伸缩（+20% 固定 + 峰值兜底）",
                    levers={"fixed_expand_cost": 117000.0, "sla_reduction": 0.72, "revenue_capture": 0.07},
                    trade_offs=["弹性性价比最佳，极端长峰值有少量溢价"],
                ),
                OptionDef(
                    option_id="OPT-3",
                    summary="维持现有容量不扩容（基线对照方案）",
                    is_baseline=True,
                    levers={"fixed_expand_cost": 0.0, "sla_reduction": 0.0, "revenue_capture": 0.0},
                    trade_offs=["零新增固定开支，但高峰面临违约赔付与流失"],
                ),
            ],
            formulas={
                "sla_loss_cny": "sla_penalty_base * max(0, 1 - sla_reduction) * max(0.2, 1 + demand_shock * 1.6 + risk_shock)",
                "net_value_cny": "base_revenue * (1 + revenue_capture * (1 + demand_shock)) - base_cost * (1 + cost_shock) - fixed_expand_cost - sla_loss_cny",
                "margin_rate": "net_value_cny / max(1, base_revenue * (1 + revenue_capture * (1 + demand_shock)))",
                "cash_outflow_cny": "fixed_expand_cost",
            },
            ui_metrics=[
                UiMetricSpec(key="net_value_cny", label="预计净收益", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="sla_loss_cny", label="预计 SLA 违约损失", unit="元", format="currency_cny", direction="minimize"),
                UiMetricSpec(key="margin_rate", label="净利率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="cash_outflow_cny", label="新增固定投入", unit="元", format="currency_cny", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="net_value_cny", direction="maximize", weight=0.6),
                ObjectiveSpec(name="sla_loss_cny", direction="minimize", weight=0.4),
            ],
            hard_constraints=[
                "margin_rate >= policy_min_margin_rate",
                "cash_outflow_cny <= policy_max_investment_cny",
            ],
            policy={"min_margin_rate": 0.12, "max_investment_cny": 320000.0},
            policy_defs=[
                PolicyDef(key="min_margin_rate", label="最低净利率红线", unit="%", default=0.12, is_percent=True, min=0.0, max=0.9, step=0.01),
                PolicyDef(key="max_investment_cny", label="扩容固定投入上限", unit="元", default=320000.0, min=0.0),
            ],
            default_assumptions={"demand_shock": 0.0, "cost_shock": 0.0, "risk_shock": 0.0},
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="demand_shock", label="业务峰值流量波动", kind="lognormal", mean=0.0, std=0.16, low=-0.35, high=0.80),
                    SimulationDistribution(variable="cost_shock", label="人力与资源费率波动", kind="normal", mean=0.02, std=0.05, low=-0.10, high=0.25),
                    SimulationDistribution(variable="risk_shock", label="SLA 违约放大系数", kind="triangular", mean=0.05, std=0.15, low=-0.20, mode=0.0, high=0.60),
                ],
            ),
            approver_role="运营交付总监与财务经理审批",
            default_autonomy="L2",
            golden_cases=[
                {
                    "case_id": "golden-sla-001",
                    "facts": {"base_revenue": 2000000, "base_cost": 1300000, "sla_penalty_base": 160000},
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                }
            ],
            source="builtin",
        ),
    ]
