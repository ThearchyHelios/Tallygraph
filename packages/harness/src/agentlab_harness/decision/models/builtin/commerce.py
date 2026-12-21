"""商业运营、文旅零售与订阅定价内置受管决策模型（`commerce`）。"""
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


def builtin_commerce_models() -> list[DecisionModel]:
    return [
        DecisionModel(
            model_id="sales-promo-pricing",
            version="1.0.0",
            title="渠道促销梯度与动态定价决策",
            description="结合库存上限、促销预算与价格弹性，确定性测算全渠道大促、分层阶梯促销与原价基线的净贡献利润权衡。",
            industry="商业运营与定价",
            decision_domain="commercial.channel_promotion",
            status="published",
            compute="solver",
            solver_key="promo_pricing",
            execution_engine="deterministic_python_solver",
            facts=[
                FactDef(key="base_price_cny", label="商品标准单价", unit="元", dimension="unit_value", role="historical_fact", default=500, required=True, min=1, step=10),
                FactDef(key="unit_cost_cny", label="单位综合成本", unit="元", dimension="unit_value", role="historical_fact", default=250, required=True, min=1, step=10),
                FactDef(key="baseline_volume", label="原价基准销量", unit="件", dimension="count", role="historical_fact", value_type="integer", default=1200, required=True, min=1, step=50),
                FactDef(key="available_stock_qty", label="当前可售库存上限", unit="件", dimension="count", role="historical_fact", value_type="integer", default=1800, required=True, min=1, step=50),
                FactDef(key="promo_budget_cny", label="促销补贴预算上限", unit="元", dimension="currency", role="business_param", default=100000, required=True, min=0, step=10000),
            ],
            ui_metrics=[
                UiMetricSpec(key="net_contribution_cny", label="预计净贡献利润", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="net_margin_rate", label="净贡献毛利率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="projected_volume", label="预计销量", unit="件", format="number", direction="maximize"),
                UiMetricSpec(key="promo_budget_used_cny", label="消耗促销预算", unit="元", format="currency_cny", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="net_contribution_cny", direction="maximize", weight=0.65),
                ObjectiveSpec(name="projected_volume", direction="maximize", weight=0.35),
            ],
            hard_constraints=[
                "promo_budget_used_cny <= promo_budget_cny",
                "net_margin_rate >= policy_min_net_margin",
            ],
            policy={"min_net_margin": 0.25},
            policy_defs=[
                PolicyDef(key="min_net_margin", label="最低净贡献毛利率红线", unit="%", default=0.25, is_percent=True, min=0.05, max=0.6, step=0.02),
            ],
            default_assumptions={"price_elasticity": 3.0},
            l3_guardrails=["promo_budget_used_cny <= 100000", "net_margin_rate >= 0.25"],
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="price_elasticity", label="需求弹性波动", kind="normal", mean=3.0, std=0.45, low=0.5, high=4.5),
                ],
            ),
            approver_role="商业运营总监与财务经理联合审批",
            default_autonomy="L2",
            freshness_ttl_seconds=1800,
            ttl_seconds=14400,
            golden_cases=[
                {
                    "case_id": "golden-promo-001",
                    "facts": {
                        "base_price_cny": 500,
                        "unit_cost_cny": 250,
                        "baseline_volume": 1200,
                        "available_stock_qty": 1800,
                        "promo_budget_cny": 100000,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="venue-event-ops",
            version="1.0.0",
            title="商业园区 / 门店主题活动与客流增长评估",
            description="围绕真实客流基线（人/人次）对比主题快闪、精准试点与常规运营，内置预算红线与正净贡献经济护栏。",
            industry="商业运营与文旅零售",
            decision_domain="commerce.venue_event_ops",
            status="published",
            compute="formula",
            execution_engine="deterministic_vectorized_ast_solver",
            facts=[
                FactDef(key="baseline_metric", label="基准周期客流量", unit="人", dimension="count", role="historical_fact", default=20000.0, required=True, min=1.0, hint="建议绑定真实客流受管口径（优先取当前周期并对齐活动天数）"),
                FactDef(key="action_budget_cny", label="全量活动投入预算", unit="元", dimension="currency", role="business_param", default=60000.0, required=True, min=0.0, hint="场地、搭建、推广与人力总预算"),
                FactDef(key="target_uplift_pct", label="全量方案预期客流提升", unit="%", dimension="rate", role="effect_assumption", default=0.18, required=True, is_percent=True, min=-1.0, max=5.0, step=0.01, hint="填写净增幅百分数（如 +18% 填 18；提升到原客流 130% 属于净增 +30%，应填 30 而非 130）"),
                FactDef(key="unit_economic_value_cny", label="单客综合商业贡献", unit="元/人", dimension="unit_value", role="business_param", default=30.0, required=True, min=0.0, hint="客单消费/商户分成折算的单人贡献"),
            ],
            options=[
                OptionDef(
                    option_id="OPT-1",
                    summary="主题快闪 + 全渠道联名推广（100% 计划预算全量推进）",
                    levers={"uplift_factor": 1.0, "budget_ratio": 1.0, "execution_risk": 0.12},
                    trade_offs=["客流拉动峰值最高，但单次现金预算与外部波动敞口最大"],
                ),
                OptionDef(
                    option_id="OPT-2",
                    summary="周末高峰/夜间延时精准试点（55% 计划预算定向激活）",
                    levers={"uplift_factor": 0.72, "budget_ratio": 0.55, "execution_risk": 0.05},
                    trade_offs=["单位获客成本最低、抗波动能力最强，但总客流峰值低于全量投入"],
                ),
                OptionDef(
                    option_id="OPT-3",
                    summary="维持常规运营不新增专项预算（基线对照方案）",
                    is_baseline=True,
                    levers={"uplift_factor": 0.0, "budget_ratio": 0.0, "execution_risk": 0.0},
                    trade_offs=["零预算消耗与亏损风险，但难以扭转淡季或周末客流回落"],
                ),
            ],
            formulas={
                "projected_metric": "baseline_metric * max(0.3, 1 + target_uplift_pct * uplift_factor * (1 + demand_shock) - execution_risk * max(0, risk_shock))",
                "incremental_metric": "projected_metric - baseline_metric",
                "action_spend_cny": "action_budget_cny * budget_ratio * (1 + cost_shock)",
                "implied_cac_cny": "action_spend_cny / max(1, incremental_metric)",
                "estimated_net_value_cny": "incremental_metric * unit_economic_value_cny - action_spend_cny",
            },
            ui_metrics=[
                UiMetricSpec(key="projected_metric", label="预计周期客流量", unit="人", format="number", direction="maximize"),
                UiMetricSpec(key="incremental_metric", label="预计新增客流", unit="人", format="number", direction="maximize"),
                UiMetricSpec(key="action_spend_cny", label="预计活动预算", unit="元", format="currency_cny", direction="minimize"),
                UiMetricSpec(key="implied_cac_cny", label="隐含单客获客成本", unit="元/人", format="currency_cny", direction="minimize"),
                UiMetricSpec(key="estimated_net_value_cny", label="预计综合净贡献", unit="元", format="currency_cny", direction="maximize"),
            ],
            objectives=[
                ObjectiveSpec(name="estimated_net_value_cny", direction="maximize", weight=0.6),
                ObjectiveSpec(name="projected_metric", direction="maximize", weight=0.4),
            ],
            hard_constraints=[
                "action_spend_cny <= policy_max_investment_cny",
                "projected_metric >= baseline_metric * 0.85",
            ],
            policy={"max_investment_cny": 120000.0, "min_cac_cny": 0.5},
            policy_defs=[
                PolicyDef(key="max_investment_cny", label="单次活动预算红线上限", unit="元", default=120000.0, min=0.0, step=10000.0),
                PolicyDef(key="min_cac_cny", label="单客获客成本合理下限", unit="元/人", default=0.5, min=0.0, max=500.0, step=0.5, hint="低于该值表明预算相对预期新增客流过小（设为 0 可关闭）"),
            ],
            default_assumptions={"demand_shock": 0.0, "cost_shock": 0.0, "risk_shock": 0.0},
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="demand_shock", label="外部客流与活动响应波动", kind="normal", mean=0.0, std=0.14, low=-0.45, high=0.45),
                    SimulationDistribution(variable="cost_shock", label="搭建与执行成本超支波动", kind="triangular", mean=0.03, std=0.06, low=-0.08, mode=0.02, high=0.22),
                    SimulationDistribution(variable="risk_shock", label="客流转化不及预期风险", kind="normal", mean=0.0, std=0.20, low=-0.4, high=0.8),
                ],
            ),
            approver_role="园区/门店运营负责人与财务分析联合审批",
            default_autonomy="L2",
            golden_cases=[
                {
                    "case_id": "golden-venue-001",
                    "facts": {
                        "baseline_metric": 20000,
                        "action_budget_cny": 60000,
                        "target_uplift_pct": 0.18,
                        "unit_economic_value_cny": 30,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-1",
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="saas-pricing-retention",
            version="1.0.0",
            title="SaaS / 会员续费折扣与分层定价权衡",
            description="评估激进年付折扣、分层阶梯优惠与维持原价对净利、营收与毛利率的影响。",
            industry="软件服务与订阅商业",
            decision_domain="commerce.saas_pricing_retention",
            status="published",
            compute="formula",
            execution_engine="deterministic_vectorized_ast_solver",
            facts=[
                FactDef(key="base_revenue", label="基准周期续费/订阅营收", unit="元", dimension="currency", role="historical_fact", default=2000000.0, required=True, min=1.0),
                FactDef(key="base_cost", label="基准周期交付与服务成本", unit="元", dimension="currency", role="historical_fact", default=1240000.0, required=True, min=0.0),
            ],
            options=[
                OptionDef(
                    option_id="OPT-1",
                    summary="激进年付让利（统一 85 折拉动短期回款与续费）",
                    levers={"price_change_pct": -0.15, "volume_uplift_pct": 0.24, "churn_delta_pct": -0.03, "campaign_cost_cny": 60000.0},
                    trade_offs=["回款最快，但单位毛利率明显承压"],
                ),
                OptionDef(
                    option_id="OPT-2",
                    summary="分层精细化定价（高价值客群稳价 + 阶梯优惠 6%）",
                    levers={"price_change_pct": -0.06, "volume_uplift_pct": 0.12, "churn_delta_pct": -0.02, "campaign_cost_cny": 30000.0},
                    trade_offs=["兼顾净利与留存，抗价格弹性波动最稳健"],
                ),
                OptionDef(
                    option_id="OPT-3",
                    summary="维持现行定价不变（基线对照方案）",
                    is_baseline=True,
                    levers={"price_change_pct": 0.0, "volume_uplift_pct": 0.0, "churn_delta_pct": 0.0, "campaign_cost_cny": 0.0},
                    trade_offs=["零客群摩擦，但未释放续费提效空间"],
                ),
            ],
            formulas={
                "projected_revenue_cny": "base_revenue * (1 + price_change_pct) * max(0.2, 1 + volume_uplift_pct * (1 + demand_shock) - churn_delta_pct * (1 + risk_shock))",
                "net_value_cny": "projected_revenue_cny - base_cost * max(0.3, 1 + volume_uplift_pct * 0.55) * (1 + cost_shock) - campaign_cost_cny",
                "margin_rate": "net_value_cny / max(1, projected_revenue_cny)",
                "cash_outflow_cny": "campaign_cost_cny",
            },
            ui_metrics=[
                UiMetricSpec(key="net_value_cny", label="预计净利", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="projected_revenue_cny", label="预计营收", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="margin_rate", label="净利率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="cash_outflow_cny", label="促销权益投入", unit="元", format="currency_cny", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="net_value_cny", direction="maximize", weight=0.65),
                ObjectiveSpec(name="margin_rate", direction="maximize", weight=0.35),
            ],
            hard_constraints=[
                "margin_rate >= policy_min_margin_rate",
                "cash_outflow_cny <= policy_max_investment_cny",
            ],
            policy={"min_margin_rate": 0.15, "max_investment_cny": 200000.0},
            policy_defs=[
                PolicyDef(key="min_margin_rate", label="最低净利率红线", unit="%", default=0.15, is_percent=True, min=0.0, max=0.9, step=0.01),
                PolicyDef(key="max_investment_cny", label="权益与促销投入上限", unit="元", default=200000.0, min=0.0),
            ],
            default_assumptions={"demand_shock": 0.0, "cost_shock": 0.0, "risk_shock": 0.0},
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="demand_shock", label="价格弹性与续费响应波动", kind="normal", mean=0.0, std=0.14, low=-0.5, high=0.5),
                    SimulationDistribution(variable="cost_shock", label="履约与服务成本波动", kind="triangular", mean=0.02, std=0.05, low=-0.08, mode=0.01, high=0.18),
                    SimulationDistribution(variable="risk_shock", label="客户流失敏感度波动", kind="normal", mean=0.0, std=0.25, low=-0.5, high=1.0),
                ],
            ),
            approver_role="商业化负责人与财务总监联合审批",
            default_autonomy="L2",
            golden_cases=[
                {
                    "case_id": "golden-saas-001",
                    "facts": {"base_revenue": 2000000, "base_cost": 1240000},
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                }
            ],
            source="builtin",
        ),
    ]
