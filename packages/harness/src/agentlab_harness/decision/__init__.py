"""13. `decision` — 企业决策智能（Decision Intelligence）无头治理内核模块。

封装 `enterprise-decision-intelligence-spec v1.0.0` 完整 7 阶段状态机、有界模拟层（LHS / 固定种子蒙特卡洛 /
Goal-Seek 临界边际 / 不可行最小修复建议）、跨决策稀缺资源软预占、决策保质期与 TOCTOU 差量重验、
Shadow 影子模式与历史 Policy Replay、人工改选归因校准及事件驱动主动触发。
"""
from __future__ import annotations

from contextvars import ContextVar

from agentlab_harness.bus import harness_bus
from agentlab_harness.decision.blueprints import DecisionBlueprintStore
from agentlab_harness.decision.composer import draft_decision_from_problem_or_data
from agentlab_harness.decision.semantics import (
    FRAMING_INTENT_CATEGORIES,
    FRAMING_SYSTEM_PROMPT,
    assess_decision_framing,
    build_framing_user_payload,
    classify_metric_decisionability,
    infer_dimension,
    normalize_llm_framing_result,
    run_economic_sanity_audit,
    validate_formula_dimensions,
)
from agentlab_harness.decision.constraints import (
    ConstraintSyntaxError,
    assign_pareto_ranks,
    compute_constraint_slack,
    evaluate_expression,
    evaluate_hard_constraints,
    evaluate_vectorized_constraints,
    evaluate_vectorized_expression,
    score_and_rank_options,
    select_pareto_representatives,
)
from agentlab_harness.decision.contention import ResourceContentionLedger, ResourceReservation
from agentlab_harness.decision.engine import DecisionEngine, render_decision_markdown, run_preflight_checks
from agentlab_harness.decision.jobs import DecisionJob, DecisionJobManager
from agentlab_harness.decision.execution import (
    compute_fact_fingerprint,
    compute_step_idempotency_key,
    compute_step_payload_hash,
)
from agentlab_harness.decision.log import DecisionLogStore, run_policy_replay
from agentlab_harness.decision.methods import (
    DecisionMethodRegistry,
    DecisionMethodSpec,
    EligibilityResult,
    StressDistributionSpec,
    TunableParamSpec,
    build_inv_slow_moving_method,
    build_mfg_order_quote_method,
)
from agentlab_harness.decision.schema import (
    OVERRIDE_REASON_LABELS,
    ActionStep,
    AssumptionItem,
    AutonomyLevel,
    CalibrationProposal,
    CausalGrade,
    ContentionWarning,
    CounterfactualFix,
    DecisionExecutionRequest,
    DecisionExecutionResult,
    DecisionOption,
    DecisionOutcomeRequest,
    DecisionOutput,
    DecisionRequest,
    DecisionStatus,
    DecisionTriggerSpec,
    DriftReport,
    EvidenceRef,
    ExecutionState,
    MethodUsed,
    MissingInputItem,
    ObjectiveSpec,
    OverrideReasonCode,
    PolicyReplayReport,
    PolicyReplayRequest,
    PreFlightCheckItem,
    ResourceClaim,
    SafetyMargin,
    SimulationSummary,
    StageTraceItem,
    StaleDiffReport,
)
from agentlab_harness.decision.simulation import (
    compute_minimal_fixes,
    derive_seed,
    probe_safety_margins,
    run_bounded_simulation,
)
from agentlab_harness.decision.triggers import DecisionTriggerRegistry
from agentlab_harness.decision.universal import (
    build_universal_resource_allocation_method,
    build_universal_scenario_method,
)

#: 全局单例企业决策治理引擎
decision_engine = DecisionEngine(bus=harness_bus)

#: 当前请求上下文绑定的 DecisionEngine（支持嵌入式多实例 `Harness(isolated=True, data_dir=...)` 完全隔离）
_ACTIVE_DECISION_ENGINE: ContextVar[DecisionEngine | None] = ContextVar(
    "agentlab_active_harness_decision_engine",
    default=None,
)


def get_active_decision_engine() -> DecisionEngine:
    return _ACTIVE_DECISION_ENGINE.get() or decision_engine


__all__ = [
    "ActionStep",
    "AssumptionItem",
    "AutonomyLevel",
    "CalibrationProposal",
    "CausalGrade",
    "ConstraintSyntaxError",
    "ContentionWarning",
    "CounterfactualFix",
    "DecisionEngine",
    "DecisionExecutionRequest",
    "DecisionExecutionResult",
    "DecisionJob",
    "DecisionJobManager",
    "DecisionLogStore",
    "DecisionMethodRegistry",
    "DecisionMethodSpec",
    "DecisionOption",
    "DecisionOutcomeRequest",
    "DecisionOutput",
    "DecisionRequest",
    "DecisionStatus",
    "DecisionTriggerRegistry",
    "DecisionTriggerSpec",
    "DriftReport",
    "EligibilityResult",
    "EvidenceRef",
    "ExecutionState",
    "MethodUsed",
    "MissingInputItem",
    "OVERRIDE_REASON_LABELS",
    "ObjectiveSpec",
    "OverrideReasonCode",
    "PolicyReplayReport",
    "PolicyReplayRequest",
    "PreFlightCheckItem",
    "ResourceClaim",
    "ResourceContentionLedger",
    "ResourceReservation",
    "SafetyMargin",
    "SimulationSummary",
    "StageTraceItem",
    "StaleDiffReport",
    "StressDistributionSpec",
    "TunableParamSpec",
    "_ACTIVE_DECISION_ENGINE",
    "assign_pareto_ranks",
    "build_inv_slow_moving_method",
    "build_mfg_order_quote_method",
    "build_universal_resource_allocation_method",
    "build_universal_scenario_method",
    "compute_constraint_slack",
    "compute_fact_fingerprint",
    "compute_minimal_fixes",
    "compute_step_idempotency_key",
    "compute_step_payload_hash",
    "decision_engine",
    "derive_seed",
    "draft_decision_from_problem_or_data",
    "evaluate_expression",
    "evaluate_hard_constraints",
    "evaluate_vectorized_constraints",
    "evaluate_vectorized_expression",
    "get_active_decision_engine",
    "probe_safety_margins",
    "render_decision_markdown",
    "run_bounded_simulation",
    "run_policy_replay",
    "run_preflight_checks",
    "score_and_rank_options",
    "select_pareto_representatives",
]
