"""跨行业预算与资源分配凹最大化 KKT 求解器（`lp_allocation`，纯内核零 `app.*` 依赖）。"""
from __future__ import annotations

import math
from typing import Any, Mapping

from agentlab_harness.decision.schema import (
    AssumptionItem,
    DecisionOption,
    EvidenceRef,
    MissingInputItem,
    ResourceClaim,
    utc_iso,
)


def _extract_buckets(facts: dict[str, Any]) -> list[dict[str, Any]]:
    raw = facts.get("buckets")
    if isinstance(raw, list) and len(raw) >= 2:
        out: list[dict[str, Any]] = []
        for idx, b in enumerate(raw[:8], start=1):
            if not isinstance(b, Mapping):
                continue
            out.append(
                {
                    "id": str(b.get("id") or f"b{idx}"),
                    "name": str(b.get("name") or f"方向 {idx}"),
                    "base_roi": max(0.05, float(b.get("base_roi", 2.0))),
                    "elasticity": max(0.25, min(0.95, float(b.get("elasticity", 0.72)))),
                    "ref_alloc": max(1.0, float(b.get("ref_alloc", float(facts.get("total_budget_cny", 1_000_000)) / max(2, len(raw))))),
                    "min_share": max(0.0, min(0.8, float(b.get("min_share", 0.05)))),
                    "max_share": max(0.1, min(1.0, float(b.get("max_share", 0.65)))),
                    "vol": max(0.01, float(b.get("vol", 0.12))),
                }
            )
        if len(out) >= 2:
            return out

    total = max(1.0, float(facts.get("total_budget_cny", 1_000_000.0)))
    ref = total / 3.0
    return [
        {
            "id": "bucket_a",
            "name": str(facts.get("bucket_a_name") or "核心增长渠道 / 方向 A"),
            "base_roi": max(0.05, float(facts.get("bucket_a_roi", 3.2))),
            "elasticity": max(0.25, min(0.95, float(facts.get("bucket_a_elasticity", 0.72)))),
            "ref_alloc": ref,
            "min_share": 0.10,
            "max_share": float(facts.get("max_single_bucket_share", 0.60)),
            "vol": float(facts.get("bucket_a_vol", 0.16)),
        },
        {
            "id": "bucket_b",
            "name": str(facts.get("bucket_b_name") or "留存复购运营 / 方向 B"),
            "base_roi": max(0.05, float(facts.get("bucket_b_roi", 2.6))),
            "elasticity": max(0.25, min(0.95, float(facts.get("bucket_b_elasticity", 0.78)))),
            "ref_alloc": ref,
            "min_share": 0.10,
            "max_share": float(facts.get("max_single_bucket_share", 0.60)),
            "vol": float(facts.get("bucket_b_vol", 0.09)),
        },
        {
            "id": "bucket_c",
            "name": str(facts.get("bucket_c_name") or "新客探索孵化 / 方向 C"),
            "base_roi": max(0.05, float(facts.get("bucket_c_roi", 2.1))),
            "elasticity": max(0.25, min(0.95, float(facts.get("bucket_c_elasticity", 0.85)))),
            "ref_alloc": ref,
            "min_share": 0.05,
            "max_share": float(facts.get("max_single_bucket_share", 0.60)),
            "vol": float(facts.get("bucket_c_vol", 0.22)),
        },
    ]


def _normalize_shares(weights: list[float], mins: list[float], maxs: list[float]) -> list[float]:
    n = len(weights)
    w = [max(mins[i], min(maxs[i], max(0.0, float(weights[i])))) for i in range(n)]
    for _ in range(25):
        s = sum(w)
        if math.isclose(s, 1.0, abs_tol=1e-7):
            break
        diff = 1.0 - s
        if diff > 0:
            free = [i for i in range(n) if w[i] < maxs[i] - 1e-9]
            if not free:
                break
            add = diff / len(free)
            for i in free:
                w[i] = min(maxs[i], w[i] + add)
        else:
            free = [i for i in range(n) if w[i] > mins[i] + 1e-9]
            if not free:
                break
            sub = (-diff) / len(free)
            for i in free:
                w[i] = max(mins[i], w[i] - sub)
    tot = sum(w) or 1.0
    return [round(x / tot, 6) for x in w]


def alloc_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    if facts.get("total_budget_cny") is None:
        return {
            "status": "NEEDS_INPUT",
            "missing_inputs": [
                MissingInputItem(
                    field="total_budget_cny",
                    reason="缺少待分配的总预算/总资源规模",
                    acquisition_hint="请从预算台账或口径指标填入可分配总额",
                    owner_role="预算负责人",
                )
            ],
        }
    if float(facts["total_budget_cny"]) <= 0:
        return {"status": "REFUSED", "reason": "待分配总预算必须大于 0。"}
    return {"status": "OK"}


def alloc_eval_action(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    total = float(facts["total_budget_cny"])
    buckets = _extract_buckets(facts)
    roi_shock = float(assumptions.get("roi_env_shock_pct", 0.0))
    cost_overrun = float(assumptions.get("execution_cost_overrun_pct", 0.0))
    shares = action_params.get("shares")
    if not isinstance(shares, list) or len(shares) != len(buckets):
        tilt = float(action_params.get("top_bucket_share", 1.0 / len(buckets)))
        rem = max(0.0, 1.0 - tilt) / max(1, len(buckets) - 1)
        shares = [tilt] + [rem] * (len(buckets) - 1)
    shares_f = [max(0.0, float(s)) for s in shares]
    s_sum = sum(shares_f) or 1.0
    shares_f = [s / s_sum for s in shares_f]

    total_return = 0.0
    weighted_vol = 0.0
    for b, sh in zip(buckets, shares_f):
        alloc = total * sh
        ref = max(1.0, float(b["ref_alloc"]))
        alpha = float(b["elasticity"])
        eff_roi = max(0.05, float(b["base_roi"]) * (1.0 + roi_shock))
        ret = eff_roi * ref * ((max(1e-6, alloc) / ref) ** alpha) if alloc > 0 else 0.0
        total_return += ret
        weighted_vol += sh * float(b["vol"])

    effective_spend = total * (1.0 + cost_overrun)
    net_return = total_return - effective_spend
    blended_roi = total_return / max(1.0, effective_spend)
    max_share = max(shares_f) if shares_f else 0.0
    return {
        "projected_metrics": {
            "expected_return_cny": round(total_return, 2),
            "net_value_cny": round(net_return, 2),
            "blended_roi": round(blended_roi, 4),
            "max_bucket_share": round(max_share, 4),
            "portfolio_volatility": round(weighted_vol, 4),
        },
        "resource_claims": [
            ResourceClaim(
                resource_key="universal_budget_pool_cny",
                quantity=round(effective_spend, 2),
                unit="元",
                available_capacity=total,
                description=f"本期可分配资源池总预算 {total:,.0f} 元",
            )
        ],
    }


def alloc_eval_vec(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    shock_arrays: dict[str, Any],
) -> dict[str, Any]:
    import numpy as np

    total = float(facts["total_budget_cny"])
    buckets = _extract_buckets(facts)
    n = 0
    for arr in shock_arrays.values():
        if hasattr(arr, "shape"):
            n = int(arr.shape[0])
            break
    if n <= 0:
        return {}

    roi_shock = np.asarray(shock_arrays.get("roi_env_shock_pct", np.full(n, float(assumptions.get("roi_env_shock_pct", 0.0)))), dtype=np.float64)
    cost_overrun = np.asarray(shock_arrays.get("execution_cost_overrun_pct", np.full(n, float(assumptions.get("execution_cost_overrun_pct", 0.0)))), dtype=np.float64)
    shares = action_params.get("shares")
    if not isinstance(shares, list) or len(shares) != len(buckets):
        tilt = float(action_params.get("top_bucket_share", 1.0 / len(buckets)))
        rem = max(0.0, 1.0 - tilt) / max(1, len(buckets) - 1)
        shares = [tilt] + [rem] * (len(buckets) - 1)
    shares_f = [max(0.0, float(s)) for s in shares]
    s_sum = sum(shares_f) or 1.0
    shares_f = [s / s_sum for s in shares_f]

    total_return = np.zeros(n, dtype=np.float64)
    weighted_vol = 0.0
    for b, sh in zip(buckets, shares_f):
        alloc = total * sh
        ref = max(1.0, float(b["ref_alloc"]))
        alpha = float(b["elasticity"])
        vol_scale = float(b["vol"]) / 0.12
        eff_roi = np.maximum(0.05, float(b["base_roi"]) * (1.0 + roi_shock * vol_scale))
        if alloc > 0:
            total_return += eff_roi * ref * ((alloc / ref) ** alpha)
        weighted_vol += sh * float(b["vol"])

    effective_spend = total * (1.0 + cost_overrun)
    net_return = total_return - effective_spend
    blended_roi = total_return / np.maximum(1.0, effective_spend)
    return {
        "expected_return_cny": total_return,
        "net_value_cny": net_return,
        "blended_roi": blended_roi,
        "max_bucket_share": np.full(n, max(shares_f) if shares_f else 0.0, dtype=np.float64),
        "portfolio_volatility": np.full(n, weighted_vol, dtype=np.float64),
    }


def alloc_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    total = float(facts["total_budget_cny"])
    buckets = _extract_buckets(facts)
    max_cap = float(policy.get("max_single_bucket_share", 0.55))
    mins = [float(b["min_share"]) for b in buckets]
    maxs = [min(float(b["max_share"]), max_cap) for b in buckets]

    def _alloc_for_lambda(lam: float) -> list[float]:
        xs: list[float] = []
        for idx, b in enumerate(buckets):
            r_i = float(b["base_roi"])
            a_i = float(b["elasticity"])
            ref_i = float(b["ref_alloc"])
            lo_x = total * mins[idx]
            hi_x = total * maxs[idx]
            x_raw = ref_i * ((max(1e-9, r_i * a_i) / max(1e-12, lam)) ** (1.0 / max(0.05, 1.0 - a_i)))
            xs.append(max(lo_x, min(hi_x, x_raw)))
        return xs

    lam_lo, lam_hi = 1e-6, 1e6
    for _ in range(50):
        lam_mid = math.sqrt(lam_lo * lam_hi)
        if sum(_alloc_for_lambda(lam_mid)) > total:
            lam_lo = lam_mid
        else:
            lam_hi = lam_mid
    xs_opt = _alloc_for_lambda(math.sqrt(lam_lo * lam_hi))
    tot_opt = sum(xs_opt) or total
    opt_shares = [round(x / tot_opt, 6) for x in xs_opt]

    best_idx = max(range(len(buckets)), key=lambda i: float(buckets[i]["base_roi"]))
    aggr_shares = [0.75 if i == best_idx else 0.25 / max(1, len(buckets) - 1) for i in range(len(buckets))]

    inv_vol = [1.0 / max(0.02, float(b["vol"])) for b in buckets]
    s_iv = sum(inv_vol) or 1.0
    safe_shares = _normalize_shares([x / s_iv for x in inv_vol], mins, maxs)
    eq_shares = [round(1.0 / len(buckets), 6) for _ in buckets]

    def _fmt_mix(shs: list[float]) -> str:
        return " / ".join(f"{b['name']} {s * 100:.0f}%" for b, s in zip(buckets, shs))

    m_aggr = alloc_eval_action({"shares": aggr_shares, "top_bucket_share": max(aggr_shares)}, facts, policy, assumptions)["projected_metrics"]
    m_opt = alloc_eval_action({"shares": opt_shares, "top_bucket_share": max(opt_shares)}, facts, policy, assumptions)["projected_metrics"]
    m_safe = alloc_eval_action({"shares": safe_shares, "top_bucket_share": max(safe_shares)}, facts, policy, assumptions)["projected_metrics"]
    m_base = alloc_eval_action({"shares": eq_shares, "top_bucket_share": max(eq_shares)}, facts, policy, assumptions)["projected_metrics"]

    opt1 = DecisionOption(
        option_id="OPT-1",
        summary=f"单点重仓高 ROI 方向（{_fmt_mix(aggr_shares)}）",
        feasible=True,
        projected_metrics=m_aggr,
        trade_offs=["聚焦最高回报方向，但边际收益快速递减且突破单一集中度护栏"],
        action_params={"shares": aggr_shares, "top_bucket_share": round(max(aggr_shares), 4)},
    )
    opt2 = DecisionOption(
        option_id="OPT-2",
        summary=f"边际收益最优均衡配置（{_fmt_mix(opt_shares)}）",
        feasible=True,
        projected_metrics=m_opt,
        trade_offs=["在单一方向份额上限与最低保底约束内最大化总回报与综合 ROI"],
        action_params={"shares": opt_shares, "top_bucket_share": round(max(opt_shares), 4)},
        resource_claims=[
            ResourceClaim(
                resource_key="universal_budget_pool_cny",
                quantity=total,
                unit="元",
                available_capacity=total,
                description=f"预算池分配总额 {total:,.0f} 元",
            )
        ],
    )
    opt3 = DecisionOption(
        option_id="OPT-3",
        summary=f"低波动风险平价配置（{_fmt_mix(safe_shares)}）",
        feasible=True,
        projected_metrics=m_safe,
        trade_offs=["按波动率倒数加权，极端下行尾部风险最低，但预期总产出略低于最优增长方案"],
        action_params={"shares": safe_shares, "top_bucket_share": round(max(safe_shares), 4)},
    )
    opt4 = DecisionOption(
        option_id="OPT-4",
        summary=f"各方向等权均分（{_fmt_mix(eq_shares)}，基线方案）",
        is_baseline=True,
        feasible=True,
        projected_metrics=m_base,
        trade_offs=["管理协调成本最低，但未充分利用各方向回报弹性差异"],
        action_params={"shares": eq_shares, "top_bucket_share": round(max(eq_shares), 4)},
    )

    return {
        "options": [opt1, opt2, opt3, opt4],
        "assumptions": [
            AssumptionItem(key="roi_env_shock_pct", label="大盘 ROI / 转化环境波动", value=float(assumptions.get("roi_env_shock_pct", 0.0)), editable=True, range=[-0.4, 0.4], causal_grade="explicit_assumption"),
            AssumptionItem(key="execution_cost_overrun_pct", label="预算执行超支率", value=float(assumptions.get("execution_cost_overrun_pct", 0.0)), editable=True, range=[-0.1, 0.3], causal_grade="explicit_assumption"),
        ],
        "evidence_refs": [
            EvidenceRef(
                claim=f"基于总预算 {total:,.0f} 元与 {len(buckets)} 个方向边际收益递减曲线求得最优组合回报 {m_opt['expected_return_cny']:,.0f} 元（ROI {m_opt['blended_roi']:.2f}x）",
                source="solver://universal-resource-allocation",
                snapshot_time=as_of,
                formula_or_query="SUM(base_roi_i * ref_i * (alloc_i / ref_i)^alpha_i) s.t. sum(share_i)=1, share_i<=max_cap",
                causal_grade="deterministic_formula",
            )
        ],
        "rollback_or_followup": "投放或资源分配生效后 T+14d 复核各方向真实边际 ROI 偏差，动态重平衡配额。",
    }
