"""13a. `decision.schema` — 企业决策智能（DI）强类型输入输出契约与治理枚举。

严格对齐 `enterprise-decision-intelligence-spec v1.0.0` 第 6 节标准契约与六项企业级护栏：
- `DecisionRequest` / `DecisionOutput`：跨 Agent 与主产品 UI 的默认数据契约；
- `DecisionStatus`（`RECOMMENDED` / `NEEDS_INPUT` / `REFUSED`）与 `CausalGrade` 四级因果标定；
- 不可行最小修复建议（`CounterfactualFix`）、临界安全边际（`SafetyMargin`）、跨决策资源竞争告警（`ContentionWarning`）、
  决策保质期与差量报告（`StaleDiffReport`）、改选原因枚举（`OverrideReasonCode`）、策略回放报告（`PolicyReplayReport`）
  与事件驱动触发器规范（`DecisionTriggerSpec`）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

DecisionStatus = Literal["RECOMMENDED", "NEEDS_INPUT", "REFUSED"]
AutonomyLevel = Literal["L1", "L2", "L3", "L4"]
FactSourceKind = Literal["bound", "turn", "user_entered", "model_example"]
DataBasisKind = Literal["measured", "mixed", "user_entered", "example"]
CausalGrade = Literal[
    "deterministic_formula",
    "controlled_enrichment",
    "statistical_correlation",
    "explicit_assumption",
]
OverrideReasonCode = Literal[
    "strategic_customer",
    "unmodeled_constraint",
    "stale_fact",
    "risk_preference",
    "formula_bug",
    "external_negotiation",
    "other",
]
ExecutionState = Literal[
    "read_only_l1",
    "awaiting_approval",
    "approved_and_recorded",
    "approved_and_executed",
    "auto_executed_l3",
    "escalated_to_l2",
    "blocked_stale",
    "blocked_contention",
    "shadow_recorded",
    "refused_l4_hotpath",
    "rejected",
    "rolled_back",
    "execution_failed",
    "execution_unknown",
]
SimulationMode = Literal["auto", "grid", "lhs", "monte_carlo", "goal_seek", "optimize"]

OVERRIDE_REASON_LABELS: dict[str, str] = {
    "strategic_customer": "战略大客户关系特批",
    "unmodeled_constraint": "存在未建模的现场/业务约束",
    "stale_fact": "评估依据事实已过时或有偏差",
    "risk_preference": "管理层风险偏好或阶段目标调整",
    "formula_bug": "求解口径或公式存在偏差",
    "external_negotiation": "已与客户/供应商达成新商务条件",
    "other": "其他原因（见备注）",
}


def utc_iso(dt: datetime | None = None) -> str:
    target = dt or datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc_iso(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


class ObjectiveSpec(BaseModel):
    name: str = Field(min_length=1)
    direction: Literal["maximize", "minimize"] = "maximize"
    weight: float = Field(default=1.0, ge=0.0)


class ResourceClaim(BaseModel):
    resource_key: str = Field(min_length=1)
    quantity: float = Field(ge=0.0)
    unit: str = ""
    available_capacity: float | None = None
    description: str = ""


class ActionStep(BaseModel):
    capability: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    idempotency_hint: str | None = None
    rollback_capability: str | None = None
    description: str = ""


class AssumptionItem(BaseModel):
    key: str = Field(min_length=1)
    label: str = ""
    value: Any
    editable: bool = True
    range: list[float] | None = None
    causal_grade: CausalGrade = "explicit_assumption"
    note: str = ""


class EvidenceRef(BaseModel):
    claim: str = Field(min_length=1)
    source: str = Field(min_length=1)
    snapshot_time: str = Field(default_factory=utc_iso)
    formula_or_query: str = ""
    artifact_alias: str | None = None
    artifact_sha256: str | None = None
    causal_grade: CausalGrade = "deterministic_formula"


class MissingInputItem(BaseModel):
    field: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    acquisition_hint: str = ""
    required: bool = True
    owner_role: str | None = None


class CounterfactualFix(BaseModel):
    option_id: str
    variable: str
    label: str = ""
    current_value: float
    required_value: float
    delta: float
    delta_pct: float | None = None
    constraint_repaired: str
    summary: str


class SafetyMargin(BaseModel):
    option_id: str
    variable: str
    label: str = ""
    baseline_value: float
    breach_threshold: float | None = None
    max_drift: float | None = None
    max_drift_pct: float | None = None
    binding_constraint: str = ""
    summary: str = ""


class ContentionWarning(BaseModel):
    resource_key: str
    requested_qty: float
    reserved_qty: float
    available_capacity: float | None = None
    remaining_after_reservations: float | None = None
    competing_decision_ids: list[str] = Field(default_factory=list)
    severity: Literal["warning", "blocking"] = "warning"
    message: str


class SimulationSummary(BaseModel):
    engine: str = "deterministic"
    seed: int | None = None
    evaluations: int = 0
    mc_trials: int = 0
    vectorized: bool = False
    feasible_count: int = 0
    pareto_count: int = 0
    budget_exhausted: bool = False
    elapsed_ms: int = 0
    breach_probability_by_option: dict[str, float] = Field(default_factory=dict)
    win_probability_by_option: dict[str, float] = Field(default_factory=dict)
    percentiles_by_option: dict[str, dict[str, dict[str, float]]] = Field(default_factory=dict)
    tail_risk_by_option: dict[str, dict[str, dict[str, float]]] = Field(default_factory=dict)
    histograms_by_option: dict[str, dict[str, Any]] = Field(default_factory=dict)
    safety_margins: list[SafetyMargin] = Field(default_factory=list)
    minimal_fixes: list[CounterfactualFix] = Field(default_factory=list)
    tornado_sensitivity: list[dict[str, Any]] = Field(default_factory=list)


class DecisionOption(BaseModel):
    option_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    is_baseline: bool = False
    feasible: bool = True
    constraint_violations: list[str] = Field(default_factory=list)
    projected_metrics: dict[str, float] = Field(default_factory=dict)
    metric_deltas_vs_baseline: dict[str, float] = Field(default_factory=dict)
    weighted_score: float | None = None
    pareto_rank: int | None = None
    strategy_tag: str | None = None
    trade_offs: list[str] = Field(default_factory=list)
    action_params: dict[str, Any] = Field(default_factory=dict)
    action_plan: list[ActionStep] = Field(default_factory=list)
    resource_claims: list[ResourceClaim] = Field(default_factory=list)


class MethodUsed(BaseModel):
    method_id: str
    version: str = "1.0.0"
    execution_engine: str = "deterministic_python_solver"
    policy_version: str = "default"


class PreFlightCheckItem(BaseModel):
    item: int = Field(ge=1, le=6)
    code: str
    passed: bool
    message: str


class StageTraceItem(BaseModel):
    stage: int = Field(ge=1, le=7)
    name: str
    gate: str
    status: Literal["passed", "blocked", "skipped"]
    detail: str = ""
    elapsed_ms: int = 0


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(default_factory=lambda: f"dec-req-{uuid.uuid4().hex[:12]}")
    decision_domain: str = ""
    method_id: str | None = None
    autonomy_level: AutonomyLevel | None = None
    trigger_event: str = ""
    objectives: list[ObjectiveSpec] = Field(default_factory=list)
    hard_constraints: list[str] = Field(default_factory=list)
    context_refs: list[str] = Field(default_factory=list)
    fact_bindings: dict[str, str] = Field(default_factory=dict)
    outcome_metric_bindings: dict[str, str] = Field(default_factory=dict)
    facts: dict[str, Any] = Field(default_factory=dict)
    fact_sources: dict[str, FactSourceKind] = Field(default_factory=dict)
    turn_id: str | None = None
    fact_timestamps: dict[str, str] = Field(default_factory=dict)
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    assumptions_override: dict[str, Any] = Field(default_factory=dict)
    simulation_config: dict[str, Any] = Field(default_factory=dict)
    as_of_timestamp: str | None = None
    ttl_seconds: int | None = Field(default=None, ge=1, le=604800)
    shadow: bool = False
    assumptions_attested: bool = False
    blueprint_id: str | None = None
    reserve_resources: bool = True
    session_id: str | None = None
    actor: str | None = None


class DecisionOutput(BaseModel):
    decision_id: str = Field(default_factory=lambda: f"dec_{uuid.uuid4().hex[:14]}")
    request_id: str
    decision_domain: str = ""
    session_id: str | None = None
    run_id: str | None = None
    manifest_hash: str | None = None
    status: DecisionStatus
    autonomy_level: AutonomyLevel = "L2"
    requested_autonomy: AutonomyLevel | None = None
    max_autonomy: AutonomyLevel | None = None
    autonomy_downgrade_reason: str | None = None
    l3_guardrail_results: list[dict[str, Any]] = Field(default_factory=list)
    method_used: MethodUsed | None = None
    recommended_option_id: str | None = None
    baseline_option_id: str | None = None
    options: list[DecisionOption] = Field(default_factory=list)
    assumptions: list[AssumptionItem] = Field(default_factory=list)
    sensitivity_matrix: dict[str, Any] | None = None
    simulation_summary: SimulationSummary | None = None
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    missing_inputs: list[MissingInputItem] = Field(default_factory=list)
    refusal_reason: str | None = None
    contention_warnings: list[ContentionWarning] = Field(default_factory=list)
    hitl_required: bool = True
    required_approver_role: str = ""
    approver_groups: list[str] = Field(default_factory=list)
    approval_policy: Literal["any", "all"] = "any"
    execution_environment: Literal["ledger_only", "simulated", "live"] = "ledger_only"
    rollback_or_followup: str = ""
    as_of_timestamp: str = Field(default_factory=utc_iso)
    valid_until: str = Field(default_factory=utc_iso)
    fact_fingerprint: str = ""
    fact_sources: dict[str, FactSourceKind] = Field(default_factory=dict)
    data_basis: DataBasisKind = "user_entered"
    example_fact_keys: list[str] = Field(default_factory=list)
    measured_fact_count: int = 0
    assumption_fact_count: int = 0
    shadow_mode: bool = False
    governance_tier: Literal["sandbox", "governed"] = "governed"
    economic_audit: dict[str, Any] | None = None
    dimensional_checks: list[dict[str, Any]] = Field(default_factory=list)
    causal_advisories: list[str] = Field(default_factory=list)
    preflight_checks: list[PreFlightCheckItem] = Field(default_factory=list)
    stage_trace: list[StageTraceItem] = Field(default_factory=list)
    ui_schema: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_iso)


class StaleDiffReport(BaseModel):
    expired: bool = False
    facts_drifted: bool = False
    evaluated_at: str
    valid_until: str
    checked_at: str = Field(default_factory=utc_iso)
    original_fingerprint: str
    live_fingerprint: str
    option_id: str
    original_feasible: bool = True
    live_feasible: bool = True
    live_constraint_violations: list[str] = Field(default_factory=list)
    metric_diffs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    summary: str = ""


class DecisionExecutionRequest(BaseModel):
    option_id: str | None = None
    actor: str = "operator"
    approved: bool = False
    approver_role: str | None = None
    override_reason_code: OverrideReasonCode | None = None
    override_note: str = ""
    live_facts: dict[str, Any] | None = None
    auto_refresh_facts: bool = True
    acknowledge_stale_diff: bool = False
    acknowledge_contention: bool = False
    shadow: bool = False
    environment: Literal["ledger_only", "simulated", "test", "prod", "live"] = "ledger_only"
    idempotency_key: str | None = None
    as_of_timestamp: str | None = None
    approval_policy: dict[str, Any] | None = None
    approvers: list[dict[str, Any]] | None = None


class DecisionRollbackRequest(BaseModel):
    actor: str = "operator"
    reason: str = ""
    environment: Literal["ledger_only", "simulated", "test", "prod", "live"] = "ledger_only"


class DecisionRollbackResult(BaseModel):
    decision_id: str
    option_id: str | None = None
    state: Literal["rolled_back", "rollback_partial", "rollback_failed"] = "rolled_back"
    rollback_receipts: list[dict[str, Any]] = Field(default_factory=list)
    message: str = ""
    rolled_back_at: str = Field(default_factory=utc_iso)


class DecisionExecutionResult(BaseModel):
    decision_id: str
    option_id: str | None = None
    state: ExecutionState
    autonomy_level: AutonomyLevel
    shadow_mode: bool = False
    override_applied: bool = False
    override_reason_code: OverrideReasonCode | None = None
    override_note: str = ""
    task_id: str | None = None
    action_receipts: list[dict[str, Any]] = Field(default_factory=list)
    stale_diff: StaleDiffReport | None = None
    contention_warnings: list[ContentionWarning] = Field(default_factory=list)
    guardrail_violations: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None
    message: str = ""
    executed_at: str = Field(default_factory=utc_iso)


class DecisionOutcomeRequest(BaseModel):
    actual_metrics: dict[str, float] = Field(default_factory=dict)
    observed_at: str | None = None
    notes: str = ""
    actor: str = "system"
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)


class DriftReport(BaseModel):
    decision_id: str
    option_id: str
    projected_metrics: dict[str, float] = Field(default_factory=dict)
    actual_metrics: dict[str, float] = Field(default_factory=dict)
    metric_drifts: dict[str, dict[str, float | None]] = Field(default_factory=dict)
    max_abs_relative_drift: float = 0.0
    drifted: bool = False
    drift_threshold: float = 0.1
    observed_at: str = Field(default_factory=utc_iso)


class CalibrationProposal(BaseModel):
    proposal_id: str = Field(default_factory=lambda: f"cal_{uuid.uuid4().hex[:10]}")
    method_id: str
    category: Literal["override_pattern", "metric_drift", "assumption_bias"]
    severity: Literal["info", "warning", "high"] = "warning"
    title: str
    evidence_count: int = 0
    summary: str
    suggested_change: dict[str, Any] = Field(default_factory=dict)
    requires_human_approval: bool = True


class PolicyReplayRequest(BaseModel):
    method_id: str | None = None
    decision_domain: str | None = None
    target_method_id: str | None = None
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    assumptions_override: dict[str, Any] = Field(default_factory=dict)
    hard_constraints_override: list[str] | None = None
    limit: int = Field(default=100, ge=1, le=500)


class PolicyReplayCaseDiff(BaseModel):
    decision_id: str
    request_id: str
    original_status: DecisionStatus
    replayed_status: DecisionStatus
    original_recommended: str | None = None
    replayed_recommended: str | None = None
    changed: bool = False
    metric_deltas: dict[str, float] = Field(default_factory=dict)
    had_negative_actual_outcome: bool | None = None


class PolicyReplayReport(BaseModel):
    replay_id: str = Field(default_factory=lambda: f"rpl_{uuid.uuid4().hex[:12]}")
    source_method_id: str | None = None
    target_method_id: str | None = None
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    cases_evaluated: int = 0
    cases_changed: int = 0
    flip_rate: float = 0.0
    status_transitions: dict[str, int] = Field(default_factory=dict)
    aggregate_metric_deltas: dict[str, float] = Field(default_factory=dict)
    newly_blocked_loss_cases: int = 0
    cases: list[PolicyReplayCaseDiff] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_iso)


class DecisionTriggerSpec(BaseModel):
    id: str = Field(default_factory=lambda: f"trg_{uuid.uuid4().hex[:10]}")
    name: str = Field(min_length=1)
    event_type: str = Field(min_length=1)
    condition: str = "True"
    decision_domain: str = ""
    method_id: str | None = None
    autonomy_level: AutonomyLevel | None = None
    cooldown_seconds: int = Field(default=300, ge=0, le=86400)
    shadow: bool = False
    default_policy_overrides: dict[str, Any] = Field(default_factory=dict)
    default_assumptions_override: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    description: str = ""
    owner: str | None = None
    last_fired_at: str | None = None
    fire_count: int = 0
    created_at: str = Field(default_factory=utc_iso)
