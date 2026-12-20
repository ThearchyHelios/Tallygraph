"""13l. `decision.universal` — 跨行业通用确定性决策求解器（问题驱动 / 数据驱动通用内核）。

打破「仅限制造业/供应链模板」的局限，提供两套跨行业（SaaS、互联网运营、零售、金融、人力、研发、项目投资等通用）
确定性求解器，全部支持安全 AST 公式求值与十万级 NumPy 向量化情景仿真：
1. `universal-scenario-decision@1.0.0`：通用多目标情景权衡求解器（支持自定义任意方案、确定性公式、硬约束与概率分布）；
2. `universal-resource-allocation@1.0.0`：跨行业通用预算与资源分配优化求解器（边际收益递减曲线 + 份额/预算硬约束 + 波动压测）。
"""
from __future__ import annotations

import math
from typing import Any, Mapping

from agentlab_harness.decision.constraints import (
    ConstraintSyntaxError,
    evaluate_expression,
    evaluate_vectorized_expression,
    validate_expression_ast,
)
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


# ---------------------------------------------------------------------------
# 通用求解器 #1：universal-scenario-decision@1.0.0
# ---------------------------------------------------------------------------

_DEFAULT_UNIVERSAL_FORMULAS: dict[str, str] = {
    "net_value_cny": "base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock)) - base_cost * (1 + cost_delta_pct * (1 + cost_shock)) - investment_cny",
    "roi_ratio": "(base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock)) - base_cost * (1 + cost_delta_pct * (1 + cost_shock)) - investment_cny - (base_revenue - base_cost)) / max(1, investment_cny)",
    "margin_rate": "(base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock)) - base_cost * (1 + cost_delta_pct * (1 + cost_shock)) - investment_cny) / max(1, base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock)))",
    "cash_outflow_cny": "investment_cny",
}


def _default_options_from_facts(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """当调用方未显式传入 `options_spec` 时，基于通用业务基准事实自动生成 3 个标准对比方案（积极 / 稳健 / 基线）。"""
    inv = float(facts.get("investment_cny", 150000.0))
    uplift = float(facts.get("expected_uplift_pct", 0.14))
    churn = float(facts.get("churn_risk_pct", 0.03))
    cost_d = float(facts.get("cost_delta_pct", 0.04))
    return [
        {
            "option_id": "OPT-1",
            "summary": f"全面推进方案（投入 {inv:,.0f} 元，目标增量 +{uplift * 100:.1f}%）",
            "is_baseline": False,
            "params": {
                "investment_cny": inv,
                "uplift_pct": uplift,
                "churn_risk": churn,
                "cost_delta_pct": cost_d,
            },
            "trade_offs": ["收益上限最高，但一次性资本/执行投入与波动敞口最大"],
        },
        {
            "option_id": "OPT-2",
            "summary": f"分阶段灰度推进（首期投入 {inv * 0.55:,.0f} 元，风险减半验证）",
            "is_baseline": False,
            "params": {
                "investment_cny": round(inv * 0.55, 2),
                "uplift_pct": round(uplift * 0.68, 4),
                "churn_risk": round(churn * 0.45, 4),
                "cost_delta_pct": round(cost_d * 0.5, 4),
            },
            "trade_offs": ["投入可控、回撤风险显著收敛，但短期规模增速略低于全量投入"],
        },
        {
            "option_id": "OPT-3",
            "summary": "维持现状不新增投入（基线方案）",
            "is_baseline": True,
            "params": {
                "investment_cny": 0.0,
                "uplift_pct": 0.0,
                "churn_risk": 0.0,
                "cost_delta_pct": 0.0,
            },
            "trade_offs": ["零新增资本消耗与执行风险，但错失潜在增长与效率改善窗口"],
        },
    ]


def _extract_universal_options(facts: dict[str, Any]) -> list[dict[str, Any]]:
    raw = facts.get("options_spec")
    if isinstance(raw, list) and len(raw) >= 2:
        cleaned: list[dict[str, Any]] = []
        for idx, item in enumerate(raw[:8], start=1):
            if not isinstance(item, Mapping):
                continue
            oid = str(item.get("option_id") or f"OPT-{idx}").strip()
            summary = str(item.get("summary") or f"候选方案 {oid}").strip()
            params = dict(item.get("params") or {})
            formulas = dict(item.get("formulas") or {})
            cleaned.append(
                {
                    "option_id": oid,
                    "summary": summary,
                    "is_baseline": bool(item.get("is_baseline", False)),
                    "params": params,
                    "formulas": formulas,
                    "trade_offs": [str(x) for x in (item.get("trade_offs") or []) if str(x).strip()],
                    "action_plan": list(item.get("action_plan") or []),
                    "resource_claims": list(item.get("resource_claims") or []),
                }
            )
        if len(cleaned) >= 2:
            if not any(o["is_baseline"] for o in cleaned):
                cleaned[-1]["is_baseline"] = True
            return cleaned
    return _default_options_from_facts(facts)


def _universal_formulas_for(opt_spec: Mapping[str, Any], facts: Mapping[str, Any]) -> dict[str, str]:
    custom_global = facts.get("metric_formulas")
    base = dict(_DEFAULT_UNIVERSAL_FORMULAS)
    if isinstance(custom_global, Mapping) and custom_global:
        base = {str(k): str(v) for k, v in custom_global.items() if str(k).strip() and str(v).strip()}
    per_opt = opt_spec.get("formulas")
    if isinstance(per_opt, Mapping) and per_opt:
        for k, v in per_opt.items():
            if str(k).strip() and str(v).strip():
                base[str(k)] = str(v)
    return base


def _universal_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
    raw_opts = facts.get("options_spec")
    if isinstance(raw_opts, list) and raw_opts:
        if len(raw_opts) < 2:
            return EligibilityResult(
                eligible=False,
                status="REFUSED",
                refusal_reason="通用决策模型至少需要 2 个候选方案（含 1 个基线对照方案），禁止单向拍脑袋建议。",
            )
        # 静态校验全部自定义公式 AST 安全性
        global_f = facts.get("metric_formulas") if isinstance(facts.get("metric_formulas"), Mapping) else {}
        for f_expr in global_f.values():
            try:
                validate_expression_ast(str(f_expr))
            except ConstraintSyntaxError as exc:
                return EligibilityResult(eligible=False, status="REFUSED", refusal_reason=f"指标公式不安全或语法错误：{exc}")
        for item in raw_opts:
            if isinstance(item, Mapping) and isinstance(item.get("formulas"), Mapping):
                for f_expr in item["formulas"].values():
                    try:
                        validate_expression_ast(str(f_expr))
                    except ConstraintSyntaxError as exc:
                        return EligibilityResult(eligible=False, status="REFUSED", refusal_reason=f"方案指标公式非法：{exc}")
        return EligibilityResult(eligible=True, status="OK")

    required = [
        ("base_revenue", "缺少基准收入/产出规模", "请从受管口径或数据源表拉取基准营收/业务量"),
        ("base_cost", "缺少基准成本规模", "请从财务口径或数据表拉取基准成本"),
    ]
    missing = [
        MissingInputItem(field=k, reason=r, acquisition_hint=h, owner_role="业务负责人")
        for k, r, h in required
        if facts.get(k) is None
    ]
    if missing:
        return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)
    if float(facts["base_revenue"]) <= 0 or float(facts["base_cost"]) < 0:
        return EligibilityResult(eligible=False, status="REFUSED", refusal_reason="基准收入必须大于 0 且基准成本不可为负。")
    return EligibilityResult(eligible=True, status="OK")


def _build_scalar_env(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    env: dict[str, Any] = {
        "demand_shock": 0.0,
        "cost_shock": 0.0,
        "risk_shock": 0.0,
    }
    for src in (facts, policy, assumptions, action_params):
        for k, v in src.items():
            if isinstance(v, (int, float, bool)) and not isinstance(v, bool):
                env[str(k)] = float(v)
            elif isinstance(v, bool):
                env[str(k)] = 1.0 if v else 0.0
    for k, v in policy.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            env[f"policy_{k}"] = float(v)
    return env


def _universal_eval_action(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
) -> dict[str, Any]:
    formulas = action_params.get("_formulas")
    if not isinstance(formulas, Mapping) or not formulas:
        formulas = _universal_formulas_for({}, facts)
    clean_params = {k: v for k, v in action_params.items() if not str(k).startswith("_")}
    env = _build_scalar_env(clean_params, facts, policy, assumptions)
    metrics: dict[str, float] = {}
    for mk, expr in formulas.items():
        try:
            val = float(evaluate_expression(str(expr), env))
            if math.isfinite(val):
                metrics[str(mk)] = round(val, 4)
                env[str(mk)] = val
        except (KeyError, ConstraintSyntaxError, TypeError, ValueError, OverflowError):
            metrics[str(mk)] = 0.0
    return {"projected_metrics": metrics, "resource_claims": []}


def _universal_eval_vec(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    shock_arrays: dict[str, Any],
) -> dict[str, Any]:
    import numpy as np

    n = 0
    for arr in shock_arrays.values():
        if hasattr(arr, "shape") and len(arr.shape) >= 1:
            n = int(arr.shape[0])
            break
    if n <= 0:
        return {}

    formulas = action_params.get("_formulas")
    if not isinstance(formulas, Mapping) or not formulas:
        formulas = _universal_formulas_for({}, facts)
    clean_params = {k: v for k, v in action_params.items() if not str(k).startswith("_")}
    env: dict[str, Any] = _build_scalar_env(clean_params, facts, policy, assumptions)
    for sk, sarr in shock_arrays.items():
        env[str(sk)] = np.asarray(sarr, dtype=np.float64)

    out: dict[str, Any] = {}
    for mk, expr in formulas.items():
        try:
            arr = evaluate_vectorized_expression(str(expr), env, n)
            arr_f = np.asarray(arr, dtype=np.float64)
            out[str(mk)] = arr_f
            env[str(mk)] = arr_f
        except (KeyError, ConstraintSyntaxError, TypeError, ValueError, OverflowError):
            out[str(mk)] = np.zeros(n, dtype=np.float64)
    return out


def _universal_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    opt_specs = _extract_universal_options(facts)
    options: list[DecisionOption] = []

    for ospec in opt_specs:
        formulas = _universal_formulas_for(ospec, facts)
        act_params = {**dict(ospec.get("params") or {}), "_formulas": formulas}
        eval_res = _universal_eval_action(act_params, facts, policy, assumptions)
        metrics = dict(eval_res["projected_metrics"])
        steps = [
            ActionStep.model_validate(s) if isinstance(s, Mapping) else s
            for s in (ospec.get("action_plan") or [])
        ]
        claims = [
            ResourceClaim.model_validate(c) if isinstance(c, Mapping) else c
            for c in (ospec.get("resource_claims") or [])
        ]
        options.append(
            DecisionOption(
                option_id=str(ospec["option_id"]),
                summary=str(ospec["summary"]),
                is_baseline=bool(ospec.get("is_baseline", False)),
                feasible=True,
                projected_metrics=metrics,
                trade_offs=list(ospec.get("trade_offs") or ["确定性情景模型核算输出，请结合十万级分布与尾部风险综合权衡"]),
                action_params=act_params,
                action_plan=steps,
                resource_claims=claims,
            )
        )

    assumptions_list: list[AssumptionItem] = []
    custom_assumptions = facts.get("assumptions_spec")
    if isinstance(custom_assumptions, list) and custom_assumptions:
        for item in custom_assumptions[:8]:
            if not isinstance(item, Mapping) or not item.get("key"):
                continue
            akey = str(item["key"]).strip()
            aval = float(assumptions.get(akey, item.get("value", 0.0)))
            raw_range = item.get("range")
            rng = (
                [float(raw_range[0]), float(raw_range[1])]
                if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2
                else [round(aval - max(0.2, abs(aval) * 0.5), 4), round(aval + max(0.2, abs(aval) * 0.5), 4)]
            )
            assumptions_list.append(
                AssumptionItem(
                    key=akey,
                    label=str(item.get("label") or akey),
                    value=aval,
                    unit=str(item.get("unit") or ""),
                    editable=bool(item.get("editable", True)),
                    range=rng,
                    causal_grade="explicit_assumption",
                    note=str(item.get("note") or ""),
                )
            )
    if not assumptions_list:
        assumptions_list = [
            AssumptionItem(
                key="demand_shock",
                label="需求/客流环境扰动系数",
                value=float(assumptions.get("demand_shock", 0.0)),
                editable=True,
                range=[-0.4, 0.4],
                causal_grade="explicit_assumption",
                note="用于评估实际需求、客流或转化偏离预期时的抗冲击能力",
            ),
            AssumptionItem(
                key="cost_shock",
                label="成本/投入超支扰动系数",
                value=float(assumptions.get("cost_shock", 0.0)),
                editable=True,
                range=[-0.2, 0.5],
                causal_grade="explicit_assumption",
                note="衡量执行成本、活动预算或资源费率超支的影响",
            ),
            AssumptionItem(
                key="risk_shock",
                label="波动/风险放大扰动系数",
                value=float(assumptions.get("risk_shock", 0.0)),
                editable=True,
                range=[-0.3, 0.8],
                causal_grade="explicit_assumption",
                note="衡量客群流失、履约违约或天气/外部波动抬升的影响",
            ),
        ]
    # 若自定义情景带入了额外数值假设，也自动暴露为可调滑块
    known_keys = {a.key for a in assumptions_list}
    for ak, av in assumptions.items():
        if ak not in known_keys and isinstance(av, (int, float)) and not isinstance(av, bool):
            span = max(0.2, abs(float(av)) * 0.5)
            assumptions_list.append(
                AssumptionItem(
                    key=str(ak),
                    label=str(ak),
                    value=float(av),
                    editable=True,
                    range=[round(float(av) - span, 4), round(float(av) + span, 4)],
                    causal_grade="explicit_assumption",
                )
            )

    custom_ui_schema: dict[str, Any] | None = None
    raw_ui_metrics = facts.get("ui_metrics_spec")
    if isinstance(raw_ui_metrics, list) and raw_ui_metrics:
        cleaned_metrics: list[dict[str, Any]] = []
        for item in raw_ui_metrics[:6]:
            if not isinstance(item, Mapping) or not item.get("key"):
                continue
            cleaned_metrics.append(
                {
                    "key": str(item["key"]).strip(),
                    "label": str(item.get("label") or item["key"]).strip(),
                    "format": str(item.get("format") or "number").strip(),
                    **({"unit": str(item["unit"]).strip()} if str(item.get("unit") or "").strip() else {}),
                    **({"direction": str(item["direction"]).strip()} if item.get("direction") in ("maximize", "minimize") else {}),
                }
            )
        if cleaned_metrics:
            custom_ui_schema = {"primary_metrics": cleaned_metrics}

    g_status = str(facts.get("_grounding_status") or "").strip()
    if g_status:
        custom_ui_schema = {**(custom_ui_schema or {}), "grounding_status": g_status}
    unverified_keys = facts.get("_unverified_fact_keys")
    if isinstance(unverified_keys, list) and unverified_keys:
        custom_ui_schema = {**(custom_ui_schema or {}), "unverified_fact_keys": [str(x) for x in unverified_keys]}

    formula_summary = "; ".join(
        f"{k}={v}" for k, v in list(_universal_formulas_for(opt_specs[0], facts).items())[:4]
    )
    evidence_refs = [
        EvidenceRef(
            claim=f"跨行业通用确定性情景求解器基于 {len(options)} 个对比方案完成 AST 公式核算",
            source="solver://universal-scenario-decision",
            snapshot_time=as_of,
            formula_or_query=formula_summary,
            causal_grade="deterministic_formula",
        )
    ]
    out_payload: dict[str, Any] = {
        "options": options,
        "assumptions": assumptions_list,
        "evidence_refs": evidence_refs,
        "rollback_or_followup": str(
            facts.get("rollback_or_followup")
            or "执行后请持续追踪核心目标指标的真实偏差（Decision Drift），并在必要时通过补偿动作或策略回放校准假设分布。"
        ),
    }
    if custom_ui_schema:
        out_payload["ui_schema"] = custom_ui_schema
    if str(facts.get("approver_role") or "").strip():
        out_payload["required_approver_role"] = str(facts["approver_role"]).strip()
    return out_payload


def build_universal_scenario_method() -> DecisionMethodSpec:
    return DecisionMethodSpec(
        method_id="universal-scenario-decision@1.0.0",
        version="1.0.0",
        decision_domain="general.scenario_decision",
        title="跨行业通用多目标情景决策求解器",
        description="适用于任意行业（SaaS、运营、零售、金融、人力、研发、资本开支等）：支持自定义候选方案、确定性公式、硬约束与十万级向量化蒙特卡洛风险分布仿真。",
        execution_engine="deterministic_vectorized_ast_solver",
        policy_version="pol_universal_scenario_v1",
        default_autonomy="L2",
        freshness_ttl_seconds=1800,
        ttl_seconds=28800,
        required_approver_role="业务负责人与财务分析联合审批",
        required_facts=(),
        default_objectives=[
            ObjectiveSpec(name="net_value_cny", direction="maximize", weight=0.65),
            ObjectiveSpec(name="margin_rate", direction="maximize", weight=0.35),
        ],
        default_hard_constraints=[
            "margin_rate >= policy_min_margin_rate",
            "cash_outflow_cny <= policy_max_investment_cny",
        ],
        default_policy={"min_margin_rate": 0.12, "max_investment_cny": 500000.0},
        default_assumptions={"demand_shock": 0.0, "cost_shock": 0.0, "risk_shock": 0.0},
        l3_guardrails=["cash_outflow_cny <= 100000", "margin_rate >= 0.20"],
        tunable_params=[
            TunableParamSpec(name="investment_cny", label="行动投入金额", min_value=0.0, max_value=600000.0, step=10000.0, unit="元", target="action"),
            TunableParamSpec(name="uplift_pct", label="预期业务增幅", min_value=-0.10, max_value=0.60, step=0.02, unit="比例", target="action"),
            TunableParamSpec(name="demand_shock", label="需求/收入环境扰动", min_value=-0.35, max_value=0.35, step=0.05, unit="比例", target="assumption"),
            TunableParamSpec(name="cost_shock", label="成本超支扰动", min_value=-0.15, max_value=0.45, step=0.05, unit="比例", target="assumption"),
        ],
        stress_distributions=[
            StressDistributionSpec(variable="demand_shock", label="需求/收入不确定性", kind="normal", mean=0.0, std=0.12, low=-0.45, high=0.45, apply_mode="absolute"),
            StressDistributionSpec(variable="cost_shock", label="成本/投入波动", kind="triangular", mean=0.05, std=0.08, low=-0.10, mode=0.02, high=0.30, apply_mode="absolute"),
            StressDistributionSpec(variable="risk_shock", label="风险/流失波动", kind="normal", mean=0.0, std=0.18, low=-0.40, high=0.80, apply_mode="absolute"),
        ],
        fact_schema=[
            {"key": "base_revenue", "label": "基准周期收入/产出", "type": "number", "unit": "元", "required": True, "default": 2000000, "min": 1, "step": 50000, "source_hint": "任意受管营收/业务口径或数据表"},
            {"key": "base_cost", "label": "基准周期成本", "type": "number", "unit": "元", "required": True, "default": 1350000, "min": 0, "step": 50000, "source_hint": "财务/业务成本口径"},
            {"key": "investment_cny", "label": "计划新增投入", "type": "number", "unit": "元", "required": False, "default": 180000, "min": 0, "step": 10000, "source_hint": "项目预算/营销/扩编投入"},
            {"key": "expected_uplift_pct", "label": "目标收入/产出提升率", "type": "number", "unit": "比例", "required": False, "default": 0.16, "min": -0.5, "max": 2.0, "step": 0.01, "source_hint": "历史实验或行业基准"},
            {"key": "churn_risk_pct", "label": "潜在流失/违约损耗率", "type": "number", "unit": "比例", "required": False, "default": 0.03, "min": 0.0, "max": 0.5, "step": 0.01, "source_hint": "历史留存/违约统计"},
            {"key": "cost_delta_pct", "label": "配套变动成本增幅", "type": "number", "unit": "比例", "required": False, "default": 0.04, "min": -0.3, "max": 1.0, "step": 0.01, "source_hint": "变动成本弹性"},
        ],
        policy_schema=[
            {"key": "min_margin_rate", "label": "最低净利率红线", "type": "percent", "unit": "%", "default": 0.12, "min": 0.0, "max": 0.8, "step": 0.02, "hint": "低于该净利率的方案将被一票否决"},
            {"key": "max_investment_cny", "label": "单次行动预算上限", "type": "number", "unit": "元", "default": 500000, "min": 0, "step": 25000, "hint": "超过预算上限的方案不可推荐"},
        ],
        ui_schema={
            "category": "general",
            "primary_metrics": [
                {"key": "net_value_cny", "label": "预计净价值/净利", "format": "currency_cny", "direction": "maximize"},
                {"key": "margin_rate", "label": "净利率", "format": "percent", "direction": "maximize"},
                {"key": "roi_ratio", "label": "边际 ROI", "format": "number", "direction": "maximize"},
                {"key": "cash_outflow_cny", "label": "投入预算", "format": "currency_cny", "direction": "minimize"},
            ],
            "default_modes_by_role": {"planner": "workbench", "sales_vp": "approval", "finance": "audit"},
        },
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
        eligibility_fn=_universal_check_eligibility,
        solve_fn=_universal_solve,
        forward_model_fn=_universal_eval_action,
        vectorized_model_fn=_universal_eval_vec,
    )


# ---------------------------------------------------------------------------
# 通用求解器 #2：universal-resource-allocation@1.0.0（跨行业预算/渠道/人力/算力分配）
# ---------------------------------------------------------------------------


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
    """投影分配权重至合法单纯形 [min_i, max_i] 且 sum = 1。"""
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


def _alloc_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> EligibilityResult:
    if facts.get("total_budget_cny") is None:
        return EligibilityResult(
            eligible=False,
            status="NEEDS_INPUT",
            missing_inputs=[
                MissingInputItem(
                    field="total_budget_cny",
                    reason="缺少待分配的总预算/总资源规模",
                    acquisition_hint="请从预算台账或口径指标填入可分配总额",
                    owner_role="预算负责人",
                )
            ],
        )
    if float(facts["total_budget_cny"]) <= 0:
        return EligibilityResult(eligible=False, status="REFUSED", refusal_reason="待分配总预算必须大于 0。")
    return EligibilityResult(eligible=True, status="OK")


def _alloc_eval_action(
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
        # 边际收益递减凹函数：在 ref 处平均 ROI = eff_roi，扩大投入时呈幂律递减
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


def _alloc_eval_vec(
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

    # 按各桶自身波动率叠加环境公共冲击，体现组合分散化降噪效应
    total_return = np.zeros(n, dtype=np.float64)
    weighted_vol = 0.0
    for idx, (b, sh) in enumerate(zip(buckets, shares_f)):
        alloc = total * sh
        ref = max(1.0, float(b["ref_alloc"]))
        alpha = float(b["elasticity"])
        vol_scale = float(b["vol"]) / 0.12
        # 不同方向带有差异化贝塔暴露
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


def _alloc_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    total = float(facts["total_budget_cny"])
    buckets = _extract_buckets(facts)
    max_cap = float(policy.get("max_single_bucket_share", 0.55))
    mins = [float(b["min_share"]) for b in buckets]
    maxs = [min(float(b["max_share"]), max_cap) for b in buckets]

    # 精确 KKT 拉格朗日乘子二分求解凹最大化：max sum r_i * R_i * (x_i/R_i)^alpha_i s.t. sum x_i = total, min_i <= x_i/total <= max_i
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

    # 激进集中方案（可能突破单一集中度红线）
    best_idx = max(range(len(buckets)), key=lambda i: float(buckets[i]["base_roi"]))
    aggr_shares = [0.75 if i == best_idx else 0.25 / max(1, len(buckets) - 1) for i in range(len(buckets))]

    # 风险均衡方案（按 1/vol 加权）
    inv_vol = [1.0 / max(0.02, float(b["vol"])) for b in buckets]
    s_iv = sum(inv_vol) or 1.0
    safe_shares = _normalize_shares([x / s_iv for x in inv_vol], mins, maxs)

    # 等权基线方案
    eq_shares = [round(1.0 / len(buckets), 6) for _ in buckets]

    def _fmt_mix(shs: list[float]) -> str:
        return " / ".join(f"{b['name']} {s * 100:.0f}%" for b, s in zip(buckets, shs))

    m_aggr = _alloc_eval_action({"shares": aggr_shares, "top_bucket_share": max(aggr_shares)}, facts, policy, assumptions)["projected_metrics"]
    m_opt = _alloc_eval_action({"shares": opt_shares, "top_bucket_share": max(opt_shares)}, facts, policy, assumptions)["projected_metrics"]
    m_safe = _alloc_eval_action({"shares": safe_shares, "top_bucket_share": max(safe_shares)}, facts, policy, assumptions)["projected_metrics"]
    m_base = _alloc_eval_action({"shares": eq_shares, "top_bucket_share": max(eq_shares)}, facts, policy, assumptions)["projected_metrics"]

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


def build_universal_resource_allocation_method() -> DecisionMethodSpec:
    return DecisionMethodSpec(
        method_id="universal-resource-allocation@1.0.0",
        version="1.0.0",
        decision_domain="general.resource_allocation",
        title="跨行业通用预算与资源分配优化",
        description="适用于营销投放预算、研发人力排班、渠道货盘、算力配额等任意多方向资源分配：基于边际收益递减模型对比最优配置、风险平价与等权基线，支持十万级波动仿真。",
        execution_engine="deterministic_concave_optimizer",
        policy_version="pol_universal_alloc_v1",
        default_autonomy="L2",
        freshness_ttl_seconds=3600,
        ttl_seconds=28800,
        required_approver_role="业务总监与财务预算委员会审批",
        required_facts=("total_budget_cny",),
        default_objectives=[
            ObjectiveSpec(name="net_value_cny", direction="maximize", weight=0.82),
            ObjectiveSpec(name="portfolio_volatility", direction="minimize", weight=0.18),
        ],
        default_hard_constraints=[
            "max_bucket_share <= policy_max_single_bucket_share",
            "blended_roi >= policy_min_blended_roi",
        ],
        default_policy={"max_single_bucket_share": 0.55, "min_blended_roi": 1.5},
        default_assumptions={"roi_env_shock_pct": 0.0, "execution_cost_overrun_pct": 0.0},
        l3_guardrails=["max_bucket_share <= 0.55", "blended_roi >= 2.0"],
        tunable_params=[
            TunableParamSpec(name="top_bucket_share", label="主方向分配占比", min_value=0.15, max_value=0.80, step=0.05, unit="比例", target="action"),
            TunableParamSpec(name="roi_env_shock_pct", label="大盘 ROI 波动", min_value=-0.40, max_value=0.35, step=0.05, unit="比例", target="assumption"),
        ],
        stress_distributions=[
            StressDistributionSpec(variable="roi_env_shock_pct", label="市场/大盘回报率波动", kind="normal", mean=0.0, std=0.14, low=-0.45, high=0.45, apply_mode="absolute"),
            StressDistributionSpec(variable="execution_cost_overrun_pct", label="执行成本超支波动", kind="triangular", mean=0.03, std=0.06, low=-0.05, mode=0.01, high=0.20, apply_mode="absolute"),
        ],
        fact_schema=[
            {"key": "total_budget_cny", "label": "待分配总预算/资源额", "type": "number", "unit": "元", "required": True, "default": 1000000, "min": 1000, "step": 50000},
            {"key": "bucket_a_name", "label": "方向 A 名称", "type": "string", "unit": "", "required": False, "default": "核心搜索与内容增长"},
            {"key": "bucket_a_roi", "label": "方向 A 基准 ROI", "type": "number", "unit": "倍", "required": False, "default": 3.2, "min": 0.1, "step": 0.1},
            {"key": "bucket_b_name", "label": "方向 B 名称", "type": "string", "unit": "", "required": False, "default": "老客留存与复购运营"},
            {"key": "bucket_b_roi", "label": "方向 B 基准 ROI", "type": "number", "unit": "倍", "required": False, "default": 2.6, "min": 0.1, "step": 0.1},
            {"key": "bucket_c_name", "label": "方向 C 名称", "type": "string", "unit": "", "required": False, "default": "新渠道探索与孵化"},
            {"key": "bucket_c_roi", "label": "方向 C 基准 ROI", "type": "number", "unit": "倍", "required": False, "default": 2.1, "min": 0.1, "step": 0.1},
        ],
        policy_schema=[
            {"key": "max_single_bucket_share", "label": "单一方向最大占比红线", "type": "percent", "unit": "%", "default": 0.55, "min": 0.25, "max": 1.0, "step": 0.05},
            {"key": "min_blended_roi", "label": "最低综合 ROI 红线", "type": "number", "unit": "倍", "default": 1.5, "min": 0.5, "max": 10.0, "step": 0.1},
        ],
        ui_schema={
            "category": "general",
            "primary_metrics": [
                {"key": "net_value_cny", "label": "预计净回报", "format": "currency_cny", "direction": "maximize"},
                {"key": "blended_roi", "label": "综合 ROI", "format": "number", "direction": "maximize"},
                {"key": "expected_return_cny", "label": "预计总产出", "format": "currency_cny", "direction": "maximize"},
                {"key": "portfolio_volatility", "label": "组合波动率", "format": "percent", "direction": "minimize"},
            ],
            "default_modes_by_role": {"planner": "workbench", "sales_vp": "approval", "finance": "audit"},
        },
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
        eligibility_fn=_alloc_check_eligibility,
        solve_fn=_alloc_solve,
        forward_model_fn=_alloc_eval_action,
        vectorized_model_fn=_alloc_eval_vec,
    )
