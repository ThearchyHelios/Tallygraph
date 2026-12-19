"""13m. `decision.solvers` — Tier 3 线性/混合整数规划辅助求解器、Tier 4 远程优化微服务适配器与垂直行业求解器。

覆盖：
1. `solve_linear_program`（Tier 3）：优先调用 `scipy.optimize.linprog` / `milp`，无 scipy 时自动降级至纯 Python 确定性单纯形 / 有界网格求解；
2. `RemoteSolverAdapter`（Tier 4）：带 SSRF 防护的外部优化微服务 HTTP 适配器；
3. 垂直行业求解器 #3：`proc-supplier-allocation@1.0.0`（采购份额分配与账期现金流健康度优化）；
4. 垂直行业求解器 #4：`sales-promo-pricing@1.0.0`（渠道促销梯度与动态净利定价决策）。
"""
from __future__ import annotations

from typing import Any, Sequence

from agentlab_harness.decision.methods import (
    DecisionMethodSpec,
    EligibilityResult,
    StressDistributionSpec,
    TunableParamSpec,
)
from agentlab_harness.decision.schema import (
    ActionStep,
    AssumptionItem,
    DecisionOption,
    EvidenceRef,
    MissingInputItem,
    ObjectiveSpec,
    ResourceClaim,
    utc_iso,
)


def solve_linear_program(
    c: Sequence[float],
    *,
    A_ub: Sequence[Sequence[float]] | None = None,
    b_ub: Sequence[float] | None = None,
    A_eq: Sequence[Sequence[float]] | None = None,
    b_eq: Sequence[float] | None = None,
    bounds: Sequence[tuple[float | None, float | None]] | None = None,
    integrality: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Tier 3 线性规划 / 混合整数规划（LP/MILP）求解器封装：优先使用 SciPy HiGHS，无 SciPy 时走纯 Python 确定性求解。"""
    n = len(c)
    eff_bounds = list(bounds) if bounds is not None else [(0.0, None)] * n
    try:
        from scipy.optimize import linprog  # type: ignore[import-untyped]

        kwargs: dict[str, Any] = {
            "A_ub": list(A_ub) if A_ub else None,
            "b_ub": list(b_ub) if b_ub else None,
            "A_eq": list(A_eq) if A_eq else None,
            "b_eq": list(b_eq) if b_eq else None,
            "bounds": eff_bounds,
            "method": "highs",
        }
        if integrality is not None:
            kwargs["integrality"] = list(integrality)
        res = linprog(list(c), **kwargs)
        return {
            "success": bool(res.success),
            "engine": "scipy_highs_lp",
            "x": [float(v) for v in res.x] if res.x is not None else None,
            "fun": float(res.fun) if res.fun is not None else None,
            "message": str(res.message),
        }
    except Exception:  # noqa: BLE001
        pass

    # 纯 Python 确定性有界 LP 兜底（适用于 2-3 维资源分配：枚举极点与等式约束投影）
    if n == 2 and A_eq and b_eq and len(A_eq) == 1 and abs(A_eq[0][0]) > 1e-9 and abs(A_eq[0][1]) > 1e-9:
        a0, a1 = float(A_eq[0][0]), float(A_eq[0][1])
        rhs = float(b_eq[0])
        lo0 = float(eff_bounds[0][0] or 0.0)
        hi0 = float(eff_bounds[0][1] if eff_bounds[0][1] is not None else rhs / a0)
        lo1 = float(eff_bounds[1][0] or 0.0)
        hi1 = float(eff_bounds[1][1] if eff_bounds[1][1] is not None else rhs / a1)
        # 有效 x0 区间
        x0_min = max(lo0, (rhs - a1 * hi1) / a0)
        x0_max = min(hi0, (rhs - a1 * lo1) / a0)
        if x0_min > x0_max + 1e-9:
            return {"success": False, "engine": "python_lp_fallback", "x": None, "fun": None, "message": "无可行解"}
        candidates = [x0_min, x0_max, (x0_min + x0_max) / 2.0]
        if A_ub and b_ub:
            for row, bval in zip(A_ub, b_ub):
                coef = float(row[0]) - float(row[1]) * (a0 / a1)
                const = float(row[1]) * (rhs / a1)
                if abs(coef) > 1e-9:
                    crit = (float(bval) - const) / coef
                    if x0_min - 1e-9 <= crit <= x0_max + 1e-9:
                        candidates.append(max(x0_min, min(x0_max, crit)))
        best_x: list[float] | None = None
        best_fun = float("inf")
        for x0 in candidates:
            x1 = (rhs - a0 * x0) / a1
            if integrality and any(integrality):
                x0 = round(x0)
                x1 = round((rhs - a0 * x0) / a1)
            if x0 < lo0 - 1e-7 or x0 > hi0 + 1e-7 or x1 < lo1 - 1e-7 or x1 > hi1 + 1e-7:
                continue
            ok = True
            if A_ub and b_ub:
                for row, bval in zip(A_ub, b_ub):
                    if float(row[0]) * x0 + float(row[1]) * x1 > float(bval) + 1e-6:
                        ok = False
                        break
            if not ok:
                continue
            val = float(c[0]) * x0 + float(c[1]) * x1
            if val < best_fun:
                best_fun = val
                best_x = [round(x0, 6), round(x1, 6)]
        if best_x is not None:
            return {"success": True, "engine": "python_lp_fallback", "x": best_x, "fun": round(best_fun, 6), "message": "最优解"}
    return {"success": False, "engine": "python_lp_fallback", "x": None, "fun": None, "message": "请安装 scipy 以求解高维 LP/MILP"}


class RemoteSolverAdapter:
    """Tier 4 外部运筹优化微服务适配基类（带 SSRF 防护与结果校验）。"""

    def __init__(self, endpoint_url: str, *, timeout_s: float = 30.0, allow_intranet: bool = False) -> None:
        self.endpoint_url = str(endpoint_url or "").strip()
        self.timeout_s = max(1.0, float(timeout_s))
        self.allow_intranet = bool(allow_intranet)

    async def solve(self, facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        import asyncio
        from urllib.parse import urlparse
        import httpx

        pins: dict[str, str] = {}
        try:
            from app.tools.net import _pinned_transport, resolve_safe_url

            safe_url, pinned_ip = await resolve_safe_url(self.endpoint_url, allow_intranet=self.allow_intranet)
            host = (urlparse(safe_url).hostname or "").split("%", 1)[0].strip().lower()
            if host and pinned_ip:
                pins[host] = pinned_ip
            transport = _pinned_transport(pins)
        except ImportError:
            from agentlab_harness._io import pinned_transport_standalone, resolve_safe_url_standalone

            safe_url, pinned_ip = await asyncio.to_thread(
                resolve_safe_url_standalone, self.endpoint_url, allow_private=self.allow_intranet
            )
            host = (urlparse(safe_url).hostname or "").split("%", 1)[0].strip().lower()
            if host and pinned_ip:
                pins[host] = pinned_ip
            transport = pinned_transport_standalone(pins)

        async with httpx.AsyncClient(
            timeout=self.timeout_s,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            resp = await client.post(
                safe_url,
                json={"facts": facts, "policy": policy, "assumptions": assumptions},
                headers={"Content-Type": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("options"), list):
            raise ValueError("远程求解器返回格式非法：必须包含 `options` 列表")
        return data


# ---------------------------------------------------------------------------
# 垂直行业求解器 #3：采购份额分配与账期现金流健康度（proc-supplier-allocation@1.0.0）
# ---------------------------------------------------------------------------


def _proc_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
    required = ("demand_qty", "partner_a_unit_cost", "partner_b_unit_cost", "partner_a_payment_days", "partner_b_payment_days")
    missing = [
        MissingInputItem(field=k, reason=f"缺少采购决策必填事实 `{k}`", acquisition_hint="请从 ERP 采购台账补齐")
        for k in required
        if facts.get(k) is None
    ]
    if missing:
        return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)
    if float(facts["demand_qty"]) <= 0:
        return EligibilityResult(eligible=False, status="REFUSED", refusal_reason="采购需求数量必须大于 0")
    return EligibilityResult(eligible=True, status="OK")


def _proc_eval_share(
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
    # 账期延长释放的等效现金缓冲天数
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


def _proc_eval_vec(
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


def _proc_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    demand = float(facts["demand_qty"])
    max_cap = float(policy.get("max_single_share", 0.70))
    cost_a = float(facts["partner_a_unit_cost"]) * (1.0 + float(assumptions.get("partner_a_price_drift_pct", 0.0)))
    cost_b = float(facts["partner_b_unit_cost"]) * (1.0 + float(assumptions.get("partner_b_price_drift_pct", 0.0)))

    # 利用 Tier 3 线性规划求成本最小且满足单一份额上限的分配比例
    lp = solve_linear_program(
        [cost_a, cost_b],
        A_eq=[[1.0, 1.0]],
        b_eq=[1.0],
        bounds=[(1.0 - max_cap, max_cap), (1.0 - max_cap, max_cap)],
    )
    opt_share_a = float(lp["x"][0]) if lp.get("success") and lp.get("x") else (max_cap if cost_a <= cost_b else 1.0 - max_cap)

    m_single = _proc_eval_share({"partner_a_share": 1.0 if cost_a <= cost_b else 0.0}, facts, policy, assumptions)["projected_metrics"]
    m_lp = _proc_eval_share({"partner_a_share": opt_share_a}, facts, policy, assumptions)["projected_metrics"]
    m_base = _proc_eval_share({"partner_a_share": 0.5}, facts, policy, assumptions)["projected_metrics"]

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


def build_proc_partner_allocation_method() -> DecisionMethodSpec:
    return DecisionMethodSpec(
        method_id="proc-supplier-allocation@1.0.0",
        version="1.0.0",
        decision_domain="procurement.supplier_allocation",
        title="采购份额分配与账期现金流优化",
        description="基于线性规划在单源断供份额上限与现金流安全水位约束下，求取双源采购总成本最低的订单分配方案。",
        execution_engine="scipy_highs_lp",
        policy_version="pol_proc_alloc_2026q4",
        default_autonomy="L2",
        freshness_ttl_seconds=1800,
        ttl_seconds=28800,
        required_approver_role="采购总监与财务总监联合审批",
        required_facts=("demand_qty", "partner_a_unit_cost", "partner_b_unit_cost", "partner_a_payment_days", "partner_b_payment_days"),
        default_objectives=[
            ObjectiveSpec(name="total_procurement_cost_cny", direction="minimize", weight=0.65),
            ObjectiveSpec(name="weighted_payment_days", direction="maximize", weight=0.35),
        ],
        default_hard_constraints=[
            "max_single_partner_share <= policy_max_single_share",
            "cash_buffer_days >= policy_min_cash_buffer_days",
        ],
        default_policy={"max_single_share": 0.70, "min_cash_buffer_days": 30.0},
        default_assumptions={"partner_a_price_drift_pct": 0.0, "partner_b_price_drift_pct": 0.0, "unit_rework_cost_cny": 25.0},
        l3_guardrails=["total_procurement_cost_cny <= 300000", "max_single_partner_share <= 0.70"],
        tunable_params=[
            TunableParamSpec(name="partner_a_share", label="A 方采购份额", min_value=0.0, max_value=1.0, step=0.05, unit="比例", target="action"),
            TunableParamSpec(name="partner_a_price_drift_pct", label="A 方报价波动", min_value=-0.15, max_value=0.20, step=0.02, unit="%", target="assumption"),
        ],
        stress_distributions=[
            StressDistributionSpec(variable="partner_a_price_drift_pct", label="A 方原料涨跌", kind="normal", mean=0.01, std=0.04, apply_mode="absolute"),
        ],
        fact_schema=[
            {"key": "demand_qty", "label": "本期采购总需求", "type": "integer", "unit": "件", "required": True, "default": 2000, "min": 1, "step": 100},
            {"key": "partner_a_unit_cost", "label": "A 方含税单价", "type": "number", "unit": "元", "required": True, "default": 115, "min": 1, "step": 1},
            {"key": "partner_b_unit_cost", "label": "B 方含税单价", "type": "number", "unit": "元", "required": True, "default": 124, "min": 1, "step": 1},
            {"key": "partner_a_payment_days", "label": "A 方账期", "type": "integer", "unit": "天", "required": True, "default": 30, "min": 0, "step": 15},
            {"key": "partner_b_payment_days", "label": "B 方账期", "type": "integer", "unit": "天", "required": True, "default": 60, "min": 0, "step": 15},
            {"key": "cash_reserve_cny", "label": "当前可用现金储备", "type": "number", "unit": "元", "required": False, "default": 1000000, "min": 0, "step": 50000},
        ],
        policy_schema=[
            {"key": "max_single_share", "label": "单一合作方份额红线", "type": "percent", "unit": "%", "default": 0.70, "min": 0.3, "max": 1.0, "step": 0.05},
            {"key": "min_cash_buffer_days", "label": "最低现金缓冲天数", "type": "number", "unit": "天", "default": 30, "min": 7, "max": 180, "step": 5},
        ],
        ui_schema={
            "primary_metrics": [
                {"key": "total_procurement_cost_cny", "label": "采购总成本", "format": "currency_cny", "direction": "minimize"},
                {"key": "weighted_payment_days", "label": "加权账期", "format": "days", "direction": "maximize"},
                {"key": "max_single_partner_share", "label": "最大单源占比", "format": "percent", "direction": "minimize"},
                {"key": "cash_buffer_days", "label": "现金缓冲天数", "format": "days", "direction": "maximize"},
            ],
            "default_modes_by_role": {"planner": "workbench", "sales_vp": "approval", "finance": "audit"},
        },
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
        eligibility_fn=_proc_check_eligibility,
        solve_fn=_proc_solve,
        forward_model_fn=_proc_eval_share,
        vectorized_model_fn=_proc_eval_vec,
    )


# ---------------------------------------------------------------------------
# 垂直行业求解器 #4：渠道促销梯度与动态净利定价（sales-promo-pricing@1.0.0）
# ---------------------------------------------------------------------------


def _promo_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
    required = ("base_price_cny", "unit_cost_cny", "baseline_volume", "available_stock_qty", "promo_budget_cny")
    missing = [
        MissingInputItem(field=k, reason=f"缺少渠道促销定价必填事实 `{k}`", acquisition_hint="请从 CRM / ERP 价格表补齐")
        for k in required
        if facts.get(k) is None
    ]
    if missing:
        return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)
    if float(facts["base_price_cny"]) <= float(facts["unit_cost_cny"]):
        return EligibilityResult(eligible=False, status="REFUSED", refusal_reason="标价不高于单位成本，禁止发起折扣促销")
    return EligibilityResult(eligible=True, status="OK")


def _promo_eval_discount(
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


def _promo_eval_vec(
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


def _promo_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    m_aggr = _promo_eval_discount({"discount_rate": 0.22}, facts, policy, assumptions)["projected_metrics"]
    m_tier = _promo_eval_discount({"discount_rate": 0.08}, facts, policy, assumptions)["projected_metrics"]
    m_base = _promo_eval_discount({"discount_rate": 0.0}, facts, policy, assumptions)["projected_metrics"]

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
            AssumptionItem(key="price_elasticity", label="渠道价格弹性系数", value=float(assumptions.get("price_elasticity", 3.0)), editable=True, range=[0.5, 4.5], causal_grade="statistical_correlation", note="基于历史大促统计关联估算，非严格因果实验"),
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


def build_sales_promo_pricing_method() -> DecisionMethodSpec:
    return DecisionMethodSpec(
        method_id="sales-promo-pricing@1.0.0",
        version="1.0.0",
        decision_domain="commercial.channel_promotion",
        title="渠道促销梯度与动态定价决策",
        description="结合库存上限、促销预算与价格弹性，确定性测算全渠道大促、分层阶梯促销与原价基线的净贡献利润权衡。",
        execution_engine="deterministic_python_solver",
        policy_version="pol_promo_pricing_2026q4",
        default_autonomy="L2",
        freshness_ttl_seconds=1800,
        ttl_seconds=14400,
        required_approver_role="商业运营总监与财务经理联合审批",
        required_facts=("base_price_cny", "unit_cost_cny", "baseline_volume", "available_stock_qty", "promo_budget_cny"),
        default_objectives=[
            ObjectiveSpec(name="net_contribution_cny", direction="maximize", weight=0.65),
            ObjectiveSpec(name="projected_volume", direction="maximize", weight=0.35),
        ],
        default_hard_constraints=[
            "promo_budget_used_cny <= promo_budget_cny",
            "net_margin_rate >= policy_min_net_margin",
        ],
        default_policy={"min_net_margin": 0.25},
        default_assumptions={"price_elasticity": 3.0},
        l3_guardrails=["promo_budget_used_cny <= 100000", "net_margin_rate >= 0.25"],
        tunable_params=[
            TunableParamSpec(name="discount_rate", label="渠道折扣力度", min_value=0.0, max_value=0.30, step=0.02, unit="比例", target="action"),
            TunableParamSpec(name="price_elasticity", label="价格弹性系数", min_value=0.8, max_value=4.5, step=0.2, unit="倍", target="assumption"),
        ],
        stress_distributions=[
            StressDistributionSpec(variable="price_elasticity", label="需求弹性波动", kind="normal", mean=3.0, std=0.45, low=0.5, high=4.5, apply_mode="absolute"),
        ],
        fact_schema=[
            {"key": "base_price_cny", "label": "商品标准单价", "type": "number", "unit": "元", "required": True, "default": 500, "min": 1, "step": 10},
            {"key": "unit_cost_cny", "label": "单位综合成本", "type": "number", "unit": "元", "required": True, "default": 250, "min": 1, "step": 10},
            {"key": "baseline_volume", "label": "原价基准销量", "type": "integer", "unit": "件", "required": True, "default": 1200, "min": 1, "step": 50},
            {"key": "available_stock_qty", "label": "当前可售库存上限", "type": "integer", "unit": "件", "required": True, "default": 1800, "min": 1, "step": 50},
            {"key": "promo_budget_cny", "label": "促销补贴预算上限", "type": "number", "unit": "元", "required": True, "default": 100000, "min": 0, "step": 10000},
        ],
        policy_schema=[
            {"key": "min_net_margin", "label": "最低净贡献毛利率红线", "type": "percent", "unit": "%", "default": 0.25, "min": 0.05, "max": 0.6, "step": 0.02},
        ],
        ui_schema={
            "primary_metrics": [
                {"key": "net_contribution_cny", "label": "预计净贡献利润", "format": "currency_cny", "direction": "maximize"},
                {"key": "net_margin_rate", "label": "净贡献毛利率", "format": "percent", "direction": "maximize"},
                {"key": "projected_volume", "label": "预计销量", "format": "number", "direction": "maximize"},
                {"key": "promo_budget_used_cny", "label": "消耗促销预算", "format": "currency_cny", "direction": "minimize"},
            ],
            "default_modes_by_role": {"planner": "workbench", "sales_vp": "approval", "finance": "audit"},
        },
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
        eligibility_fn=_promo_check_eligibility,
        solve_fn=_promo_solve,
        forward_model_fn=_promo_eval_discount,
        vectorized_model_fn=_promo_eval_vec,
    )
