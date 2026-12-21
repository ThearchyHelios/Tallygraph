"""兼容导出层：指向 `executors/formula.py`、`solvers/allocation.py` 与统一注册表（零重复定义）。"""
from __future__ import annotations

from agentlab_harness.decision.executors.formula import (
    DEFAULT_UNIVERSAL_FORMULAS as _DEFAULT_UNIVERSAL_FORMULAS,
    eval_formula_action as _universal_eval_action,
    eval_formula_vectorized as _universal_eval_vec,
    solve_formula_model as _universal_solve,
)
from agentlab_harness.decision.models.builtin import get_builtin_model
from agentlab_harness.decision.registry import DecisionMethodSpec, model_to_method_spec
from agentlab_harness.decision.solvers.allocation import (
    alloc_eval_action as _alloc_eval_action,
    alloc_eval_vec as _alloc_eval_vec,
    alloc_solve as _alloc_solve,
)


def build_universal_scenario_method() -> DecisionMethodSpec:
    m = get_builtin_model("universal-scenario-decision")
    assert m is not None
    return model_to_method_spec(m)


def build_universal_resource_allocation_method() -> DecisionMethodSpec:
    m = get_builtin_model("universal-resource-allocation")
    assert m is not None
    return model_to_method_spec(m)


__all__ = [
    "_DEFAULT_UNIVERSAL_FORMULAS",
    "_alloc_eval_action",
    "_alloc_eval_vec",
    "_alloc_solve",
    "_universal_eval_action",
    "_universal_eval_vec",
    "_universal_solve",
    "build_universal_resource_allocation_method",
    "build_universal_scenario_method",
]
