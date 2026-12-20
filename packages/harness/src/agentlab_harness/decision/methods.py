"""兼容导出层：指向统一注册表 `registry.py` 与 `solvers/manufacturing.py`（零重复定义）。"""
from __future__ import annotations

from agentlab_harness.decision.models.builtin import get_builtin_model
from agentlab_harness.decision.registry import (
    DecisionMethodRegistry,
    DecisionMethodSpec,
    EligibilityResult,
    StressDistributionSpec,
    TunableParamSpec,
    model_to_method_spec,
)
from agentlab_harness.decision.solvers.manufacturing import (
    inv_eval_action as _inv_eval_action,
    mfg_eval_action as _mfg_eval_action,
)


def build_mfg_order_quote_method() -> DecisionMethodSpec:
    m = get_builtin_model("mfg-order-quote-gate")
    assert m is not None
    return model_to_method_spec(m)


def build_inv_slow_moving_method() -> DecisionMethodSpec:
    m = get_builtin_model("inv-slow-moving-disposal")
    assert m is not None
    return model_to_method_spec(m)


__all__ = [
    "DecisionMethodRegistry",
    "DecisionMethodSpec",
    "EligibilityResult",
    "StressDistributionSpec",
    "TunableParamSpec",
    "_inv_eval_action",
    "_mfg_eval_action",
    "build_inv_slow_moving_method",
    "build_mfg_order_quote_method",
]
