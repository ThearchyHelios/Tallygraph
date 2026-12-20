"""Python 确定性求解器注册表（纯内核，零 `app.*` 依赖）。

所有 `compute="solver"` 类型的受管决策模型通过 `solver_key` 绑定至本注册表中的纯 Python 求解器。
内置注册 5 个经过黄金样本锁定的确定性求解器：
- `lp_allocation`
- `mfg_order_quote`
- `inv_disposal`
- `supplier_share`
- `promo_pricing`
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any, Callable

from agentlab_harness.decision.solvers.allocation import (
    alloc_check_eligibility,
    alloc_eval_action,
    alloc_eval_vec,
    alloc_solve,
)
from agentlab_harness.decision.solvers.commerce import (
    promo_check_eligibility,
    promo_eval_discount,
    promo_eval_vec,
    promo_solve,
)
from agentlab_harness.decision.solvers.manufacturing import (
    inv_check_eligibility,
    inv_eval_action,
    inv_eval_vec,
    inv_solve,
    mfg_check_eligibility,
    mfg_eval_action,
    mfg_eval_vec,
    mfg_solve,
    proc_check_eligibility,
    proc_eval_share,
    proc_eval_vec,
    proc_solve,
)
from agentlab_harness.decision.solvers.sequencing import (
    seq_check_eligibility,
    seq_solve,
)


@dataclass(frozen=True)
class SolverBundle:
    """单个垂直求解器的纯函数束。"""

    key: str
    execution_engine: str
    eligibility_fn: Callable[[dict[str, Any], dict[str, Any]], Any]
    solve_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]]
    forward_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    vectorized_model_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None


_LOCK = threading.Lock()
SOLVER_REGISTRY: dict[str, SolverBundle] = {}


def register_solver(bundle: SolverBundle) -> SolverBundle:
    with _LOCK:
        SOLVER_REGISTRY[bundle.key] = bundle
    return bundle


def get_solver(key: str) -> SolverBundle | None:
    with _LOCK:
        return SOLVER_REGISTRY.get(str(key or "").strip())


def list_solvers() -> list[str]:
    with _LOCK:
        return sorted(SOLVER_REGISTRY.keys())


def _register_builtins() -> None:
    for bundle in (
        SolverBundle(
            key="lp_allocation",
            execution_engine="deterministic_concave_optimizer",
            eligibility_fn=alloc_check_eligibility,
            solve_fn=alloc_solve,
            forward_model_fn=alloc_eval_action,
            vectorized_model_fn=alloc_eval_vec,
        ),
        SolverBundle(
            key="mfg_order_quote",
            execution_engine="deterministic_python_solver",
            eligibility_fn=mfg_check_eligibility,
            solve_fn=mfg_solve,
            forward_model_fn=mfg_eval_action,
            vectorized_model_fn=mfg_eval_vec,
        ),
        SolverBundle(
            key="inv_disposal",
            execution_engine="deterministic_python_solver",
            eligibility_fn=inv_check_eligibility,
            solve_fn=inv_solve,
            forward_model_fn=inv_eval_action,
            vectorized_model_fn=inv_eval_vec,
        ),
        SolverBundle(
            key="supplier_share",
            execution_engine="scipy_highs_lp",
            eligibility_fn=proc_check_eligibility,
            solve_fn=proc_solve,
            forward_model_fn=proc_eval_share,
            vectorized_model_fn=proc_eval_vec,
        ),
        SolverBundle(
            key="promo_pricing",
            execution_engine="deterministic_python_solver",
            eligibility_fn=promo_check_eligibility,
            solve_fn=promo_solve,
            forward_model_fn=promo_eval_discount,
            vectorized_model_fn=promo_eval_vec,
        ),
        SolverBundle(
            key="job_sequencing",
            execution_engine="ortools_cp_sat",
            eligibility_fn=seq_check_eligibility,
            solve_fn=seq_solve,
        ),
    ):
        register_solver(bundle)


_register_builtins()

__all__ = [
    "SOLVER_REGISTRY",
    "SolverBundle",
    "get_solver",
    "list_solvers",
    "register_solver",
]
