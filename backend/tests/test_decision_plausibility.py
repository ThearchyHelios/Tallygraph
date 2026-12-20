"""合理性检查规则包（`decision.plausibility`）与 `throughput` 量纲单元测试。"""
from __future__ import annotations

from agentlab_harness.decision.model import (
    OptionDef,
    Parameter,
    PlausibilityFinding,
    UiMetricSpec,
    WorksheetObjective,
)
from agentlab_harness.decision.plausibility import (
    PlausibilityContext,
    register_plausibility_rule,
    run_plausibility_checks,
    unregister_plausibility_rule,
)
from agentlab_harness.decision.semantics import infer_dimension, validate_formula_dimensions


def test_throughput_dimension_inference_and_formula_checks() -> None:
    assert infer_dimension(unit="件/小时", key="line_speed") == "throughput"
    assert infer_dimension(unit="人次/小时", key="peak_flow") == "throughput"
    assert infer_dimension(unit="元/人次", key="spend_per_visitor") == "unit_value"

    check = validate_formula_dimensions(
        {
            "produced_qty": "takt_rate * run_hours",
            "implied_speed": "produced_qty / run_hours",
            "required_hours": "order_qty / takt_rate",
        },
        {
            "takt_rate": "throughput",
            "run_hours": "duration",
            "order_qty": "count",
        },
    )
    assert check["ok"] is True
    assert check["inferred_dimensions"]["produced_qty"] == "count"
    assert check["inferred_dimensions"]["implied_speed"] == "throughput"
    assert check["inferred_dimensions"]["required_hours"] == "duration"


def test_plausibility_capacity_and_general_rules_without_currency() -> None:
    ctx = PlausibilityContext(
        parameters=[
            Parameter(key="max_capacity", label="最大产能", unit="件", value=1000.0, provenance="measured", source="MES", range=(800.0, 1200.0), dimension="count"),
        ],
        param_values={"max_capacity": 1000.0},
        options=[
            OptionDef(option_id="OPT-1", summary="满负荷强推", is_baseline=False, levers={}),
            OptionDef(option_id="OPT-BASE", summary="维持现状", is_baseline=True, levers={}),
        ],
        formulas={
            "line_utilization": "1.18",
            "planned_output": "1180",
            "yield_rate": "1.08",
            "scrap_qty": "-5",
        },
        per_option={
            "OPT-1": {"line_utilization": 1.18, "planned_output": 1180.0, "yield_rate": 1.08, "scrap_qty": -5.0},
            "OPT-BASE": {"line_utilization": 0.85, "planned_output": 850.0, "yield_rate": 0.96, "scrap_qty": 10.0},
        },
        objectives=[WorksheetObjective(key="planned_output", label="计划产出", unit="件", direction="maximize", weight=1.0)],
        ui_metrics=[
            UiMetricSpec(key="line_utilization", label="产线利用率", unit="%", format="percent", direction="minimize"),
            UiMetricSpec(key="planned_output", label="计划产出", unit="件", format="number", direction="maximize"),
            UiMetricSpec(key="yield_rate", label="良品率", unit="%", format="percent", direction="maximize"),
            UiMetricSpec(key="scrap_qty", label="报废件数", unit="件", format="number", direction="minimize"),
        ],
        baseline_option_id="OPT-BASE",
    )
    findings = run_plausibility_checks(ctx)
    codes = {f.code for f in findings}
    packs = {f.rule_pack for f in findings}
    assert "utilization_over_100pct" in codes
    assert "output_exceeds_capacity" in codes
    assert "rate_out_of_bounds" in codes
    assert "negative_count" in codes
    # 非货币工作表不触发 economics 包
    assert "economics" not in packs


def test_plausibility_conservation_and_excessive_roi_and_custom_rule() -> None:
    ctx = PlausibilityContext(
        parameters=[],
        param_values={},
        options=[
            OptionDef(option_id="OPT-HIGH-ROI", summary="高回报方案", is_baseline=False, levers={}),
            OptionDef(option_id="OPT-BASE", summary="基线", is_baseline=True, levers={}),
        ],
        formulas={
            "monthly_cost_cny": "100000",
            "monthly_net_value_cny": "1500000",
            "total_output": "1000",
            "line_a_out": "600",
            "line_b_out": "250",
        },
        per_option={
            "OPT-HIGH-ROI": {
                "monthly_cost_cny": 100000.0,
                "monthly_net_value_cny": 1500000.0,
                "total_output": 1000.0,
                "line_a_out": 600.0,
                "line_b_out": 250.0,
            },
            "OPT-BASE": {
                "monthly_cost_cny": 0.0,
                "monthly_net_value_cny": 0.0,
                "total_output": 1000.0,
                "line_a_out": 700.0,
                "line_b_out": 300.0,
            },
        },
        objectives=[WorksheetObjective(key="monthly_net_value_cny", label="月净收益", unit="元", direction="maximize", weight=1.0)],
        ui_metrics=[
            UiMetricSpec(key="monthly_net_value_cny", label="月净收益", unit="元", format="currency_cny", direction="maximize"),
            UiMetricSpec(key="monthly_cost_cny", label="月投入", unit="元", format="currency_cny", direction="minimize"),
        ],
        part_of={"total_output": ["line_a_out", "line_b_out"]},
        baseline_option_id="OPT-BASE",
    )

    def _custom_pharma_rule(c: PlausibilityContext) -> list[PlausibilityFinding]:
        return [
            PlausibilityFinding(
                rule_pack="pharma",
                code="gmp_check",
                severity="info",
                message="自定义行业规则包生效",
            )
        ]

    register_plausibility_rule("pharma.gmp_check", _custom_pharma_rule, pack="pharma")
    try:
        findings = run_plausibility_checks(ctx)
    finally:
        unregister_plausibility_rule("pharma.gmp_check")

    codes = {f.code for f in findings}
    assert "excessive_roi_multiple" in codes
    assert "conservation_mismatch" in codes
    assert "gmp_check" in codes
