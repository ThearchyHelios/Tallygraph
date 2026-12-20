"""制造业与供应链确定性垂直求解器（纯函数、零 I/O、零 `app.*` 依赖）。

包含 3 个已锁定黄金数值等价性的垂直求解器：
- `mfg_order_quote`：急单接单与报价门禁（精确复现企业决策规范 §6.2）；
- `inv_disposal`：呆滞料分级处置与现金流释放（L3 护栏）；
- `supplier_share`：双源采购份额分配与账期现金流优化（LP 求解）。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from agentlab_harness.decision.schema import (
    ActionStep,
    AssumptionItem,
    DecisionOption,
    EvidenceRef,
    MissingInputItem,
    ResourceClaim,
    utc_iso,
)
from agentlab_harness.decision.solvers.lp import solve_linear_program


def _d(val: Any) -> Decimal:
    return Decimal(str(val))


def _q2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q4(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# 1. mfg_order_quote
# ---------------------------------------------------------------------------


def mfg_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    fact_defs: list[tuple[str, str, str]] = [
        ("order_qty", "缺少急单需求数量", "请从 CRM/ERP 报价单拉取客户急单套数"),
        ("target_unit_price", "缺少客户目标单价", "请从客户询价单获取目标含税/未税单价"),
        ("unit_bom_cost", "缺少单位物料 BOM 成本", "请从 ERP 成本表拉取最新物料核算成本"),
        ("line_available_hours", "缺少未来窗口产线剩余可用工时", "请查询 MES 排产视图 mes://line_b/capacity_next_14d"),
        ("hours_per_unit", "缺少单套产品标准工时", "请从工艺路线表获取单位工时"),
        ("material_safety_stock", "缺少关键物料当前可用安全库存", "请查询 WMS 库存视图 wms://inventory/bom_a"),
    ]
    missing = [
        MissingInputItem(field=k, reason=r, acquisition_hint=h, owner_role="生产计划员")
        for k, r, h in fact_defs
        if facts.get(k) is None
    ]
    if missing:
        return {"status": "NEEDS_INPUT", "missing_inputs": missing}

    qty = _d(facts["order_qty"])
    price = _d(facts["target_unit_price"])
    bom = _d(facts["unit_bom_cost"])
    hpu = _d(facts["hours_per_unit"])
    if qty <= 0 or price <= 0 or bom < 0 or hpu <= 0:
        return {
            "status": "REFUSED",
            "reason": "输入物理参数非法：急单数量、目标单价与单件工时必须大于 0，物料成本不可为负。",
        }
    if facts.get("cross_border_bonded"):
        return {
            "status": "REFUSED",
            "reason": "超出方法边界：mfg-order-quote-gate@1.0.0 仅覆盖单工厂离散组件急单，不覆盖跨境保税多币种转口订单。",
        }
    max_qty = _d(policy.get("max_supported_order_qty", 5000))
    if qty > max_qty:
        return {
            "status": "REFUSED",
            "reason": f"急单数量 {int(qty)} 超出本方法已验证产能线性边界（上限 {int(max_qty)} 套），请转重型 APS 排程求解器。",
        }
    return {"status": "OK"}


def mfg_eval_action(
    action: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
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

    b1_hours = first_batch_qty * hpu
    b1_reg_h = min(b1_hours, avail_h)
    b1_ot_h = max(_d("0"), b1_hours - avail_h)
    overflow_h = max(_d("0"), b1_ot_h - max_ot_hours)
    vip_delay_days = float((overflow_h / _d("8")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)) if overflow_h > 0 else 0.0

    b2_hours = second_batch_qty * hpu
    labor_cost = (b1_reg_h + b2_hours) * labor_rate + b1_ot_h * labor_rate * ot_factor
    bom_cost = qty * bom_unit

    rush_shortage = max(_d("0"), first_batch_qty - safety_stock)
    logistics_cost = rush_shortage * air_freight_unit + second_batch_qty * split_procure_unit

    revenue = qty * unit_price
    total_cost = bom_cost + labor_cost + logistics_cost
    net_profit = revenue - total_cost
    margin_rate = (net_profit / revenue) if revenue > 0 else _d("0")

    on_time_rate = (first_batch_qty / qty) if (qty > 0 and second_batch_qty == 0) else _d("0.88")
    if vip_delay_days > 0:
        on_time_rate = max(_d("0"), on_time_rate - _d(str(vip_delay_days)) * _d("0.15"))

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


def mfg_eval_vec(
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


def mfg_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    qty = int(_d(facts["order_qty"]))
    target_price = float(_d(facts["target_unit_price"]))
    split_batch = int(min(_d(qty), _d(facts.get("split_first_batch_qty") or facts["material_safety_stock"])))
    split_price = float(_d(facts.get("split_unit_price", target_price + 15)))
    min_margin = float(policy.get("min_margin", 0.15))

    r1 = mfg_eval_action({"unit_price": target_price, "first_batch_qty": qty}, facts, policy, assumptions)
    m1 = r1["projected_metrics"]
    opt1_viol: list[str] = []
    if m1["gross_margin_rate"] < min_margin:
        opt1_viol.append(f"加班费与加急空运导致毛利率降至 {m1['gross_margin_rate']*100:.1f}%，低于 {min_margin*100:.0f}% 硬红线")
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

    rem_qty = max(0, qty - split_batch)
    r2 = mfg_eval_action({"unit_price": split_price, "first_batch_qty": split_batch}, facts, policy, assumptions)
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

    mat_steps = [-0.03, 0.0, 0.03, 0.05, 0.08]
    ot_steps = [1.5, 2.0, 2.5]
    cells: list[dict[str, Any]] = []
    for mc in mat_steps:
        for ot in ot_steps:
            cell_res = mfg_eval_action(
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


# ---------------------------------------------------------------------------
# 2. inv_disposal
# ---------------------------------------------------------------------------


def inv_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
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
        return {"status": "NEEDS_INPUT", "missing_inputs": missing}
    if _d(facts["stock_qty"]) <= 0 or _d(facts["unit_book_cost"]) <= 0:
        return {"status": "REFUSED", "reason": "呆滞料库存数量与账面单价必须大于 0。"}
    return {"status": "OK"}


def inv_eval_action(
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


def inv_eval_vec(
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


def inv_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    qty = _d(facts["stock_qty"])
    cost = _d(facts["unit_book_cost"])
    salvage = _d(facts["salvage_unit_price"])
    holding_cost_rate = _d(assumptions.get("annual_holding_cost_rate", 0.18))
    substitute_qty = min(qty, max(_d("0"), _d(facts.get("internal_substitute_qty", 0))))
    book_value = qty * cost

    rem = qty - substitute_qty
    cash_recovered = substitute_qty * cost * _d("0.92") + rem * salvage
    writeoff_1 = max(_d("0"), book_value - cash_recovered)
    recovery_rate_1 = cash_recovered / book_value if book_value > 0 else _d("0")

    cash_2 = qty * salvage
    writeoff_2 = max(_d("0"), book_value - cash_2)
    recovery_rate_2 = cash_2 / book_value if book_value > 0 else _d("0")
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


# ---------------------------------------------------------------------------
# 3. supplier_share
# ---------------------------------------------------------------------------


def proc_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    required = ("demand_qty", "partner_a_unit_cost", "partner_b_unit_cost", "partner_a_payment_days", "partner_b_payment_days")
    missing = [
        MissingInputItem(field=k, reason=f"缺少采购决策必填事实 `{k}`", acquisition_hint="请从 ERP 采购台账补齐")
        for k in required
        if facts.get(k) is None
    ]
    if missing:
        return {"status": "NEEDS_INPUT", "missing_inputs": missing}
    if float(facts["demand_qty"]) <= 0:
        return {"status": "REFUSED", "reason": "采购需求数量必须大于 0"}
    return {"status": "OK"}


def proc_eval_share(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    demand = float(facts["demand_qty"])
    cost_a = float(facts["partner_a_unit_cost"]) * (1.0 + float(assumptions.get("partner_a_price_drift_pct", 0.0)))
    cost_b = float(facts["partner_b_unit_cost"]) * (1.0 + float(assumptions.get("partner_b_price_drift_pct", 0.0)))
    pay_a = float(facts["partner_a_payment_days"])
    pay_b = float(facts["partner_b_payment_days"])
    defect_a = float(facts.get("partner_a_defect_rate", 0.02))
    defect_b = float(facts.get("partner_b_defect_rate", 0.01))
    rework_cost = float(assumptions.get("unit_rework_cost_cny", 25.0))
    daily_cash_need = max(1.0, float(facts.get("daily_cash_outflow_cny", 20000.0)))
    cash_on_hand = float(facts.get("cash_reserve_cny", 1_000_000.0))

    share_a = max(0.0, min(1.0, float(action_params.get("partner_a_share", 0.6))))
    share_b = round(1.0 - share_a, 6)
    qty_a = round(demand * share_a)
    qty_b = max(0, round(demand - qty_a))

    total_cost = qty_a * (cost_a + defect_a * rework_cost) + qty_b * (cost_b + defect_b * rework_cost)
    weighted_pay_days = share_a * pay_a + share_b * pay_b
    cash_buffer_days = (cash_on_hand + (total_cost * weighted_pay_days / 365.0)) / daily_cash_need
    max_single_share = max(share_a, share_b)
    return {
        "projected_metrics": {
            "total_procurement_cost_cny": round(total_cost, 2),
            "avg_unit_cost_cny": round(total_cost / max(1.0, demand), 2),
            "weighted_payment_days": round(weighted_pay_days, 1),
            "cash_buffer_days": round(cash_buffer_days, 1),
            "max_single_partner_share": round(max_single_share, 4),
        }
    }


def proc_eval_vec(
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
    demand = float(facts["demand_qty"])
    drift_a = np.asarray(shock_arrays.get("partner_a_price_drift_pct", np.full(n, float(assumptions.get("partner_a_price_drift_pct", 0.0)))), dtype=np.float64)
    drift_b = np.asarray(shock_arrays.get("partner_b_price_drift_pct", np.full(n, float(assumptions.get("partner_b_price_drift_pct", 0.0)))), dtype=np.float64)
    cost_a = float(facts["partner_a_unit_cost"]) * (1.0 + drift_a)
    cost_b = float(facts["partner_b_unit_cost"]) * (1.0 + drift_b)
    pay_a = float(facts["partner_a_payment_days"])
    pay_b = float(facts["partner_b_payment_days"])
    defect_a = float(facts.get("partner_a_defect_rate", 0.02))
    defect_b = float(facts.get("partner_b_defect_rate", 0.01))
    rework_cost = float(assumptions.get("unit_rework_cost_cny", 25.0))
    daily_cash = max(1.0, float(facts.get("daily_cash_outflow_cny", 20000.0)))
    cash_on_hand = float(facts.get("cash_reserve_cny", 1_000_000.0))

    share_a = max(0.0, min(1.0, float(action_params.get("partner_a_share", 0.6))))
    share_b = round(1.0 - share_a, 6)
    qty_a = round(demand * share_a)
    qty_b = max(0, round(demand - qty_a))

    total_cost = qty_a * (cost_a + defect_a * rework_cost) + qty_b * (cost_b + defect_b * rework_cost)
    weighted_pay = share_a * pay_a + share_b * pay_b
    cash_buffer = (cash_on_hand + (total_cost * weighted_pay / 365.0)) / daily_cash
    return {
        "total_procurement_cost_cny": total_cost,
        "avg_unit_cost_cny": total_cost / max(1.0, demand),
        "weighted_payment_days": np.full(n, weighted_pay, dtype=np.float64),
        "cash_buffer_days": cash_buffer,
        "max_single_partner_share": np.full(n, max(share_a, share_b), dtype=np.float64),
    }


def proc_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    demand = float(facts["demand_qty"])
    max_cap = float(policy.get("max_single_share", 0.70))
    cost_a = float(facts["partner_a_unit_cost"]) * (1.0 + float(assumptions.get("partner_a_price_drift_pct", 0.0)))
    cost_b = float(facts["partner_b_unit_cost"]) * (1.0 + float(assumptions.get("partner_b_price_drift_pct", 0.0)))

    lp = solve_linear_program(
        [cost_a, cost_b],
        A_eq=[[1.0, 1.0]],
        b_eq=[1.0],
        bounds=[(1.0 - max_cap, max_cap), (1.0 - max_cap, max_cap)],
    )
    opt_share_a = float(lp["x"][0]) if lp.get("success") and lp.get("x") else (max_cap if cost_a <= cost_b else 1.0 - max_cap)

    m_single = proc_eval_share({"partner_a_share": 1.0 if cost_a <= cost_b else 0.0}, facts, policy, assumptions)["projected_metrics"]
    m_lp = proc_eval_share({"partner_a_share": opt_share_a}, facts, policy, assumptions)["projected_metrics"]
    m_base = proc_eval_share({"partner_a_share": 0.5}, facts, policy, assumptions)["projected_metrics"]

    opt1 = DecisionOption(
        option_id="OPT-1",
        summary=f"单一最低价集中采购（全量 {int(demand)} 件交由低价方）",
        feasible=True,
        projected_metrics=m_single,
        trade_offs=["单价最低，但存在单一供货商断供集中度风险，突破份额上限红线"],
        action_params={"partner_a_share": 1.0 if cost_a <= cost_b else 0.0},
        action_plan=[
            ActionStep(
                capability="erp.allocate_purchase_order",
                args={"demand_qty": int(demand), "partner_a_share": 1.0 if cost_a <= cost_b else 0.0},
                rollback_capability="erp.cancel_purchase_allocation",
                description="下发集中采购份额分配单",
            )
        ],
    )
    opt2 = DecisionOption(
        option_id="OPT-2",
        summary=f"LP 护栏最优双源分配（A 方 {opt_share_a * 100:.0f}% / B 方 {(1 - opt_share_a) * 100:.0f}%）",
        feasible=True,
        projected_metrics=m_lp,
        trade_offs=["严守单一合作方份额上限与现金流缓冲水位，兼顾采购成本与账期弹性"],
        action_params={"partner_a_share": round(opt_share_a, 4)},
        action_plan=[
            ActionStep(
                capability="erp.allocate_purchase_order",
                args={"demand_qty": int(demand), "partner_a_share": round(opt_share_a, 4)},
                rollback_capability="erp.cancel_purchase_allocation",
                description="下发双源均衡采购分配单并锁定账期条款",
            )
        ],
        resource_claims=[
            ResourceClaim(
                resource_key="procurement_budget_cny",
                quantity=float(m_lp["total_procurement_cost_cny"]),
                unit="元",
                available_capacity=float(facts.get("cash_reserve_cny", 1_000_000.0)),
                description="本期采购现金预算预占",
            )
        ],
    )
    opt3 = DecisionOption(
        option_id="OPT-3",
        summary="维持既有 50% / 50% 均分采购策略（基线方案）",
        is_baseline=True,
        feasible=True,
        projected_metrics=m_base,
        trade_offs=["零商务谈判切换摩擦，但未充分利用低价与长账期组合优势"],
        action_params={"partner_a_share": 0.5},
    )
    return {
        "options": [opt1, opt2, opt3],
        "assumptions": [
            AssumptionItem(key="partner_a_price_drift_pct", label="A 方原料报价波动", value=float(assumptions.get("partner_a_price_drift_pct", 0.0)), editable=True, range=[-0.15, 0.20]),
            AssumptionItem(key="partner_b_price_drift_pct", label="B 方原料报价波动", value=float(assumptions.get("partner_b_price_drift_pct", 0.0)), editable=True, range=[-0.15, 0.20]),
            AssumptionItem(key="unit_rework_cost_cny", label="单件来料不良返工成本", value=float(assumptions.get("unit_rework_cost_cny", 25.0)), editable=True, range=[0.0, 100.0]),
        ],
        "evidence_refs": [
            EvidenceRef(
                claim=f"线性规划引擎（{lp.get('engine')}）在单源上限 {max_cap * 100:.0f}% 下求得最优份额 A={opt_share_a * 100:.1f}%",
                source="solver://proc-supplier-allocation",
                snapshot_time=as_of,
                formula_or_query="min(cost_a * x_a + cost_b * x_b) s.t. x_a + x_b = 1, x_i <= max_single_share",
                causal_grade="deterministic_formula",
            )
        ],
        "rollback_or_followup": "若合作方调整账期或交付违约，可通过补偿动作释放已下发份额并重新触发双源均衡计算。",
    }
