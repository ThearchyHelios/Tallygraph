"""确定性 AST 公式执行器（标量与 NumPy 向量化求值，纯内核零 `app.*` 依赖）。

负责所有 `compute="formula"` 类型的受管决策模型及路径 A 假设推演工作表的数学求值。
所有公式均先通过 `validate_expression_ast` 安全检查，杜绝任意代码执行。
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
from agentlab_harness.decision.schema import (
    ActionStep,
    AssumptionItem,
    DecisionOption,
    EvidenceRef,
    MissingInputItem,
    ResourceClaim,
    utc_iso,
)

DEFAULT_UNIVERSAL_FORMULAS: dict[str, str] = {
    "net_value_cny": (
        "base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock))"
        " - base_cost * (1 + cost_delta_pct * (1 + cost_shock)) - investment_cny"
    ),
    "roi_ratio": (
        "(base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock))"
        " - base_cost * (1 + cost_delta_pct * (1 + cost_shock)) - investment_cny - (base_revenue - base_cost))"
        " / max(1, investment_cny)"
    ),
    "margin_rate": (
        "(base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock))"
        " - base_cost * (1 + cost_delta_pct * (1 + cost_shock)) - investment_cny)"
        " / max(1, base_revenue * (1 + uplift_pct * (1 + demand_shock)) * (1 - churn_risk * (1 + risk_shock)))"
    ),
    "cash_outflow_cny": "investment_cny",
}


def default_options_from_facts(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """当未显式传入 `options_spec` 时，基于基准事实生成 3 个标准对比方案（全量 / 灰度 / 基线）。"""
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
            "trade_offs": ["收益上限最高，但一次性投入与波动敞口最大"],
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


def extract_formula_options(
    facts: dict[str, Any],
    *,
    model_options: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    raw = facts.get("options_spec") or model_options
    if isinstance(raw, list) and len(raw) >= 2:
        cleaned: list[dict[str, Any]] = []
        for idx, item in enumerate(raw[:8], start=1):
            if not isinstance(item, Mapping):
                continue
            oid = str(item.get("option_id") or f"OPT-{idx}").strip()
            summary = str(item.get("summary") or f"候选方案 {oid}").strip()
            params = dict(item.get("params") or item.get("levers") or {})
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
    return default_options_from_facts(facts)


def formulas_for_option(
    opt_spec: Mapping[str, Any],
    facts: Mapping[str, Any],
    *,
    model_formulas: Mapping[str, str] | None = None,
) -> dict[str, str]:
    custom_global = facts.get("metric_formulas")
    if isinstance(custom_global, Mapping) and custom_global:
        base = {str(k): str(v) for k, v in custom_global.items() if str(k).strip() and str(v).strip()}
    elif model_formulas:
        base = {str(k): str(v) for k, v in model_formulas.items() if str(k).strip() and str(v).strip()}
    else:
        base = dict(DEFAULT_UNIVERSAL_FORMULAS)
    per_opt = opt_spec.get("formulas")
    if isinstance(per_opt, Mapping) and per_opt:
        for k, v in per_opt.items():
            if str(k).strip() and str(v).strip():
                base[str(k)] = str(v)
    return base


def build_scalar_env(
    action_params: Mapping[str, Any],
    facts: Mapping[str, Any],
    policy: Mapping[str, Any],
    assumptions: Mapping[str, Any],
) -> dict[str, float]:
    env: dict[str, float] = {
        "demand_shock": 0.0,
        "cost_shock": 0.0,
        "risk_shock": 0.0,
    }
    for src in (facts, policy, assumptions, action_params):
        for k, v in src.items():
            if isinstance(v, bool):
                env[str(k)] = 1.0 if v else 0.0
            elif isinstance(v, (int, float)) and math.isfinite(float(v)):
                env[str(k)] = float(v)
    for k, v in policy.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            env[f"policy_{k}"] = float(v)
    return env


def check_formula_eligibility(
    facts: dict[str, Any],
    policy: dict[str, Any],
    *,
    required_facts: tuple[str, ...] = (),
    model_formulas: Mapping[str, str] | None = None,
    model_options: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    raw_opts = facts.get("options_spec") or model_options
    all_formulas = facts.get("metric_formulas") if isinstance(facts.get("metric_formulas"), Mapping) else (model_formulas or {})
    for f_expr in all_formulas.values():
        try:
            validate_expression_ast(str(f_expr))
        except ConstraintSyntaxError as exc:
            return {"status": "REFUSED", "reason": f"指标公式不安全或语法错误：{exc}"}

    if required_facts:
        missing = [
            MissingInputItem(field=k, reason=f"缺少必填业务事实 `{k}`", owner_role="业务负责人")
            for k in required_facts
            if facts.get(k) is None
        ]
        if missing:
            return {"status": "NEEDS_INPUT", "missing_inputs": missing}

    if isinstance(raw_opts, list) and raw_opts:
        if len(raw_opts) < 2:
            return {
                "status": "REFUSED",
                "reason": "决策模型至少需要 2 个候选方案（含 1 个基线对照方案），禁止单向拍脑袋建议。",
            }
        for item in raw_opts:
            if isinstance(item, Mapping) and isinstance(item.get("formulas"), Mapping):
                for f_expr in item["formulas"].values():
                    try:
                        validate_expression_ast(str(f_expr))
                    except ConstraintSyntaxError as exc:
                        return {"status": "REFUSED", "reason": f"方案指标公式非法：{exc}"}
        return {"status": "OK"}

    required_default = [
        ("base_revenue", "缺少基准收入/产出规模", "请从受管口径或数据源表拉取基准营收/业务量"),
        ("base_cost", "缺少基准成本规模", "请从财务口径或数据表拉取基准成本"),
    ]
    missing_def = [
        MissingInputItem(field=k, reason=r, acquisition_hint=h, owner_role="业务负责人")
        for k, r, h in required_default
        if facts.get(k) is None
    ]
    if missing_def:
        return {"status": "NEEDS_INPUT", "missing_inputs": missing_def}
    if float(facts["base_revenue"]) <= 0 or float(facts["base_cost"]) < 0:
        return {"status": "REFUSED", "reason": "基准收入必须大于 0 且基准成本不可为负。"}
    return {"status": "OK"}


def eval_formula_action(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    *,
    model_formulas: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    formulas = action_params.get("_formulas")
    if not isinstance(formulas, Mapping) or not formulas:
        formulas = formulas_for_option({}, facts, model_formulas=model_formulas)
    clean_params = {k: v for k, v in action_params.items() if not str(k).startswith("_")}
    env = build_scalar_env(clean_params, facts, policy, assumptions)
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


def eval_formula_vectorized(
    action_params: dict[str, Any],
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    shock_arrays: dict[str, Any],
    *,
    model_formulas: Mapping[str, str] | None = None,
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
        formulas = formulas_for_option({}, facts, model_formulas=model_formulas)
    clean_params = {k: v for k, v in action_params.items() if not str(k).startswith("_")}
    env: dict[str, Any] = build_scalar_env(clean_params, facts, policy, assumptions)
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


def solve_formula_model(
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    *,
    model_id: str = "universal-scenario-decision",
    model_options: list[dict[str, Any]] | None = None,
    model_formulas: Mapping[str, str] | None = None,
    model_ui_metrics: list[dict[str, Any]] | None = None,
    approver_role: str | None = None,
) -> dict[str, Any]:
    as_of = str(facts.get("_as_of_timestamp") or utc_iso())
    opt_specs = extract_formula_options(facts, model_options=model_options)
    options: list[DecisionOption] = []

    for ospec in opt_specs:
        formulas = formulas_for_option(ospec, facts, model_formulas=model_formulas)
        act_params = {**dict(ospec.get("params") or {}), "_formulas": formulas}
        eval_res = eval_formula_action(act_params, facts, policy, assumptions, model_formulas=model_formulas)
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
                trade_offs=list(ospec.get("trade_offs") or ["确定性公式模型核算输出，请结合敏感性与风险综合权衡"]),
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
                note="衡量客群流失、履约违约或外部波动抬升的影响",
            ),
        ]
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
    raw_ui_metrics = facts.get("ui_metrics_spec") or model_ui_metrics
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
        f"{k}={v}" for k, v in list(formulas_for_option(opt_specs[0], facts, model_formulas=model_formulas).items())[:4]
    )
    evidence_refs = [
        EvidenceRef(
            claim=f"确定性公式执行器基于 {len(options)} 个对比方案完成 AST 核算",
            source=f"solver://{model_id}",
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
            or "执行后请持续追踪核心目标指标的真实偏差（Decision Drift），并在结果回填后校准假设参数。"
        ),
    }
    if custom_ui_schema:
        out_payload["ui_schema"] = custom_ui_schema
    eff_approver = str(facts.get("approver_role") or approver_role or "").strip()
    if eff_approver:
        out_payload["required_approver_role"] = eff_approver
    return out_payload
