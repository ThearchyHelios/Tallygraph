"""商业运营与促销定价确定性垂直求解器（`promo_pricing`，纯内核零 `app.*` 依赖）。"""
from __future__ import annotations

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


def promo_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    required = ("base_price_cny", "unit_cost_cny", "baseline_volume", "available_stock_qty", "promo_budget_cny")
    missing = [
        MissingInputItem(field=k, reason=f"缺少渠道促销定价必填事实 `{k}`", acquisition_hint="请从 CRM / ERP 价格表补齐")
        for k in required
        if facts.get(k) is None
    ]
    if missing:
        return {"status": "NEEDS_INPUT", "missing_inputs": missing}
    if float(facts["base_price_cny"]) <= float(facts["unit_cost_cny"]):
        return {"status": "REFUSED", "reason": "标价不高于单位成本，禁止发起折扣促销"}
    return {"status": "OK"}


def promo_eval_discount(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    base_p = float(facts["base_price_cny"])
    unit_c = float(facts["unit_cost_cny"])
    base_vol = float(facts["baseline_volume"])
    stock = float(facts["available_stock_qty"])
    elasticity = float(assumptions.get("price_elasticity", 3.0))
    promo_fixed = float(facts.get("promo_fixed_fee_cny", 8000.0))

    discount_rate = max(0.0, min(0.45, float(action_params.get("discount_rate", 0.08))))
    eff_price = base_p * (1.0 - discount_rate)
    demand = round(base_vol * (1.0 + elasticity * discount_rate))
    sold_qty = min(stock, demand)
    revenue = sold_qty * eff_price
    promo_subsidy = sold_qty * (base_p - eff_price) + (promo_fixed if discount_rate > 0 else 0.0)
    net_contrib = sold_qty * (eff_price - unit_c) - (promo_fixed if discount_rate > 0 else 0.0)
    net_margin_rate = net_contrib / max(1.0, revenue)
    return {
        "projected_metrics": {
            "net_contribution_cny": round(net_contrib, 2),
            "net_margin_rate": round(net_margin_rate, 4),
            "projected_volume": float(sold_qty),
            "promo_budget_used_cny": round(promo_subsidy, 2),
        }
    }


def promo_eval_vec(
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
    base_p = float(facts["base_price_cny"])
    unit_c = float(facts["unit_cost_cny"])
    base_vol = float(facts["baseline_volume"])
    stock = float(facts["available_stock_qty"])
    elasticity = np.asarray(shock_arrays.get("price_elasticity", np.full(n, float(assumptions.get("price_elasticity", 3.0)))), dtype=np.float64)
    promo_fixed = float(facts.get("promo_fixed_fee_cny", 8000.0))

    discount_rate = max(0.0, min(0.45, float(action_params.get("discount_rate", 0.08))))
    eff_price = base_p * (1.0 - discount_rate)
    demand = np.round(base_vol * np.maximum(0.1, 1.0 + elasticity * discount_rate))
    sold_qty = np.minimum(stock, demand)
    revenue = sold_qty * eff_price
    fixed_eff = promo_fixed if discount_rate > 0 else 0.0
    promo_subsidy = sold_qty * (base_p - eff_price) + fixed_eff
    net_contrib = sold_qty * (eff_price - unit_c) - fixed_eff
    net_margin = net_contrib / np.maximum(1.0, revenue)
    return {
        "net_contribution_cny": net_contrib,
        "net_margin_rate": net_margin,
        "projected_volume": sold_qty,
        "promo_budget_used_cny": promo_subsidy,
    }


def promo_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    m_aggr = promo_eval_discount({"discount_rate": 0.22}, facts, policy, assumptions)["projected_metrics"]
    m_tier = promo_eval_discount({"discount_rate": 0.08}, facts, policy, assumptions)["projected_metrics"]
    m_base = promo_eval_discount({"discount_rate": 0.0}, facts, policy, assumptions)["projected_metrics"]

    opt1 = DecisionOption(
        option_id="OPT-1",
        summary="激进大促（全渠道 78 折冲量清库）",
        feasible=True,
        projected_metrics=m_aggr,
        trade_offs=["销量拉动明显，但补贴耗尽促销预算且稀释净贡献毛利率"],
        action_params={"discount_rate": 0.22},
        action_plan=[
            ActionStep(
                capability="crm.publish_channel_promo",
                args={"discount_rate": 0.22},
                rollback_capability="crm.revoke_channel_promo",
                description="下发 78 折全渠道促销价目表",
            )
        ],
    )
    opt2 = DecisionOption(
        option_id="OPT-2",
        summary="分层阶梯促销（核心渠道 92 折满减，严守品牌价盘与预算）",
        feasible=True,
        projected_metrics=m_tier,
        trade_offs=["在促销预算与净利红线内实现净贡献利润与销量双提升"],
        action_params={"discount_rate": 0.08},
        action_plan=[
            ActionStep(
                capability="crm.publish_channel_promo",
                args={"discount_rate": 0.08},
                rollback_capability="crm.revoke_channel_promo",
                description="下发核心渠道 92 折阶梯促销方案",
            )
        ],
        resource_claims=[
            ResourceClaim(
                resource_key="promo_budget_cny",
                quantity=float(m_tier["promo_budget_used_cny"]),
                unit="元",
                available_capacity=float(facts["promo_budget_cny"]),
                description="本期渠道促销预算预占",
            )
        ],
    )
    opt3 = DecisionOption(
        option_id="OPT-3",
        summary="维持原价不促销（基线方案）",
        is_baseline=True,
        feasible=True,
        projected_metrics=m_base,
        trade_offs=["零价格体系扰动，但错失旺季增量份额窗口"],
        action_params={"discount_rate": 0.0},
    )
    return {
        "options": [opt1, opt2, opt3],
        "assumptions": [
            AssumptionItem(
                key="price_elasticity",
                label="渠道价格弹性系数",
                value=float(assumptions.get("price_elasticity", 3.0)),
                editable=True,
                range=[0.5, 4.5],
                causal_grade="statistical_correlation",
                note="基于历史大促统计关联估算，非严格因果实验",
            ),
        ],
        "evidence_refs": [
            EvidenceRef(
                claim=f"基于标价 ¥{facts['base_price_cny']} 与库存上限 {facts['available_stock_qty']} 件确定性测算三档折扣净贡献利润",
                source="solver://sales-promo-pricing",
                snapshot_time=as_of,
                formula_or_query="net_contribution = min(stock, base_vol*(1+e*d)) * (p*(1-d) - cost) - fixed_fee",
                causal_grade="deterministic_formula",
            )
        ],
        "rollback_or_followup": "促销上线 T+7d 后追踪实际核销预算与毛利率偏差，若破价则一键撤销活动价目表。",
    }
