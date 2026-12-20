"""决策求解器包（纯内核，零 `app.*` 依赖）。"""
from __future__ import annotations

from agentlab_harness.decision.solvers.lp import solve_linear_program
from agentlab_harness.decision.solvers.registry import (
    SOLVER_REGISTRY,
    SolverBundle,
    get_solver,
    list_solvers,
    register_solver,
)

__all__ = [
    "SOLVER_REGISTRY",
    "SolverBundle",
    "get_solver",
    "list_solvers",
    "register_solver",
    "solve_linear_program",
]
