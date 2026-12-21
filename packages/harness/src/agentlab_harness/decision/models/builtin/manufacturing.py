"""制造业与供应链内置受管决策模型（`manufacturing`）。"""
from __future__ import annotations

import json

from agentlab_harness.decision.model import (
    DecisionModel,
    FactDef,
    PolicyDef,
    SimulationDistribution,
    SimulationSpec,
    TableColumnDef,
    UiMetricSpec,
)
from agentlab_harness.decision.schema import ObjectiveSpec

_DEFAULT_SEQUENCING_JOBS = [
    {"job_id": "WO-01", "duration_hours": 4.0, "due_hour": 14.0, "weight": 1.0, "family": "A", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-A", "current_order": 1},
    {"job_id": "WO-02", "duration_hours": 3.0, "due_hour": 12.0, "weight": 1.0, "family": "B", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-A", "current_order": 2},
    {"job_id": "WO-03", "duration_hours": 5.0, "due_hour": 18.0, "weight": 1.0, "family": "C", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-B", "current_order": 3},
    {"job_id": "WO-04", "duration_hours": 3.0, "due_hour": 7.0, "weight": 4.0, "is_vip": True, "family": "A", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-A", "current_order": 4},
    {"job_id": "WO-05", "duration_hours": 2.5, "due_hour": 8.0, "weight": 3.5, "is_vip": True, "family": "B", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-B", "current_order": 5},
    {"job_id": "WO-06", "duration_hours": 3.5, "due_hour": 16.0, "weight": 1.5, "family": "A", "eligible_lines": ["LINE-A"], "current_line": "LINE-A", "current_order": 6},
    {"job_id": "WO-07", "duration_hours": 4.0, "due_hour": 17.0, "weight": 1.0, "family": "C", "eligible_lines": ["LINE-B"], "current_line": "LINE-B", "current_order": 7},
    {"job_id": "WO-08", "duration_hours": 2.0, "due_hour": 9.0, "weight": 3.0, "is_vip": True, "family": "B", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-A", "current_order": 8},
    {"job_id": "WO-09", "duration_hours": 3.0, "due_hour": 19.0, "weight": 1.0, "family": "A", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-B", "current_order": 9},
    {"job_id": "WO-10", "duration_hours": 2.5, "due_hour": 15.0, "weight": 2.0, "is_vip": True, "family": "C", "eligible_lines": ["LINE-A", "LINE-B"], "current_line": "LINE-A", "current_order": 10},
]
_DEFAULT_SEQUENCING_JOBS_JSON = json.dumps(_DEFAULT_SEQUENCING_JOBS, ensure_ascii=False)
_DEFAULT_SEQUENCING_LINES_JSON = json.dumps(["LINE-A", "LINE-B"], ensure_ascii=False)


def builtin_manufacturing_models() -> list[DecisionModel]:
    return [
        DecisionModel(
            model_id="mfg-order-quote-gate",
            version="1.0.0",
            title="制造业急单接单与报价门禁",
            description="基于产线可用工时、安全库存、加班系数与空运加急成本，确定性对比全量急单、分批提价与拒单基线方案。",
            industry="制造业与供应链",
            decision_domain="manufacturing.order_acceptance",
            status="published",
            compute="solver",
            solver_key="mfg_order_quote",
            execution_engine="deterministic_python_solver",
            facts=[
                FactDef(key="order_qty", label="急单需求数量", unit="套", dimension="count", role="business_param", value_type="integer", default=500, required=True, min=1, max=10000, step=10, hint="CRM / ERP 客户报价单"),
                FactDef(key="target_unit_price", label="客户目标单价", unit="元", dimension="unit_value", role="business_param", default=420, required=True, min=1, step=5, hint="客户询价单"),
                FactDef(key="unit_bom_cost", label="单位物料 BOM 成本", unit="元", dimension="unit_value", role="historical_fact", default=300, required=True, min=1, step=5, hint="ERP 存货成本表"),
                FactDef(key="line_available_hours", label="产线未来可用工时", unit="小时", dimension="duration", role="historical_fact", default=42, required=True, min=0, step=1, hint="MES 排产视图"),
                FactDef(key="hours_per_unit", label="单套标准工时", unit="小时/套", dimension="duration", role="historical_fact", default=0.12, required=True, min=0.01, step=0.01, hint="工艺路线主数据"),
                FactDef(key="material_safety_stock", label="核心物料安全库存", unit="套", dimension="count", role="historical_fact", value_type="integer", default=300, required=True, min=0, step=10, hint="WMS 安全库存视图"),
            ],
            ui_metrics=[
                UiMetricSpec(key="gross_margin_rate", label="毛利率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="net_profit_cny", label="预计净利", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="on_time_delivery_rate", label="准时交付率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="vip_delay_days", label="VIP 延期天数", unit="天", format="days", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="gross_margin_rate", direction="maximize", weight=0.6),
                ObjectiveSpec(name="on_time_delivery_rate", direction="maximize", weight=0.4),
            ],
            hard_constraints=[
                "gross_margin_rate >= 0.15",
                "existing_vip_orders_delay_days == 0",
            ],
            policy={
                "min_margin": 0.15,
                "max_weekend_overtime_hours": 24,
                "max_supported_order_qty": 5000,
            },
            policy_defs=[
                PolicyDef(key="min_margin", label="最低毛利率红线", unit="%", default=0.15, is_percent=True, min=0.0, max=0.8, step=0.01),
                PolicyDef(key="max_weekend_overtime_hours", label="周末最大加班工时", unit="小时", default=24, min=0, max=72, step=2),
                PolicyDef(key="max_supported_order_qty", label="单批最大受理数量", unit="套", default=5000, min=100, max=50000, step=100),
            ],
            default_assumptions={
                "weekend_overtime_factor": 2.0,
                "price_hike_loss_prob": 0.2,
                "material_cost_pct": 0.0,
                "labor_hours_variance_pct": 0.0,
            },
            l3_guardrails=[
                "gross_margin_rate >= 0.22",
                "existing_vip_orders_delay_days == 0",
                "revenue_cny <= 100000",
            ],
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="material_cost_pct", label="原料涨跌波动", kind="normal", mean=0.01, std=0.035),
                    SimulationDistribution(variable="labor_hours_variance_pct", label="产线工时效率波动", kind="normal", mean=0.0, std=0.06),
                ],
            ),
            approver_role="销售总监与生产计划经理联合审批",
            default_autonomy="L2",
            freshness_ttl_seconds=900,
            ttl_seconds=14400,
            golden_cases=[
                {
                    "case_id": "golden-mfg-spec-001",
                    "facts": {
                        "order_qty": 500,
                        "target_unit_price": 420,
                        "unit_bom_cost": 300,
                        "line_available_hours": 42,
                        "hours_per_unit": 0.12,
                        "material_safety_stock": 300,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                    "expected_opt1_margin": 0.112,
                    "expected_opt2_margin": 0.184,
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="inv-slow-moving-disposal",
            version="1.0.0",
            title="呆滞料分级处置与现金流释放",
            description="对比内部替代、折价清仓与维持现状基线方案，支持 L3 减值护栏内自动执行、超界自动升级人工审批。",
            industry="制造业与供应链",
            decision_domain="inventory.slow_moving_disposal",
            status="published",
            compute="solver",
            solver_key="inv_disposal",
            execution_engine="deterministic_python_solver",
            facts=[
                FactDef(key="sku", label="呆滞物料编码", unit="", dimension="scalar", role="historical_fact", value_type="string", default="SKU-M104", required=False),
                FactDef(key="stock_qty", label="呆滞库存数量", unit="件", dimension="count", role="historical_fact", value_type="integer", default=400, required=True, min=1, step=10),
                FactDef(key="unit_book_cost", label="单位账面成本", unit="元", dimension="unit_value", role="historical_fact", default=120, required=True, min=1, step=5),
                FactDef(key="salvage_unit_price", label="折价清仓回收单价", unit="元", dimension="unit_value", role="business_param", default=68, required=True, min=0, step=2),
                FactDef(key="internal_substitute_qty", label="可内部替代消耗量", unit="件", dimension="count", role="business_param", value_type="integer", default=160, required=False, min=0, step=10),
            ],
            ui_metrics=[
                UiMetricSpec(key="cash_recovered_cny", label="预计回收现金", unit="元", format="currency_cny", direction="maximize"),
                UiMetricSpec(key="recovery_rate", label="现金回收率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="writeoff_value_cny", label="账面减值", unit="元", format="currency_cny", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="cash_recovered_cny", direction="maximize", weight=0.65),
                ObjectiveSpec(name="writeoff_value_cny", direction="minimize", weight=0.35),
            ],
            hard_constraints=["recovery_rate >= policy_min_recovery_rate"],
            policy={"min_recovery_rate": 0.30, "l3_max_writeoff_cny": 50000.0},
            policy_defs=[
                PolicyDef(key="min_recovery_rate", label="最低现金回收率红线", unit="%", default=0.30, is_percent=True, min=0.0, max=1.0, step=0.05),
                PolicyDef(key="l3_max_writeoff_cny", label="L3 自动审批减值上限", unit="元", default=50000, min=0, step=5000),
            ],
            default_assumptions={"annual_holding_cost_rate": 0.18, "salvage_price_pct": 0.0},
            l3_guardrails=["writeoff_value_cny <= policy_l3_max_writeoff_cny", "recovery_rate >= 0.45"],
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="salvage_price_pct", label="折价清仓价格波动", kind="normal", mean=0.0, std=0.08, low=-0.30, high=0.20),
                ],
            ),
            approver_role="供应链总监与财务经理审批",
            default_autonomy="L2",
            max_autonomy="L2",
            freshness_ttl_seconds=3600,
            ttl_seconds=28800,
            golden_cases=[
                {
                    "case_id": "golden-inv-001",
                    "facts": {
                        "sku": "SKU-M104",
                        "stock_qty": 400,
                        "unit_book_cost": 120,
                        "salvage_unit_price": 68,
                        "internal_substitute_qty": 160,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-1",
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="proc-supplier-allocation",
            version="1.0.0",
            title="采购份额分配与账期现金流优化",
            description="基于线性规划在单源断供份额上限与现金流安全水位约束下，求取双源采购总成本最低的订单分配方案。",
            industry="采购与财务",
            decision_domain="procurement.supplier_allocation",
            status="published",
            compute="solver",
            solver_key="supplier_share",
            execution_engine="scipy_highs_lp",
            facts=[
                FactDef(key="demand_qty", label="本期采购总需求", unit="件", dimension="count", role="business_param", value_type="integer", default=2000, required=True, min=1, step=100),
                FactDef(key="partner_a_unit_cost", label="A 方含税单价", unit="元", dimension="unit_value", role="historical_fact", default=115, required=True, min=1, step=1),
                FactDef(key="partner_b_unit_cost", label="B 方含税单价", unit="元", dimension="unit_value", role="historical_fact", default=124, required=True, min=1, step=1),
                FactDef(key="partner_a_payment_days", label="A 方账期", unit="天", dimension="duration", role="business_param", value_type="integer", default=30, required=True, min=0, step=15),
                FactDef(key="partner_b_payment_days", label="B 方账期", unit="天", dimension="duration", role="business_param", value_type="integer", default=60, required=True, min=0, step=15),
                FactDef(key="cash_reserve_cny", label="当前可用现金储备", unit="元", dimension="currency", role="historical_fact", default=1000000, required=False, min=0, step=50000),
            ],
            ui_metrics=[
                UiMetricSpec(key="total_procurement_cost_cny", label="采购总成本", unit="元", format="currency_cny", direction="minimize"),
                UiMetricSpec(key="weighted_payment_days", label="加权账期", unit="天", format="days", direction="maximize"),
                UiMetricSpec(key="max_single_partner_share", label="最大单源占比", unit="%", format="percent", direction="minimize"),
                UiMetricSpec(key="cash_buffer_days", label="现金缓冲天数", unit="天", format="days", direction="maximize"),
            ],
            objectives=[
                ObjectiveSpec(name="total_procurement_cost_cny", direction="minimize", weight=0.65),
                ObjectiveSpec(name="weighted_payment_days", direction="maximize", weight=0.35),
            ],
            hard_constraints=[
                "max_single_partner_share <= policy_max_single_share",
                "cash_buffer_days >= policy_min_cash_buffer_days",
            ],
            policy={"max_single_share": 0.70, "min_cash_buffer_days": 30.0},
            policy_defs=[
                PolicyDef(key="max_single_share", label="单一合作方份额红线", unit="%", default=0.70, is_percent=True, min=0.3, max=1.0, step=0.05),
                PolicyDef(key="min_cash_buffer_days", label="最低现金缓冲天数", unit="天", default=30, min=7, max=180, step=5),
            ],
            default_assumptions={"partner_a_price_drift_pct": 0.0, "partner_b_price_drift_pct": 0.0, "unit_rework_cost_cny": 25.0},
            l3_guardrails=["total_procurement_cost_cny <= 300000", "max_single_partner_share <= 0.70"],
            simulation=SimulationSpec(
                trials=2000,
                seed=42,
                distributions=[
                    SimulationDistribution(variable="partner_a_price_drift_pct", label="A 方原料涨跌", kind="normal", mean=0.01, std=0.04),
                ],
            ),
            approver_role="采购总监与财务总监联合审批",
            default_autonomy="L2",
            freshness_ttl_seconds=1800,
            ttl_seconds=28800,
            golden_cases=[
                {
                    "case_id": "golden-proc-001",
                    "facts": {
                        "demand_qty": 2000,
                        "partner_a_unit_cost": 115,
                        "partner_b_unit_cost": 124,
                        "partner_a_payment_days": 30,
                        "partner_b_payment_days": 60,
                        "cash_reserve_cny": 1000000,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-2",
                }
            ],
            source="builtin",
        ),
        DecisionModel(
            model_id="mfg-job-sequencing",
            version="1.0.0",
            title="多产线工单组合排程优化",
            description="基于 OR-Tools CP-SAT 约束规划，在产线加工资格、同产线换型耗时与交期红线约束下，确定性求取加权延误最优与总延误最优排程方案并输出最优性差距。",
            industry="生产排程",
            decision_domain="manufacturing.job_sequencing",
            status="published",
            compute="solver",
            solver_key="job_sequencing",
            execution_engine="ortools_cp_sat",
            facts=[
                FactDef(
                    key="jobs_json",
                    label="待排工单清单",
                    unit="",
                    dimension="scalar",
                    role="historical_fact",
                    value_type="table",
                    default=_DEFAULT_SEQUENCING_JOBS,
                    required=True,
                    columns=[
                        TableColumnDef(key="job_id", label="工单号", value_type="string", required=True),
                        TableColumnDef(key="duration_hours", label="加工工时", value_type="number", unit="小时", required=True),
                        TableColumnDef(key="due_hour", label="交期时刻", value_type="number", unit="小时", required=True),
                        TableColumnDef(key="weight", label="优先级权重", value_type="number", default=1.0),
                        TableColumnDef(key="family", label="产品族", value_type="string", default="A"),
                        TableColumnDef(key="eligible_lines", label="可用产线", value_type="string_list"),
                    ],
                    hint="支持从问数结果带入、数据表导入、手工表格编辑或粘贴 CSV（兼容 JSON 格式）",
                ),
                FactDef(
                    key="lines_json",
                    label="可用产线清单（JSON）",
                    unit="",
                    dimension="scalar",
                    role="historical_fact",
                    value_type="string",
                    default=_DEFAULT_SEQUENCING_LINES_JSON,
                    required=True,
                    hint="如 [\"LINE-A\", \"LINE-B\"]",
                ),
                FactDef(
                    key="changeover_hours",
                    label="跨产品族换型耗时",
                    unit="小时",
                    dimension="duration",
                    role="business_param",
                    default=1.0,
                    required=False,
                    min=0.0,
                    max=12.0,
                    step=0.5,
                    hint="同产线切换不同产品族时的清线换型时间",
                ),
            ],
            ui_metrics=[
                UiMetricSpec(key="weighted_tardiness_hours", label="加权延误工时", unit="h", format="number", direction="minimize"),
                UiMetricSpec(key="total_tardiness_hours", label="总延误工时", unit="h", format="number", direction="minimize"),
                UiMetricSpec(key="total_changeover_hours", label="总换型耗时", unit="h", format="number", direction="minimize"),
                UiMetricSpec(key="on_time_rate", label="准时交付率", unit="%", format="percent", direction="maximize"),
                UiMetricSpec(key="makespan_hours", label="总完工时长", unit="h", format="number", direction="minimize"),
            ],
            objectives=[
                ObjectiveSpec(name="weighted_tardiness_hours", direction="minimize", weight=0.65),
                ObjectiveSpec(name="total_changeover_hours", direction="minimize", weight=0.35),
            ],
            hard_constraints=[
                "max_tardiness_hours <= policy_max_tardiness_hours",
                "vip_tardiness_hours <= policy_max_vip_tardiness_hours",
                "hard_deadline_breaches == 0",
            ],
            policy={"max_tardiness_hours": 10.0, "max_vip_tardiness_hours": 2.0},
            policy_defs=[
                PolicyDef(key="max_tardiness_hours", label="单工单最大允许延误", unit="小时", default=10.0, min=0.0, max=72.0, step=1.0),
                PolicyDef(key="max_vip_tardiness_hours", label="VIP 工单合计最大延误", unit="小时", default=2.0, min=0.0, max=24.0, step=0.5),
            ],
            default_assumptions={"changeover_hours": 1.0, "seed": 42, "time_limit_seconds": 2.5},
            approver_role="生产计划经理审批",
            default_autonomy="L2",
            max_autonomy="L2",
            freshness_ttl_seconds=1800,
            ttl_seconds=14400,
            golden_cases=[
                {
                    "case_id": "golden-seq-001",
                    "facts": {
                        "jobs_json": _DEFAULT_SEQUENCING_JOBS_JSON,
                        "lines_json": _DEFAULT_SEQUENCING_LINES_JSON,
                        "changeover_hours": 1.0,
                    },
                    "expected_status": "RECOMMENDED",
                    "expected_recommended": "OPT-1",
                }
            ],
            source="builtin",
        ),
    ]
