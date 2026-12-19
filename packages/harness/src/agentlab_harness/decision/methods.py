"""13c. `decision.methods` — Method-as-Code 垂直决策方法注册表与内置参考求解器。

严格践行方案 A（主产品沉淀垂直行业求解器，AgentLab Harness 负责标准注册、边界准入 Gate 3、
版本化策略分离、有界模拟对接与前端 `ui_schema` 驱动）：
- `DecisionMethodRegistry`：支持按 `method_id`（精确版本或最新版）与 `decision_domain` 检索；
- 内置 2 个纯函数、零 I/O、基于 `Decimal` 核算的参考求解器（同时包含黄金案例与前向评估模型）：
  1. `mfg-order-quote-gate@1.0.0`（制造业急单接单与报价，L2，完整复现规范 §6.2 算例）；
  2. `inv-slow-moving-disposal@1.0.0`（库存管理呆滞料处置，L3 护栏自动执行 / 超界自动升 L2）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
import threading
from typing import Any, Callable, Mapping

from agentlab_harness.decision.schema import (
    ActionStep,
    AssumptionItem,
    AutonomyLevel,
    DecisionOption,
    EvidenceRef,
    MissingInputItem,
    ObjectiveSpec,
    ResourceClaim,
)


@dataclass
class EligibilityResult:
    eligible: bool
    status: str = "OK"  # OK | NEEDS_INPUT | REFUSED
    missing_inputs: list[MissingInputItem] = field(default_factory=list)
    refusal_reason: str | None = None


@dataclass
class TunableParamSpec:
    name: str
    label: str
    min_value: float
    max_value: float
    step: float | None = None
    unit: str = ""
    is_integer: bool = False
    target: str = "action"  # action | assumption | fact

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "min": self.min_value,
            "max": self.max_value,
            "step": self.step,
            "unit": self.unit,
            "is_integer": self.is_integer,
            "target": self.target,
        }


@dataclass
class StressDistributionSpec:
    variable: str
    label: str
    kind: str = "normal"  # normal | uniform | triangular
    mean: float = 0.0
    std: float = 0.05
    low: float | None = None
    high: float | None = None
    mode: float | None = None
    apply_mode: str = "relative"  # relative | absolute

    def to_dict(self) -> dict[str, Any]:
        return {
            "variable": self.variable,
            "label": self.label,
            "kind": self.kind,
            "mean": self.mean,
            "std": self.std,
            "low": self.low,
            "high": self.high,
            "mode": self.mode,
            "apply_mode": self.apply_mode,
        }


@dataclass
class DecisionMethodSpec:
    method_id: str
    decision_domain: str
    title: str
    description: str = ""
    version: str = "1.0.0"
    execution_engine: str = "deterministic_python_solver"
    policy_version: str = "pol_default_v1"
    default_autonomy: AutonomyLevel = "L2"
    freshness_ttl_seconds: int = 900
    ttl_seconds: int = 14400
    required_approver_role: str = "业务负责人审批"
    required_facts: tuple[str, ...] = ()
    default_objectives: list[ObjectiveSpec] = field(default_factory=list)
    default_hard_constraints: list[str] = field(default_factory=list)
    default_policy: dict[str, Any] = field(default_factory=dict)
    default_assumptions: dict[str, Any] = field(default_factory=dict)
    l3_guardrails: list[str] = field(default_factory=list)
    tunable_params: list[TunableParamSpec] = field(default_factory=list)
    stress_distributions: list[StressDistributionSpec] = field(default_factory=list)
    fact_schema: list[dict[str, Any]] = field(default_factory=list)
    policy_schema: list[dict[str, Any]] = field(default_factory=list)
    ui_schema: dict[str, Any] = field(default_factory=dict)
    golden_cases: list[dict[str, Any]] = field(default_factory=list)
    eligibility_fn: Callable[[dict[str, Any], dict[str, Any]], EligibilityResult | dict[str, Any]] | None = None
    solve_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    forward_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    vectorized_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None

    @property
    def base_name(self) -> str:
        return self.method_id.split("@", 1)[0]

    def to_descriptor(self) -> dict[str, Any]:
        return {
            "method_id": self.method_id,
            "name": self.base_name,
            "version": self.version,
            "decision_domain": self.decision_domain,
            "title": self.title,
            "description": self.description,
            "execution_engine": self.execution_engine,
            "policy_version": self.policy_version,
            "default_autonomy": self.default_autonomy,
            "freshness_ttl_seconds": self.freshness_ttl_seconds,
            "ttl_seconds": self.ttl_seconds,
            "required_approver_role": self.required_approver_role,
            "required_facts": list(self.required_facts),
            "default_objectives": [o.model_dump() for o in self.default_objectives],
            "default_hard_constraints": list(self.default_hard_constraints),
            "default_policy": dict(self.default_policy),
            "default_assumptions": dict(self.default_assumptions),
            "l3_guardrails": list(self.l3_guardrails),
            "tunable_params": [p.to_dict() for p in self.tunable_params],
            "stress_distributions": [s.to_dict() for s in self.stress_distributions],
            "fact_schema": list(self.fact_schema),
            "policy_schema": list(self.policy_schema),
            "supports_forward_simulation": self.forward_model_fn is not None,
            "supports_vectorized_mc": self.vectorized_model_fn is not None,
            "ui_schema": dict(self.ui_schema),
            "golden_cases_count": len(self.golden_cases),
        }


def _d(val: Any) -> Decimal:
    return Decimal(str(val))


def _q2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q4(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# 内置参考求解器 1：制造业急单接单与报价（mfg-order-quote-gate@1.0.0）
# ---------------------------------------------------------------------------


def _mfg_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
    fact_defs: list[tuple[str, str, str]] = [
        ("order_qty", "缺少急单需求数量", "请从 CRM/ERP 报价单拉取客户急单套数"),
        ("target_unit_price", "缺少客户目标单价", "请从客户询价单获取目标含税/未税单价"),
        ("unit_bom_cost", "缺少单位物料 BOM 成本", "请从 ERP 成本表拉取最新物料核算成本"),
        ("line_available_hours", "缺少未来窗口产线剩余可用工时", "请查询 MES 排产视图 mes://line_b/capacity_next_14d"),
        ("hours_per_unit", "缺少单套产品标准工时", "请从工艺路线表获取单位工时"),
        ("material_safety_stock", "缺少关键物料当前可用安全库存", "请查询 WMS 库存视图 wms://inventory/bom_a"),
    ]
    missing: list[MissingInputItem] = []
    for key, reason, hint in fact_defs:
        if facts.get(key) is None:
            missing.append(MissingInputItem(field=key, reason=reason, acquisition_hint=hint, owner_role="生产计划员"))
    if missing:
        return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)

    qty = _d(facts["order_qty"])
    price = _d(facts["target_unit_price"])
    bom = _d(facts["unit_bom_cost"])
    hpu = _d(facts["hours_per_unit"])
    if qty <= 0 or price <= 0 or bom < 0 or hpu <= 0:
        return EligibilityResult(
            eligible=False,
            status="REFUSED",
            refusal_reason="输入物理参数非法：急单数量、目标单价与单件工时必须大于 0，物料成本不可为负。",
        )
    if facts.get("cross_border_bonded"):
        return EligibilityResult(
            eligible=False,
            status="REFUSED",
            refusal_reason="超出方法边界：mfg-order-quote-gate@1.0.0 仅覆盖单工厂离散组件急单，不覆盖跨境保税多币种转口订单。",
        )
    max_qty = _d(policy.get("max_supported_order_qty", 5000))
    if qty > max_qty:
        return EligibilityResult(
            eligible=False,
            status="REFUSED",
            refusal_reason=f"急单数量 {int(qty)} 超出本方法已验证产能线性边界（上限 {int(max_qty)} 套），请转重型 APS 排程求解器。",
        )
    return EligibilityResult(eligible=True, status="OK")


def _mfg_eval_action(
    action: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    """纯函数前向业务模型：给定动作（报价、首批交付量、是否分批）与环境快照，确定性核算财务与交付指标。"""
    qty = _d(facts["order_qty"])
    bom_unit = _d(facts["unit_bom_cost"]) * (_d("1") + _d(assumptions.get("material_cost_pct", 0)))
    avail_h = _d(facts["line_available_hours"])
    hpu = _d(facts["hours_per_unit"]) * (_d("1") + _d(assumptions.get("labor_hours_variance_pct", 0)))
    safety_stock = _d(facts["material_safety_stock"])
    labor_rate = _d(facts.get("labor_cost_per_hour", 200))
    ot_factor = _d(assumptions.get("weekend_overtime_factor", 2.0))
    max_ot_hours = _d(policy.get("max_weekend_overtime_hours", 24))
    air_freight_unit = _d(facts.get("rush_air_freight_per_unit", "104.4"))
    split_procure_unit = _d(facts.get("split_procurement_surcharge_per_unit", "77.4"))

    unit_price = _d(action.get("unit_price", facts["target_unit_price"]))
    first_batch_qty = min(qty, max(_d("0"), _d(action.get("first_batch_qty", qty))))
    second_batch_qty = qty - first_batch_qty

    # 首批在 7 天窗口内生产，超出常规工时走周末加班，超出最大加班上限则挤占 VIP 订单
    b1_hours = first_batch_qty * hpu
    b1_reg_h = min(b1_hours, avail_h)
    b1_ot_h = max(_d("0"), b1_hours - avail_h)
    overflow_h = max(_d("0"), b1_ot_h - max_ot_hours)
    vip_delay_days = float((overflow_h / _d("8")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)) if overflow_h > 0 else 0.0

    # 第二批在第 12 天常规工时生产，无加班与空运
    b2_hours = second_batch_qty * hpu
    labor_cost = (b1_reg_h + b2_hours) * labor_rate + b1_ot_h * labor_rate * ot_factor
    bom_cost = qty * bom_unit

    rush_shortage = max(_d("0"), first_batch_qty - safety_stock)
    logistics_cost = rush_shortage * air_freight_unit + second_batch_qty * split_procure_unit

    revenue = qty * unit_price
    total_cost = bom_cost + labor_cost + logistics_cost
    net_profit = revenue - total_cost
    margin_rate = (net_profit / revenue) if revenue > 0 else _d("0")

    # 7 天内交付比例作为准时交付率近似度量（无 VIP 延误时）
    on_time_rate = (first_batch_qty / qty) if (qty > 0 and second_batch_qty == 0) else _d("0.88")
    if vip_delay_days > 0:
        on_time_rate = max(_d("0"), on_time_rate - _d(str(vip_delay_days)) * _d("0.15"))

    # 若提价或分批，按显式假设评估期望丢单风险（仅做权衡提示，不混入确定性毛利）
    base_price = _d(facts["target_unit_price"])
    loss_prob = float(assumptions.get("price_hike_loss_prob", 0.2)) if (unit_price > base_price or second_batch_qty > 0) else 0.0
    expected_profit = float((net_profit * (_d("1") - _d(str(loss_prob)))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    return {
        "projected_metrics": {
            "gross_margin_rate": _q4(margin_rate),
            "net_profit_cny": _q2(net_profit),
            "revenue_cny": _q2(revenue),
            "total_cost_cny": _q2(total_cost),
            "on_time_delivery_rate": _q4(on_time_rate),
            "existing_vip_orders_delay_days": vip_delay_days,
            "vip_delay_days": vip_delay_days,
            "overtime_hours": _q2(b1_ot_h),
            "expected_profit_after_churn_cny": expected_profit,
        },
        "resource_claims": [
            ResourceClaim(
                resource_key=str(facts.get("line_resource_key") or "mes://line_b/capacity_next_14d"),
                quantity=_q2(b1_reg_h),
                unit="hours",
                available_capacity=float(avail_h),
                description=f"占用 B 产线未来 7 天常规可用工时 {_q2(b1_reg_h)} 小时",
            ),
            ResourceClaim(
                resource_key=str(facts.get("material_resource_key") or "wms://inventory/bom_a/M-104"),
                quantity=_q2(min(first_batch_qty, safety_stock)),
                unit="sets",
                available_capacity=float(safety_stock),
                description=f"锁定核心物料 M-104 现有安全库存 {int(min(first_batch_qty, safety_stock))} 套",
            ),
        ],
    }


def _mfg_eval_vec(
    action: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    shock_arrays: dict[str, Any],
) -> dict[str, Any]:
    import numpy as np

    n = next((int(a.shape[0]) for a in shock_arrays.values() if hasattr(a, "shape")), 0)
    if n <= 0:
        return {}
    qty = float(facts["order_qty"])
    mat_pct = np.asarray(shock_arrays.get("material_cost_pct", np.full(n, float(assumptions.get("material_cost_pct", 0.0)))), dtype=np.float64)
    lab_pct = np.asarray(shock_arrays.get("labor_hours_variance_pct", np.full(n, float(assumptions.get("labor_hours_variance_pct", 0.0)))), dtype=np.float64)
    bom_unit = float(facts["unit_bom_cost"]) * (1.0 + mat_pct)
    avail_h = float(facts["line_available_hours"])
    hpu = float(facts["hours_per_unit"]) * np.maximum(0.2, 1.0 + lab_pct)
    safety_stock = float(facts["material_safety_stock"])
    labor_rate = float(facts.get("labor_cost_per_hour", 200))
    ot_factor = float(assumptions.get("weekend_overtime_factor", 2.0))
    max_ot_hours = float(policy.get("max_weekend_overtime_hours", 24))
    air_freight_unit = float(facts.get("rush_air_freight_per_unit", 104.4))
    split_procure_unit = float(facts.get("split_procurement_surcharge_per_unit", 77.4))

    unit_price = float(action.get("unit_price", facts["target_unit_price"]))
    first_batch_qty = min(qty, max(0.0, float(action.get("first_batch_qty", qty))))
    second_batch_qty = qty - first_batch_qty

    b1_hours = first_batch_qty * hpu
    b1_reg_h = np.minimum(b1_hours, avail_h)
    b1_ot_h = np.maximum(0.0, b1_hours - avail_h)
    overflow_h = np.maximum(0.0, b1_ot_h - max_ot_hours)
    vip_delay_days = np.where(overflow_h > 0.0, np.round(overflow_h / 8.0, 1), 0.0)

    b2_hours = second_batch_qty * hpu
    labor_cost = (b1_reg_h + b2_hours) * labor_rate + b1_ot_h * labor_rate * ot_factor
    bom_cost = qty * bom_unit
    rush_shortage = max(0.0, first_batch_qty - safety_stock)
    logistics_cost = rush_shortage * air_freight_unit + second_batch_qty * split_procure_unit

    revenue = qty * unit_price
    total_cost = bom_cost + labor_cost + logistics_cost
    net_profit = revenue - total_cost
    margin_rate = net_profit / max(1.0, revenue)
    base_ot = (first_batch_qty / qty) if (qty > 0 and second_batch_qty == 0) else 0.88
    on_time_rate = np.maximum(0.0, base_ot - vip_delay_days * 0.15)
    return {
        "gross_margin_rate": margin_rate,
        "net_profit_cny": net_profit,
        "revenue_cny": np.full(n, revenue, dtype=np.float64),
        "total_cost_cny": total_cost,
        "on_time_delivery_rate": on_time_rate,
        "existing_vip_orders_delay_days": vip_delay_days,
        "vip_delay_days": vip_delay_days,
        "overtime_hours": b1_ot_h,
    }


def _mfg_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    qty = int(_d(facts["order_qty"]))
    target_price = float(_d(facts["target_unit_price"]))
    split_batch = int(min(_d(qty), _d(facts.get("split_first_batch_qty") or facts["material_safety_stock"])))
    split_price = float(_d(facts.get("split_unit_price", target_price + 15)))
    min_margin = float(policy.get("min_margin", 0.15))

    # OPT-1：按客户目标价全量 7 天急单接单
    r1 = _mfg_eval_action({"unit_price": target_price, "first_batch_qty": qty}, facts, policy, assumptions)
    m1 = r1["projected_metrics"]
    opt1_viol: list[str] = []
    if m1["gross_margin_rate"] < min_margin:
        opt1_viol.append(
            f"加班费与加急空运导致毛利率降至 {m1['gross_margin_rate']*100:.1f}%，低于 {min_margin*100:.0f}% 硬红线"
        )
    if m1["vip_delay_days"] > 0:
        opt1_viol.append(f"超出周末加班上限，导致既有 VIP 订单延期 {m1['vip_delay_days']} 天")

    opt1 = DecisionOption(
        option_id="OPT-1",
        summary=f"按客户目标价 {target_price:g} 元全量接单 {qty} 套，7 天内交付",
        is_baseline=False,
        feasible=len(opt1_viol) == 0,
        constraint_violations=opt1_viol,
        projected_metrics=m1,
        trade_offs=["无需重新议价，客户接受概率高，但加班与空运成本极高"],
        action_params={"unit_price": target_price, "first_batch_qty": qty},
        action_plan=[
            ActionStep(
                capability="erp.accept_rush_order",
                args={"qty": qty, "unit_price": target_price, "delivery_days": 7},
                rollback_capability="erp.cancel_order_reservation",
                description="ERP 录入全量急单并触发加急空运采购",
            )
        ],
        resource_claims=r1["resource_claims"],
    )

    # OPT-2：分批交付 + 小幅提价（零加班、零空运、零 VIP 延误）
    rem_qty = max(0, qty - split_batch)
    r2 = _mfg_eval_action({"unit_price": split_price, "first_batch_qty": split_batch}, facts, policy, assumptions)
    m2 = r2["projected_metrics"]
    loss_pct = int(round(float(assumptions.get("price_hike_loss_prob", 0.2)) * 100))
    opt2 = DecisionOption(
        option_id="OPT-2",
        summary=(
            f"分批交付：7 天先交 {split_batch} 套，第 12 天交余下 {rem_qty} 套，单价 {split_price:g} 元"
            if rem_qty > 0
            else f"7 天交付 {qty} 套，协商提价至 {split_price:g} 元"
        ),
        is_baseline=False,
        feasible=True,
        constraint_violations=[],
        projected_metrics=m2,
        trade_offs=[f"需与客户协商分批交付及小幅提价，存在约 {loss_pct}% 丢单风险（显式行为假设）"],
        action_params={"unit_price": split_price, "first_batch_qty": split_batch},
        action_plan=[
            ActionStep(
                capability="erp.reserve_material",
                args={"sku": "M-104", "qty": split_batch},
                rollback_capability="erp.release_material",
                description=f"在 ERP 锁定核心物料 M-104 安全库存 {split_batch} 套",
            ),
            ActionStep(
                capability="crm.send_counter_quote",
                args={"first_batch_qty": split_batch, "second_batch_qty": rem_qty, "unit_price": split_price},
                description="向客户发送分批报价确认单",
            ),
        ],
        resource_claims=r2["resource_claims"],
    )

    # OPT-3：拒绝本次急单，维持既有排产计划（强制基线方案）
    opt3 = DecisionOption(
        option_id="OPT-3",
        summary="拒绝本次急单，维持既有排产计划（基线方案）",
        is_baseline=True,
        feasible=True,
        constraint_violations=[],
        projected_metrics={
            "gross_margin_rate": 0.0,
            "net_profit_cny": 0.0,
            "revenue_cny": 0.0,
            "total_cost_cny": 0.0,
            "on_time_delivery_rate": 1.0,
            "existing_vip_orders_delay_days": 0.0,
            "vip_delay_days": 0.0,
            "overtime_hours": 0.0,
            "expected_profit_after_churn_cny": 0.0,
        },
        trade_offs=[f"零排产扰动与红线风险，但错失当期增量营收 {m2['revenue_cny']:,.0f} 元"],
        action_params={"unit_price": 0.0, "first_batch_qty": 0},
        action_plan=[],
        resource_claims=[],
    )

    # 双因素敏感性矩阵（原料成本波动 × 加班人工系数对 OPT-2 与 OPT-1 毛利率的影响）
    mat_steps = [-0.03, 0.0, 0.03, 0.05, 0.08]
    ot_steps = [1.5, 2.0, 2.5]
    cells: list[dict[str, Any]] = []
    for mc in mat_steps:
        for ot in ot_steps:
            cell_res = _mfg_eval_action(
                {"unit_price": split_price, "first_batch_qty": split_batch},
                facts,
                policy,
                {**assumptions, "material_cost_pct": mc, "weekend_overtime_factor": ot},
            )["projected_metrics"]
            cells.append(
                {
                    "material_cost_pct": mc,
                    "weekend_overtime_factor": ot,
                    "gross_margin_rate": cell_res["gross_margin_rate"],
                    "net_profit_cny": cell_res["net_profit_cny"],
                    "feasible": cell_res["gross_margin_rate"] >= min_margin,
                }
            )

    as_of = str(facts.get("_as_of_timestamp") or "")
    evidence_refs = [
        EvidenceRef(
            claim=f"当前 B 产线未来 7 天剩余可用工时为 {facts['line_available_hours']} 小时",
            source=str(facts.get("line_resource_key") or "mes://line_b/capacity_next_14d"),
            snapshot_time=as_of or "2026-12-18T07:55:00Z",
            formula_or_query="SUM(available_hours) - SUM(locked_wo_hours)",
            causal_grade="deterministic_formula",
        ),
        EvidenceRef(
            claim=f"核心物料 M-104 可用安全库存为 {facts['material_safety_stock']} 套，单位 BOM 成本 {facts['unit_bom_cost']} 元",
            source=str(facts.get("material_resource_key") or "wms://inventory/bom_a/M-104"),
            snapshot_time=as_of or "2026-12-18T07:55:00Z",
            formula_or_query="SUM(on_hand_qty - allocated_qty)",
            causal_grade="deterministic_formula",
        ),
    ]

    assumptions_list = [
        AssumptionItem(
            key="weekend_overtime_factor",
            label="周末加班人工系数",
            value=float(assumptions.get("weekend_overtime_factor", 2.0)),
            editable=True,
            range=[1.5, 3.0],
            causal_grade="explicit_assumption",
            note="B 产线周末最多安排 1 个加班班次（24 小时），人工费率按该倍数计提",
        ),
        AssumptionItem(
            key="price_hike_loss_prob",
            label="提价分批导致客户丢单概率",
            value=float(assumptions.get("price_hike_loss_prob", 0.2)),
            editable=True,
            range=[0.05, 0.6],
            causal_grade="explicit_assumption",
            note="销售侧经验估计，与确定性财务毛利严格隔离呈现",
        ),
        AssumptionItem(
            key="material_cost_pct",
            label="原料采购成本波动幅度",
            value=float(assumptions.get("material_cost_pct", 0.0)),
            editable=True,
            range=[-0.1, 0.15],
            causal_grade="explicit_assumption",
            note="用于敏感性矩阵与压力测试",
        ),
    ]

    return {
        "options": [opt1, opt2, opt3],
        "assumptions": assumptions_list,
        "evidence_refs": evidence_refs,
        "sensitivity_matrix": {
            "option_id": "OPT-2",
            "x_param": "material_cost_pct",
            "y_param": "weekend_overtime_factor",
            "cells": cells,
        },
        "rollback_or_followup": "若客户接受分批方案，需在 ERP 锁定物料 M-104 并在 T+14d 追踪实际工时与毛利偏差；若客户拒绝则一键释放预占库存。",
    }


def build_mfg_order_quote_method() -> DecisionMethodSpec:
    return DecisionMethodSpec(
        method_id="mfg-order-quote-gate@1.0.0",
        version="1.0.0",
        decision_domain="manufacturing.order_acceptance",
        title="制造业急单接单与报价门禁",
        description="基于产线可用工时、安全库存、加班系数与空运加急成本，确定性对比全量急单、分批提价与拒单基线方案。",
        execution_engine="deterministic_python_solver",
        policy_version="pol_mfg_quote_2026q4",
        default_autonomy="L2",
        freshness_ttl_seconds=900,
        ttl_seconds=14400,
        required_approver_role="销售总监与生产计划经理联合审批",
        required_facts=(
            "order_qty",
            "target_unit_price",
            "unit_bom_cost",
            "line_available_hours",
            "hours_per_unit",
            "material_safety_stock",
        ),
        default_objectives=[
            ObjectiveSpec(name="gross_margin_rate", direction="maximize", weight=0.6),
            ObjectiveSpec(name="on_time_delivery_rate", direction="maximize", weight=0.4),
        ],
        default_hard_constraints=[
            "gross_margin_rate >= 0.15",
            "existing_vip_orders_delay_days == 0",
        ],
        default_policy={
            "min_margin": 0.15,
            "max_weekend_overtime_hours": 24,
            "max_supported_order_qty": 5000,
        },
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
        tunable_params=[
            TunableParamSpec(name="unit_price", label="协商单价", min_value=380.0, max_value=520.0, step=5.0, unit="CNY", target="action"),
            TunableParamSpec(name="first_batch_qty", label="首批 7 天交付量", min_value=100.0, max_value=500.0, step=25.0, unit="套", is_integer=True, target="action"),
            TunableParamSpec(name="material_cost_pct", label="原料成本波动", min_value=-0.10, max_value=0.25, step=0.01, unit="%", target="assumption"),
        ],
        stress_distributions=[
            StressDistributionSpec(variable="material_cost_pct", label="原料涨跌波动", kind="normal", mean=0.01, std=0.035, apply_mode="absolute"),
            StressDistributionSpec(variable="labor_hours_variance_pct", label="产线工时效率波动", kind="normal", mean=0.0, std=0.06, apply_mode="absolute"),
        ],
        fact_schema=[
            {"key": "order_qty", "label": "急单需求数量", "type": "integer", "unit": "套", "required": True, "default": 500, "min": 1, "max": 10000, "step": 10, "source_hint": "CRM / ERP 客户报价单"},
            {"key": "target_unit_price", "label": "客户目标单价", "type": "number", "unit": "元", "required": True, "default": 420, "min": 1, "step": 5, "source_hint": "客户询价单"},
            {"key": "unit_bom_cost", "label": "单位物料 BOM 成本", "type": "number", "unit": "元", "required": True, "default": 300, "min": 1, "step": 5, "source_hint": "ERP 存货成本表"},
            {"key": "line_available_hours", "label": "产线未来可用工时", "type": "number", "unit": "小时", "required": True, "default": 42, "min": 0, "step": 1, "source_hint": "MES 排产视图"},
            {"key": "hours_per_unit", "label": "单套标准工时", "type": "number", "unit": "小时/套", "required": True, "default": 0.12, "min": 0.01, "step": 0.01, "source_hint": "工艺路线主数据"},
            {"key": "material_safety_stock", "label": "核心物料安全库存", "type": "integer", "unit": "套", "required": True, "default": 300, "min": 0, "step": 10, "source_hint": "WMS 安全库存视图"},
        ],
        policy_schema=[
            {"key": "min_margin", "label": "最低毛利率红线", "type": "percent", "unit": "%", "default": 0.15, "min": 0.0, "max": 0.8, "step": 0.01, "hint": "低于该毛利率的方案将自动标为不可行"},
            {"key": "max_weekend_overtime_hours", "label": "周末最大加班工时", "type": "number", "unit": "小时", "default": 24, "min": 0, "max": 72, "step": 2, "hint": "B 产线单周加班工时上限"},
            {"key": "max_supported_order_qty", "label": "单批最大受理数量", "type": "integer", "unit": "套", "default": 5000, "min": 100, "max": 50000, "step": 100, "hint": "超过该规模将触发显式拒答"},
        ],
        ui_schema={
            "primary_metrics": [
                {"key": "gross_margin_rate", "label": "毛利率", "format": "percent", "direction": "maximize"},
                {"key": "net_profit_cny", "label": "预计净利", "format": "currency_cny", "direction": "maximize"},
                {"key": "on_time_delivery_rate", "label": "准时交付率", "format": "percent", "direction": "maximize"},
                {"key": "vip_delay_days", "label": "VIP 延期天数", "format": "days", "direction": "minimize"},
            ],
            "default_modes_by_role": {
                "planner": "workbench",
                "sales_vp": "approval",
                "finance": "audit",
            },
            "visual_plugin": "manufacturing.sensitivity_heatmap",
        },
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
        eligibility_fn=_mfg_check_eligibility,
        solve_fn=_mfg_solve,
        forward_model_fn=_mfg_eval_action,
        vectorized_model_fn=_mfg_eval_vec,
    )


# ---------------------------------------------------------------------------
# 内置参考求解器 2：呆滞料处置（inv-slow-moving-disposal@1.0.0，支持 L3 护栏）
# ---------------------------------------------------------------------------


def _inv_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
    required = [
        ("stock_qty", "缺少呆滞料库存数量", "请查询 WMS 呆滞库存视图"),
        ("unit_book_cost", "缺少单位账面成本", "请查询 ERP 存货核算单价"),
        ("salvage_unit_price", "缺少折价清仓回收单价", "请向采购/渠道获取清仓报价"),
    ]
    missing = [
        MissingInputItem(field=k, reason=r, acquisition_hint=h, owner_role="库存计划员")
        for k, r, h in required
        if facts.get(k) is None
    ]
    if missing:
        return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)
    if _d(facts["stock_qty"]) <= 0 or _d(facts["unit_book_cost"]) <= 0:
        return EligibilityResult(eligible=False, status="REFUSED", refusal_reason="呆滞料库存数量与账面单价必须大于 0。")
    return EligibilityResult(eligible=True, status="OK")


def _inv_eval_action(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    qty = _d(facts["stock_qty"])
    cost = _d(facts["unit_book_cost"])
    salvage_base = _d(facts["salvage_unit_price"])
    salvage_shock = _d(assumptions.get("salvage_price_pct", 0.0))
    salvage = max(_d("0"), salvage_base * (_d("1") + salvage_shock))
    holding_cost_rate = _d(assumptions.get("annual_holding_cost_rate", 0.18))
    sub_qty = min(qty, max(_d("0"), _d(action_params.get("substitute_qty", 0))))
    clr_qty = min(qty - sub_qty, max(_d("0"), _d(action_params.get("clearance_qty", qty - sub_qty))))
    book_value = qty * cost
    cash_recovered = sub_qty * cost * _d("0.92") + clr_qty * salvage
    writeoff = max(_d("0"), book_value - cash_recovered) if (sub_qty + clr_qty) > 0 else _d("0")
    recovery_rate = cash_recovered / book_value if book_value > 0 else _d("0")
    remaining_qty = max(_d("0"), qty - sub_qty - clr_qty)
    carrying_drag = remaining_qty * cost * holding_cost_rate
    return {
        "projected_metrics": {
            "cash_recovered_cny": _q2(cash_recovered),
            "recovery_rate": _q4(recovery_rate),
            "writeoff_value_cny": _q2(writeoff),
            "carrying_drag_cny": _q2(carrying_drag),
        },
        "resource_claims": [],
    }


def _inv_eval_vec(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    shock_arrays: dict[str, Any],
) -> dict[str, Any]:
    import numpy as np

    n = next((int(a.shape[0]) for a in shock_arrays.values() if hasattr(a, "shape")), 0)
    if n <= 0:
        return {}
    qty = float(facts["stock_qty"])
    cost = float(facts["unit_book_cost"])
    salvage_base = float(facts["salvage_unit_price"])
    shock = np.asarray(shock_arrays.get("salvage_price_pct", np.full(n, float(assumptions.get("salvage_price_pct", 0.0)))), dtype=np.float64)
    salvage = np.maximum(0.0, salvage_base * (1.0 + shock))
    holding_rate = float(assumptions.get("annual_holding_cost_rate", 0.18))
    sub_qty = min(qty, max(0.0, float(action_params.get("substitute_qty", 0))))
    clr_qty = min(qty - sub_qty, max(0.0, float(action_params.get("clearance_qty", qty - sub_qty))))
    book_value = max(1.0, qty * cost)
    cash_recovered = sub_qty * cost * 0.92 + clr_qty * salvage
    writeoff = np.maximum(0.0, book_value - cash_recovered) if (sub_qty + clr_qty) > 0 else np.zeros(n, dtype=np.float64)
    recovery_rate = cash_recovered / book_value
    carrying_drag = np.full(n, max(0.0, qty - sub_qty - clr_qty) * cost * holding_rate, dtype=np.float64)
    return {
        "cash_recovered_cny": cash_recovered,
        "recovery_rate": recovery_rate,
        "writeoff_value_cny": writeoff,
        "carrying_drag_cny": carrying_drag,
    }


def _inv_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    qty = _d(facts["stock_qty"])
    cost = _d(facts["unit_book_cost"])
    salvage = _d(facts["salvage_unit_price"])
    holding_cost_rate = _d(assumptions.get("annual_holding_cost_rate", 0.18))
    substitute_qty = min(qty, max(_d("0"), _d(facts.get("internal_substitute_qty", 0))))
    book_value = qty * cost

    # OPT-1: 内部替代 + 折价清仓
    rem = qty - substitute_qty
    cash_recovered = substitute_qty * cost * _d("0.92") + rem * salvage
    writeoff_1 = max(_d("0"), book_value - cash_recovered)
    recovery_rate_1 = cash_recovered / book_value if book_value > 0 else _d("0")

    # OPT-2: 全量折价清仓
    cash_2 = qty * salvage
    writeoff_2 = max(_d("0"), book_value - cash_2)
    recovery_rate_2 = cash_2 / book_value if book_value > 0 else _d("0")

    # OPT-3: 维持现状（基线：继续承担仓储与资金占用损耗）
    annual_drag = book_value * holding_cost_rate

    opt1 = DecisionOption(
        option_id="OPT-1",
        summary=f"内部替代 {int(substitute_qty)} 件 + 折价清仓余下 {int(rem)} 件",
        is_baseline=False,
        feasible=True,
        projected_metrics={
            "cash_recovered_cny": _q2(cash_recovered),
            "recovery_rate": _q4(recovery_rate_1),
            "writeoff_value_cny": _q2(writeoff_1),
            "carrying_drag_cny": 0.0,
        },
        trade_offs=["需研发确认替代 BOM 兼容性，但现金回收率最高"],
        action_params={"substitute_qty": int(substitute_qty), "clearance_qty": int(rem)},
        action_plan=[
            ActionStep(
                capability="wms.execute_inventory_disposal",
                args={"substitute_qty": int(substitute_qty), "clearance_qty": int(rem), "sku": str(facts.get("sku") or "SKU-SLOW")},
                rollback_capability="wms.revert_disposal_draft",
                description="生成内部领料替代与清仓处置单",
            )
        ],
    )
    opt2 = DecisionOption(
        option_id="OPT-2",
        summary=f"全量 {int(qty)} 件直接折价清仓（单价 {float(salvage):g} 元）",
        is_baseline=False,
        feasible=True,
        projected_metrics={
            "cash_recovered_cny": _q2(cash_2),
            "recovery_rate": _q4(recovery_rate_2),
            "writeoff_value_cny": _q2(writeoff_2),
            "carrying_drag_cny": 0.0,
        },
        trade_offs=["执行最快，但账面减值高于内部替代组合方案"],
        action_params={"substitute_qty": 0, "clearance_qty": int(qty)},
        action_plan=[
            ActionStep(
                capability="wms.execute_inventory_disposal",
                args={"substitute_qty": 0, "clearance_qty": int(qty), "sku": str(facts.get("sku") or "SKU-SLOW")},
                description="发起全量折价清仓单",
            )
        ],
    )
    opt3 = DecisionOption(
        option_id="OPT-3",
        summary="暂不处置，维持现有库存（基线方案）",
        is_baseline=True,
        feasible=True,
        projected_metrics={
            "cash_recovered_cny": 0.0,
            "recovery_rate": 0.0,
            "writeoff_value_cny": 0.0,
            "carrying_drag_cny": _q2(annual_drag),
        },
        trade_offs=[f"当期无账面核销，但年化仓储与资金占用成本约 {_q2(annual_drag):,.0f} 元且有过期报废风险"],
        action_params={"substitute_qty": 0, "clearance_qty": 0},
        action_plan=[],
    )

    return {
        "options": [opt1, opt2, opt3],
        "assumptions": [
            AssumptionItem(
                key="annual_holding_cost_rate",
                label="年化库存持有成本率",
                value=float(holding_cost_rate),
                editable=True,
                range=[0.08, 0.35],
                causal_grade="explicit_assumption",
            )
        ],
        "evidence_refs": [
            EvidenceRef(
                claim=f"呆滞料账面库存 {int(qty)} 件，账面总值 {_q2(book_value)} 元",
                source="wms://inventory/slow_moving",
                snapshot_time=str(facts.get("_as_of_timestamp") or "2026-12-18T08:00:00Z"),
                formula_or_query="SUM(on_hand_qty * unit_book_cost) WHERE aging_days > 180",
                causal_grade="deterministic_formula",
            )
        ],
        "rollback_or_followup": "处置单生效后 30 天复核实际清仓回款与库龄下降幅度。",
    }


def build_inv_slow_moving_method() -> DecisionMethodSpec:
    return DecisionMethodSpec(
        method_id="inv-slow-moving-disposal@1.0.0",
        version="1.0.0",
        decision_domain="inventory.slow_moving_disposal",
        title="呆滞料分级处置与现金流释放",
        description="对比内部替代、折价清仓与维持现状基线方案，支持 L3 减值护栏内自动执行、超界自动升级人工审批。",
        execution_engine="deterministic_python_solver",
        policy_version="pol_inv_disposal_2026q4",
        default_autonomy="L3",
        freshness_ttl_seconds=3600,
        ttl_seconds=28800,
        required_approver_role="供应链总监与财务经理审批",
        required_facts=("stock_qty", "unit_book_cost", "salvage_unit_price"),
        default_objectives=[
            ObjectiveSpec(name="cash_recovered_cny", direction="maximize", weight=0.65),
            ObjectiveSpec(name="writeoff_value_cny", direction="minimize", weight=0.35),
        ],
        default_hard_constraints=["recovery_rate >= policy_min_recovery_rate"],
        default_policy={"min_recovery_rate": 0.30, "l3_max_writeoff_cny": 50000.0},
        default_assumptions={"annual_holding_cost_rate": 0.18, "salvage_price_pct": 0.0},
        l3_guardrails=["writeoff_value_cny <= policy_l3_max_writeoff_cny", "recovery_rate >= 0.45"],
        tunable_params=[
            TunableParamSpec(
                name="substitute_qty",
                label="内部替代消耗数量",
                target="action",
                min_value=0.0,
                max_value=500.0,
                step=10.0,
                is_integer=True,
                unit="件",
            ),
            TunableParamSpec(
                name="salvage_price_pct",
                label="清仓单价波动幅度",
                target="assumption",
                min_value=-0.30,
                max_value=0.20,
                step=0.05,
                unit="比例",
            ),
        ],
        stress_distributions=[
            StressDistributionSpec(
                variable="salvage_price_pct",
                label="折价清仓价格波动",
                kind="normal",
                mean=0.0,
                std=0.08,
                low=-0.30,
                high=0.20,
                apply_mode="absolute",
            ),
        ],
        fact_schema=[
            {"key": "sku", "label": "呆滞物料编码", "type": "string", "unit": "", "required": False, "default": "SKU-M104", "source_hint": "WMS 物料主数据"},
            {"key": "stock_qty", "label": "呆滞库存数量", "type": "integer", "unit": "件", "required": True, "default": 400, "min": 1, "step": 10, "source_hint": "WMS 库龄超 180 天视图"},
            {"key": "unit_book_cost", "label": "单位账面成本", "type": "number", "unit": "元", "required": True, "default": 120, "min": 1, "step": 5, "source_hint": "ERP 存货核算单价"},
            {"key": "salvage_unit_price", "label": "折价清仓回收单价", "type": "number", "unit": "元", "required": True, "default": 68, "min": 0, "step": 2, "source_hint": "渠道清仓报价"},
            {"key": "internal_substitute_qty", "label": "可内部替代消耗量", "type": "integer", "unit": "件", "required": False, "default": 160, "min": 0, "step": 10, "source_hint": "研发替代 BOM 评估"},
        ],
        policy_schema=[
            {"key": "min_recovery_rate", "label": "最低现金回收率红线", "type": "percent", "unit": "%", "default": 0.30, "min": 0.0, "max": 1.0, "step": 0.05, "hint": "低于该回收率的清仓方案禁止推荐"},
            {"key": "l3_max_writeoff_cny", "label": "L3 自动审批减值上限", "type": "number", "unit": "元", "default": 50000, "min": 0, "step": 5000, "hint": "账面减值超界自动升级人工审批"},
        ],
        ui_schema={
            "primary_metrics": [
                {"key": "cash_recovered_cny", "label": "预计回收现金", "format": "currency_cny", "direction": "maximize"},
                {"key": "recovery_rate", "label": "现金回收率", "format": "percent", "direction": "maximize"},
                {"key": "writeoff_value_cny", "label": "账面减值", "format": "currency_cny", "direction": "minimize"},
            ],
            "default_modes_by_role": {"planner": "workbench", "supply_vp": "approval", "finance": "audit"},
        },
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
        eligibility_fn=_inv_check_eligibility,
        solve_fn=_inv_solve,
        forward_model_fn=_inv_eval_action,
        vectorized_model_fn=_inv_eval_vec,
    )


class DecisionMethodRegistry:
    """线程安全的垂直决策方法注册表。"""

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._lock = threading.Lock()
        self._methods: dict[str, DecisionMethodSpec] = {}
        if register_builtins:
            from agentlab_harness.decision.solvers import (
                build_proc_partner_allocation_method,
                build_sales_promo_pricing_method,
            )
            from agentlab_harness.decision.universal import (
                build_universal_resource_allocation_method,
                build_universal_scenario_method,
            )

            self.register_spec(build_universal_scenario_method())
            self.register_spec(build_universal_resource_allocation_method())
            self.register_spec(build_mfg_order_quote_method())
            self.register_spec(build_inv_slow_moving_method())
            self.register_spec(build_proc_partner_allocation_method())
            self.register_spec(build_sales_promo_pricing_method())

    def register_spec(self, spec: DecisionMethodSpec) -> DecisionMethodSpec:
        with self._lock:
            self._methods[spec.method_id] = spec
        return spec

    def register(
        self,
        func: Callable[..., Any] | None = None,
        *,
        method_id: str,
        domain: str,
        title: str | None = None,
        description: str = "",
        default_autonomy: AutonomyLevel = "L2",
        freshness_ttl_seconds: int = 900,
        ttl_seconds: int = 14400,
        required_approver_role: str = "业务负责人审批",
        required_facts: tuple[str, ...] = (),
        default_objectives: list[ObjectiveSpec | dict[str, Any]] | None = None,
        default_hard_constraints: list[str] | None = None,
        default_policy: dict[str, Any] | None = None,
        default_assumptions: dict[str, Any] | None = None,
        l3_guardrails: list[str] | None = None,
        tunable_params: list[TunableParamSpec] | None = None,
        stress_distributions: list[StressDistributionSpec] | None = None,
        fact_schema: list[dict[str, Any]] | None = None,
        policy_schema: list[dict[str, Any]] | None = None,
        golden_cases: list[dict[str, Any]] | None = None,
        execution_engine: str = "deterministic_python_solver",
        ui_schema: dict[str, Any] | None = None,
        eligibility_fn: Callable[[dict[str, Any], dict[str, Any]], EligibilityResult | dict[str, Any]] | None = None,
        forward_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        vectorized_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        policy_version: str = "pol_custom_v1",
    ) -> Any:
        """装饰器：将纯函数垂直求解器注册到当前 Harness 实例。"""
        version = method_id.split("@", 1)[1] if "@" in method_id else "1.0.0"
        norm_objs = [
            o if isinstance(o, ObjectiveSpec) else ObjectiveSpec.model_validate(o)
            for o in (default_objectives or [])
        ]

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            spec = DecisionMethodSpec(
                method_id=method_id,
                version=version,
                decision_domain=domain,
                title=title or fn.__name__,
                description=description or (fn.__doc__ or "").strip(),
                execution_engine=execution_engine,
                policy_version=policy_version,
                default_autonomy=default_autonomy,
                freshness_ttl_seconds=freshness_ttl_seconds,
                ttl_seconds=ttl_seconds,
                required_approver_role=required_approver_role,
                required_facts=tuple(required_facts),
                default_objectives=norm_objs,
                default_hard_constraints=list(default_hard_constraints or []),
                default_policy=dict(default_policy or {}),
                default_assumptions=dict(default_assumptions or {}),
                l3_guardrails=list(l3_guardrails or []),
                tunable_params=list(tunable_params or []),
                stress_distributions=list(stress_distributions or []),
                fact_schema=list(fact_schema or []),
                policy_schema=list(policy_schema or []),
                golden_cases=list(golden_cases or []),
                ui_schema=dict(ui_schema or {}),
                eligibility_fn=eligibility_fn,
                solve_fn=fn,
                forward_model_fn=forward_model_fn,
                vectorized_model_fn=vectorized_model_fn,
            )
            self.register_spec(spec)
            return fn

        if func is not None:
            return _decorator(func)
        return _decorator

    @staticmethod
    def _semver_key(ver: str) -> tuple[int, ...]:
        parts: list[int] = []
        for token in str(ver or "0").split("."):
            digits = "".join(ch for ch in token if ch.isdigit())
            parts.append(int(digits) if digits else 0)
        return tuple(parts or [0])

    def get(self, method_id: str) -> DecisionMethodSpec | None:
        with self._lock:
            if method_id in self._methods:
                return self._methods[method_id]
            # 允许按不带 @version 的基名匹配最新版本（按 SemVer 数值排序）
            matches = [m for m in self._methods.values() if m.base_name == method_id]
        if not matches:
            return None
        matches.sort(key=lambda m: self._semver_key(m.version), reverse=True)
        return matches[0]

    def resolve(self, *, method_id: str | None = None, decision_domain: str = "") -> DecisionMethodSpec | None:
        if method_id:
            found = self.get(method_id)
            if found is not None:
                return found
        clean_domain = str(decision_domain or "").strip()
        if not clean_domain:
            return None
        with self._lock:
            matches = [m for m in self._methods.values() if m.decision_domain == clean_domain]
        if not matches:
            return None
        matches.sort(key=lambda m: self._semver_key(m.version), reverse=True)
        return matches[0]

    def list_methods(self, *, domain: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._methods.values())
        if domain:
            items = [m for m in items if m.decision_domain == domain]
        items.sort(key=lambda m: (m.decision_domain, m.method_id))
        return [m.to_descriptor() for m in items]

    def run_eligibility(self, spec: DecisionMethodSpec, facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
        if spec.eligibility_fn is not None:
            raw = spec.eligibility_fn(facts, policy)
            if isinstance(raw, EligibilityResult):
                return raw
            if isinstance(raw, Mapping):
                st = str(raw.get("status") or "OK").upper()
                if st == "OK":
                    return EligibilityResult(eligible=True, status="OK")
                if st == "NEEDS_INPUT":
                    items = [
                        it if isinstance(it, MissingInputItem) else (
                            MissingInputItem.model_validate(it)
                            if isinstance(it, Mapping)
                            else MissingInputItem(field=str(it), reason=f"缺少必填业务事实 `{it}`")
                        )
                        for it in (raw.get("missing_inputs") or [])
                    ]
                    return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=items)
                return EligibilityResult(
                    eligible=False,
                    status="REFUSED",
                    refusal_reason=str(raw.get("reason") or raw.get("refusal_reason") or "不满足方法前置准入条件"),
                )
        # 默认 required_facts 检查
        missing = [
            MissingInputItem(field=k, reason=f"缺少必填业务事实 `{k}`")
            for k in spec.required_facts
            if facts.get(k) is None
        ]
        if missing:
            return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)
        return EligibilityResult(eligible=True, status="OK")
