"""统一决策模型注册表与求解方法适配层（纯内核，零 `app.*` 依赖）。

把单一的 `DecisionModel` 数据定义编译为可执行 `DecisionMethodSpec`：
- `compute == "formula"`：自动绑定至 `executors.formula` 的安全 AST 标量与 NumPy 向量化求值器；
- `compute == "solver"`：通过 `solvers.registry.get_solver(model.solver_key)` 绑定至纯 Python 求解器。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any, Callable, Mapping

from agentlab_harness.decision.executors.formula import (
    check_formula_eligibility,
    eval_formula_action,
    eval_formula_vectorized,
    solve_formula_model,
)
from agentlab_harness.decision.model import DecisionModel
from agentlab_harness.decision.models.builtin import list_builtin_models
from agentlab_harness.decision.schema import (
    AutonomyLevel,
    MissingInputItem,
    ObjectiveSpec,
)
from agentlab_harness.decision.solvers.registry import get_solver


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
    kind: str = "normal"  # normal | uniform | triangular | lognormal
    mean: float = 0.0
    std: float = 0.05
    low: float | None = None
    high: float | None = None
    mode: float | None = None
    apply_mode: str = "absolute"  # relative | absolute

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
    industry: str = "全行业通用"
    execution_engine: str = "deterministic_python_solver"
    policy_version: str = "pol_default_v1"
    default_autonomy: AutonomyLevel = "L2"
    max_autonomy: AutonomyLevel | None = None
    execution_environment: str = "ledger_only"
    freshness_ttl_seconds: int = 900
    ttl_seconds: int = 14400
    default_review_days: int = 30
    outcome_metric_bindings: dict[str, str] = field(default_factory=dict)
    required_approver_role: str = "业务负责人审批"
    approver_groups: list[str] = field(default_factory=list)
    approval_policy: str = "any"
    required_facts: tuple[str, ...] = ()
    default_objectives: list[ObjectiveSpec] = field(default_factory=list)
    ranking_mode: str = "weighted"
    default_hard_constraints: list[str] = field(default_factory=list)
    default_policy: dict[str, Any] = field(default_factory=dict)
    default_assumptions: dict[str, Any] = field(default_factory=dict)
    l3_guardrails: list[str] = field(default_factory=list)
    tunable_params: list[TunableParamSpec] = field(default_factory=list)
    stress_distributions: list[StressDistributionSpec] = field(default_factory=list)
    simulation_trials: int = 2000
    has_simulation: bool = False
    fact_schema: list[dict[str, Any]] = field(default_factory=list)
    policy_schema: list[dict[str, Any]] = field(default_factory=list)
    ui_schema: dict[str, Any] = field(default_factory=dict)
    golden_cases: list[dict[str, Any]] = field(default_factory=list)
    source_model: DecisionModel | None = None
    eligibility_fn: Callable[[dict[str, Any], dict[str, Any]], EligibilityResult | dict[str, Any]] | None = None
    solve_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    forward_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    vectorized_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.max_autonomy is None:
            self.max_autonomy = self.default_autonomy

    @property
    def base_name(self) -> str:
        return self.method_id.split("@", 1)[0]

    def to_descriptor(self) -> dict[str, Any]:
        return {
            "method_id": self.method_id,
            "model_id": self.base_name,
            "name": self.base_name,
            "version": self.version,
            "industry": self.industry,
            "decision_domain": self.decision_domain,
            "title": self.title,
            "description": self.description,
            "execution_engine": self.execution_engine,
            "policy_version": self.policy_version,
            "default_autonomy": self.default_autonomy,
            "max_autonomy": self.max_autonomy or self.default_autonomy,
            "execution_environment": self.execution_environment,
            "freshness_ttl_seconds": self.freshness_ttl_seconds,
            "ttl_seconds": self.ttl_seconds,
            "default_review_days": self.default_review_days,
            "outcome_metric_bindings": dict(self.outcome_metric_bindings),
            "required_approver_role": self.required_approver_role,
            "approver_groups": list(self.approver_groups),
            "approval_policy": self.approval_policy,
            "required_facts": list(self.required_facts),
            "default_objectives": [o.model_dump() for o in self.default_objectives],
            "default_hard_constraints": list(self.default_hard_constraints),
            "default_policy": dict(self.default_policy),
            "default_assumptions": dict(self.default_assumptions),
            "l3_guardrails": list(self.l3_guardrails),
            "tunable_params": [p.to_dict() for p in self.tunable_params],
            "stress_distributions": [s.to_dict() for s in self.stress_distributions],
            "simulation_trials": self.simulation_trials if self.has_simulation else 0,
            "has_simulation": self.has_simulation,
            "fact_schema": list(self.fact_schema),
            "policy_schema": list(self.policy_schema),
            "supports_forward_simulation": self.forward_model_fn is not None,
            "supports_vectorized_mc": self.vectorized_model_fn is not None,
            "ui_schema": dict(self.ui_schema),
            "golden_cases_count": len(self.golden_cases),
        }


def _default_tunable_params_for(model: DecisionModel) -> list[TunableParamSpec]:
    """为经典内置求解器保留兼容的目标反推/帕累托可调参数定义。"""
    mid = model.model_id
    if mid == "mfg-order-quote-gate":
        return [
            TunableParamSpec(name="unit_price", label="协商单价", min_value=380.0, max_value=520.0, step=5.0, unit="CNY", target="action"),
            TunableParamSpec(name="first_batch_qty", label="首批 7 天交付量", min_value=100.0, max_value=500.0, step=25.0, unit="套", is_integer=True, target="action"),
            TunableParamSpec(name="material_cost_pct", label="原料成本波动", min_value=-0.10, max_value=0.25, step=0.01, unit="%", target="assumption"),
        ]
    if mid == "inv-slow-moving-disposal":
        return [
            TunableParamSpec(name="substitute_qty", label="内部替代消耗数量", min_value=0.0, max_value=500.0, step=10.0, unit="件", is_integer=True, target="action"),
            TunableParamSpec(name="salvage_price_pct", label="清仓单价波动幅度", min_value=-0.30, max_value=0.20, step=0.05, unit="比例", target="assumption"),
        ]
    if mid == "proc-supplier-allocation":
        return [
            TunableParamSpec(name="partner_a_share", label="A 方采购份额", min_value=0.0, max_value=1.0, step=0.05, unit="比例", target="action"),
            TunableParamSpec(name="partner_a_price_drift_pct", label="A 方报价波动", min_value=-0.15, max_value=0.20, step=0.02, unit="%", target="assumption"),
        ]
    if mid == "sales-promo-pricing":
        return [
            TunableParamSpec(name="discount_rate", label="渠道折扣力度", min_value=0.0, max_value=0.30, step=0.02, unit="比例", target="action"),
            TunableParamSpec(name="price_elasticity", label="价格弹性系数", min_value=0.8, max_value=4.5, step=0.2, unit="倍", target="assumption"),
        ]
    if mid == "universal-resource-allocation":
        return [
            TunableParamSpec(name="top_bucket_share", label="主方向分配占比", min_value=0.15, max_value=0.80, step=0.05, unit="比例", target="action"),
            TunableParamSpec(name="roi_env_shock_pct", label="大盘 ROI 波动", min_value=-0.40, max_value=0.35, step=0.05, unit="比例", target="assumption"),
        ]
    return [
        TunableParamSpec(name="demand_shock", label="需求/收入环境扰动", min_value=-0.35, max_value=0.35, step=0.05, unit="比例", target="assumption"),
        TunableParamSpec(name="cost_shock", label="成本超支扰动", min_value=-0.15, max_value=0.45, step=0.05, unit="比例", target="assumption"),
    ]


def model_to_method_spec(model: DecisionModel) -> DecisionMethodSpec:
    """将统一 `DecisionModel` 编译为可执行 `DecisionMethodSpec`。"""
    fact_schema = [
        {
            "key": f.key,
            "label": f.label,
            "type": f.value_type,
            "unit": f.unit,
            "dimension": f.resolved_dimension(),
            "role": f.role,
            "required": f.required,
            "default": f.default,
            "binding": f.binding,
            "is_percent": f.is_percent,
            **({"min": f.min} if f.min is not None else {}),
            **({"max": f.max} if f.max is not None else {}),
            **({"step": f.step} if f.step is not None else {}),
            **({"source_hint": f.hint} if f.hint else {}),
        }
        for f in model.facts
    ]
    policy_schema = [
        {
            "key": p.key,
            "label": p.label,
            "type": "percent" if p.is_percent else "number",
            "unit": p.unit,
            "default": p.default,
            **({"min": p.min} if p.min is not None else {}),
            **({"max": p.max} if p.max is not None else {}),
            **({"step": p.step} if p.step is not None else {}),
            **({"hint": p.hint} if p.hint else {}),
        }
        for p in model.policy_defs
    ]
    ui_schema: dict[str, Any] = {
        "primary_metrics": [m.model_dump() for m in model.ui_metrics],
    }
    stress_dists = [
        StressDistributionSpec(
            variable=d.variable,
            label=d.label,
            kind=d.kind,
            mean=d.mean,
            std=d.std,
            low=d.low,
            high=d.high,
            mode=d.mode,
            apply_mode=d.apply_mode,
        )
        for d in (model.simulation.distributions if model.simulation else [])
    ]
    req_facts = tuple(f.key for f in model.facts if f.required)

    if model.compute == "solver":
        bundle = get_solver(model.solver_key or "")
        if bundle is None:
            raise ValueError(f"受管模型 `{model.model_id}` 指定的求解器 `{model.solver_key}` 未注册")
        elig_fn = bundle.eligibility_fn
        solve_fn = bundle.solve_fn
        fwd_fn = bundle.forward_model_fn
        vec_fn = bundle.vectorized_model_fn
        exec_engine = bundle.execution_engine
    else:
        m_opts = [
            {
                "option_id": o.option_id,
                "summary": o.summary,
                "is_baseline": o.is_baseline,
                "params": dict(o.levers),
                "formulas": dict(o.formulas),
                "trade_offs": list(o.trade_offs),
            }
            for o in model.options
        ]
        m_formulas = dict(model.formulas)
        m_ui = [u.model_dump() for u in model.ui_metrics]
        m_req = req_facts if model.options else ()

        def elig_fn(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
            return check_formula_eligibility(
                facts,
                policy,
                required_facts=m_req,
                model_formulas=m_formulas or None,
                model_options=m_opts or None,
            )

        def solve_fn(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
            return solve_formula_model(
                facts,
                policy,
                assumptions,
                model_id=model.model_id,
                model_options=m_opts or None,
                model_formulas=m_formulas or None,
                model_ui_metrics=m_ui or None,
                approver_role=model.approver_role,
            )

        def fwd_fn(
            action_params: dict[str, Any],
            facts: dict[str, Any],
            policy: dict[str, Any],
            assumptions: dict[str, Any],
        ) -> dict[str, Any]:
            return eval_formula_action(
                action_params,
                facts,
                policy,
                assumptions,
                model_formulas=m_formulas or None,
            )

        def vec_fn(
            action_params: dict[str, Any],
            facts: dict[str, Any],
            policy: dict[str, Any],
            assumptions: dict[str, Any],
            shock_arrays: dict[str, Any],
        ) -> dict[str, Any]:
            return eval_formula_vectorized(
                action_params,
                facts,
                policy,
                assumptions,
                shock_arrays,
                model_formulas=m_formulas or None,
            )

        exec_engine = model.execution_engine or "deterministic_vectorized_ast_solver"

    return DecisionMethodSpec(
        method_id=model.versioned_id,
        version=model.version,
        industry=model.industry,
        decision_domain=model.decision_domain,
        title=model.title,
        description=model.description,
        execution_engine=exec_engine,
        policy_version=f"pol_{model.model_id.replace('-', '_')}_v{model.version}",
        default_autonomy=model.default_autonomy,
        max_autonomy=model.max_autonomy or model.default_autonomy,
        execution_environment=model.execution_environment,
        freshness_ttl_seconds=model.freshness_ttl_seconds,
        ttl_seconds=model.ttl_seconds,
        default_review_days=model.default_review_days,
        outcome_metric_bindings=dict(model.outcome_metric_bindings),
        required_approver_role=model.approver_role,
        approver_groups=list(model.approver_groups),
        approval_policy=model.approval_policy,
        required_facts=req_facts if model.compute == "solver" or bool(model.options) else (),
        default_objectives=list(model.objectives),
        ranking_mode=model.ranking_mode,
        default_hard_constraints=list(model.hard_constraints),
        default_policy=dict(model.policy),
        default_assumptions=dict(model.default_assumptions),
        l3_guardrails=list(model.l3_guardrails),
        tunable_params=_default_tunable_params_for(model),
        stress_distributions=stress_dists,
        simulation_trials=model.simulation.trials if model.simulation else 0,
        has_simulation=bool(model.simulation and model.simulation.distributions),
        fact_schema=fact_schema,
        policy_schema=policy_schema,
        ui_schema=ui_schema,
        golden_cases=list(model.golden_cases),
        source_model=model,
        eligibility_fn=elig_fn,
        solve_fn=solve_fn,
        forward_model_fn=fwd_fn,
        vectorized_model_fn=vec_fn,
    )


class DecisionMethodRegistry:
    """线程安全的统一受管决策模型/方法注册表。"""

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._lock = threading.Lock()
        self._methods: dict[str, DecisionMethodSpec] = {}
        self._models: dict[str, DecisionModel] = {}
        if register_builtins:
            for model in list_builtin_models():
                self.register_model(model)

    def register_model(self, model: DecisionModel) -> DecisionMethodSpec:
        spec = model_to_method_spec(model)
        with self._lock:
            self._models[model.versioned_id] = model
            self._methods[spec.method_id] = spec
        return spec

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
        max_autonomy: AutonomyLevel | None = None,
        execution_environment: str = "ledger_only",
        freshness_ttl_seconds: int = 900,
        ttl_seconds: int = 14400,
        default_review_days: int = 30,
        outcome_metric_bindings: dict[str, str] | None = None,
        required_approver_role: str = "业务负责人审批",
        approver_groups: list[str] | None = None,
        approval_policy: str = "any",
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
        """装饰器：允许外部项目注册自定义 Python 垂直求解器。"""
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
                max_autonomy=max_autonomy or default_autonomy,
                execution_environment=execution_environment,
                freshness_ttl_seconds=freshness_ttl_seconds,
                ttl_seconds=ttl_seconds,
                default_review_days=default_review_days,
                outcome_metric_bindings=dict(outcome_metric_bindings or {}),
                required_approver_role=required_approver_role,
                approver_groups=list(approver_groups or []),
                approval_policy=approval_policy,
                required_facts=tuple(required_facts),
                default_objectives=norm_objs,
                default_hard_constraints=list(default_hard_constraints or []),
                default_policy=dict(default_policy or {}),
                default_assumptions=dict(default_assumptions or {}),
                l3_guardrails=list(l3_guardrails or []),
                tunable_params=list(tunable_params or []),
                stress_distributions=list(stress_distributions or []),
                has_simulation=bool(stress_distributions),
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
            matches = [m for m in self._methods.values() if m.base_name == method_id]
        if not matches:
            return None
        matches.sort(key=lambda m: self._semver_key(m.version), reverse=True)
        return matches[0]

    def get_model(self, model_id: str, version: str | None = None) -> DecisionModel | None:
        key = f"{model_id}@{version}" if version else model_id
        with self._lock:
            if key in self._models:
                return self._models[key]
            matches = [m for m in self._models.values() if m.model_id == model_id]
        if not matches:
            return None
        matches.sort(key=lambda m: self._semver_key(m.version), reverse=True)
        return matches[0]

    def list_models(self, *, status: str | None = None) -> list[DecisionModel]:
        with self._lock:
            items = list(self._models.values())
        if status:
            items = [m for m in items if m.status == status]
        items.sort(key=lambda m: (m.industry, m.model_id, m.version))
        return items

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
        missing = [
            MissingInputItem(field=k, reason=f"缺少必填业务事实 `{k}`")
            for k in spec.required_facts
            if facts.get(k) is None
        ]
        if missing:
            return EligibilityResult(eligible=False, status="NEEDS_INPUT", missing_inputs=missing)
        return EligibilityResult(eligible=True, status="OK")


__all__ = [
    "DecisionMethodRegistry",
    "DecisionMethodSpec",
    "EligibilityResult",
    "StressDistributionSpec",
    "TunableParamSpec",
    "model_to_method_spec",
]
