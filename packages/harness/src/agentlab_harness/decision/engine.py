"""受管决策引擎门面导出（兼容旧引用 `DecisionEngine`、`decision_engine`、`get_active_decision_engine`、`_ACTIVE_DECISION_ENGINE`）。"""
from __future__ import annotations

from contextvars import ContextVar

from agentlab_harness.decision.governed import (
    GovernedDecisionEngine,
    render_decision_markdown,
    run_preflight_checks,
)

DecisionEngine = GovernedDecisionEngine

decision_engine = DecisionEngine()
_ACTIVE_DECISION_ENGINE: ContextVar[DecisionEngine | None] = ContextVar("agentlab_active_decision_engine", default=None)
_active_decision_engine: DecisionEngine | None = None


def set_active_decision_engine(engine: DecisionEngine | None) -> None:
    global _active_decision_engine
    _active_decision_engine = engine


def get_active_decision_engine() -> DecisionEngine:
    scoped = _ACTIVE_DECISION_ENGINE.get()
    if scoped is not None:
        return scoped
    return _active_decision_engine if _active_decision_engine is not None else decision_engine


__all__ = [
    "DecisionEngine",
    "GovernedDecisionEngine",
    "_ACTIVE_DECISION_ENGINE",
    "decision_engine",
    "get_active_decision_engine",
    "render_decision_markdown",
    "run_preflight_checks",
    "set_active_decision_engine",
]
