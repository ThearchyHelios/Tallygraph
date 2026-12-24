/**
 * `@agentlab/sdk` — Type-safe TypeScript Client SDK for AgentLab Full Harness.
 *
 * Works in Node.js 18+, Edge runtimes, and browsers. Supports Bearer Access Keys (`agl_...`),
 * automatic retry with Retry-After backoff, typed errors, SSE streaming, OpenAI-compatible
 * completions, webhooks, tools, datasources, calibers, workflows, ontology, and SHA-256 verification.
 */

import { createTallyClient } from './tally.js'
export * from './tally.js'

export type HarnessMode = 'explore' | 'governed' | 'architect'
export type IssuanceTier = 'formal' | 'degraded' | 'withheld'
export type PermissionDecision = 'once' | 'always' | 'reject'
export type IntakeIntent = 'not_decision' | 'open_goal' | 'tradeoff'
export type ProblemShape = 'compare_options' | 'combinatorial' | 'diagnostic' | 'forecast' | 'realtime_control'
export type RankingMode = 'weighted' | 'lexicographic'
export type DecisionStatus = 'RECOMMENDED' | 'NEEDS_INPUT' | 'REFUSED'
export type AutonomyLevel = 'L1' | 'L2' | 'L3' | 'L4'
export type FactSourceKind = 'bound' | 'turn' | 'user_entered' | 'model_example'
export type FactRoleKind = 'historical_fact' | 'effect_assumption' | 'business_param'
export type DataBasisKind = 'measured' | 'mixed' | 'user_entered' | 'example'
export type ApprovalStatus = 'not_submitted' | 'pending' | 'approved' | 'rejected'
export type CausalGrade =
  | 'deterministic_formula'
  | 'controlled_enrichment'
  | 'statistical_correlation'
  | 'explicit_assumption'
export type OverrideReasonCode =
  | 'strategic_customer'
  | 'unmodeled_constraint'
  | 'stale_fact'
  | 'risk_preference'
  | 'formula_bug'
  | 'external_negotiation'
  | 'other'

export interface UiMetricSpec {
  key: string
  label: string
  unit?: string
  format?: 'number' | 'currency_cny' | 'percent' | 'days' | string
  direction?: 'maximize' | 'minimize'
}

export interface OptionDef {
  option_id: string
  summary: string
  is_baseline?: boolean
  levers: Record<string, number>
  lever_meta?: Record<string, { label?: string; unit?: string; evidence_grade?: CausalGrade; evidence_source?: string }>
  formulas?: Record<string, string>
  trade_offs?: string[]
  pros?: string[]
  cons?: string[]
}

export interface TableColumnDef {
  key: string
  label: string
  value_type?: 'string' | 'number' | 'integer' | 'boolean' | 'string_list'
  unit?: string
  required?: boolean
  default?: unknown
}

export interface FactDef {
  key: string
  label: string
  unit?: string
  dimension?: string
  role?: FactRoleKind
  binding?: string | null
  default?: number | string | Array<Record<string, unknown>> | null
  required?: boolean
  is_percent?: boolean
  value_type?: 'number' | 'integer' | 'percent' | 'string' | 'table'
  columns?: TableColumnDef[]
  min?: number | null
  max?: number | null
  step?: number | null
  hint?: string
  evidence_grade?: CausalGrade
  evidence_source?: string | null
}

export interface PolicyDef {
  key: string
  label: string
  unit?: string
  default: number
  is_percent?: boolean
  min?: number | null
  max?: number | null
  step?: number | null
  hint?: string
}

export interface SimulationDistribution {
  variable: string
  label: string
  kind: 'normal' | 'uniform' | 'triangular' | 'lognormal'
  mean?: number
  std?: number
  low?: number | null
  high?: number | null
  mode?: number | null
  apply_mode?: 'relative' | 'absolute'
}

export interface SimulationSpec {
  trials: number
  seed?: number
  distributions: SimulationDistribution[]
}

export interface DecisionModel {
  model_id: string
  version: string
  title: string
  description: string
  industry: string
  decision_domain: string
  status: 'draft' | 'published' | 'archived'
  compute: 'formula' | 'solver'
  solver_key?: string | null
  execution_engine: string
  facts: FactDef[]
  options: OptionDef[]
  formulas: Record<string, string>
  ui_metrics: UiMetricSpec[]
  objectives: Array<{ name: string; direction: 'maximize' | 'minimize'; weight: number }>
  ranking_mode?: RankingMode
  hard_constraints: string[]
  policy: Record<string, number>
  policy_defs: PolicyDef[]
  default_assumptions?: Record<string, number>
  l3_guardrails?: string[]
  simulation?: SimulationSpec | null
  approver_role: string
  approver_groups?: string[]
  approval_policy?: 'any' | 'all'
  default_autonomy: AutonomyLevel
  max_autonomy?: AutonomyLevel
  execution_environment?: 'ledger_only' | 'simulated' | 'live'
  freshness_ttl_seconds?: number
  ttl_seconds?: number
  default_review_days?: number
  outcome_metric_bindings?: Record<string, string>
  golden_cases: Array<Record<string, unknown>>
  source: 'builtin' | 'custom' | 'promoted'
  bound_metrics?: string[]
  bound_entities?: string[]
  promoted_from_worksheet_id?: string | null
  created_by?: string | null
  created_at?: string
  updated_at?: string
}

export interface DecisionModelSummary {
  model_id: string
  version: string
  versioned_id?: string
  title: string
  description: string
  industry: string
  decision_domain: string
  status?: string
  compute?: string
  source?: string
  has_simulation?: boolean
  simulation_trials?: number
  default_autonomy?: AutonomyLevel
  max_autonomy?: AutonomyLevel
  approver_groups?: string[]
  approval_policy?: 'any' | 'all'
}

export interface DecisionTurnContext {
  turn_id: string
  question: string
  root_question?: string
  answer_excerpt?: string
  query_count?: number
  tables?: string[]
  numeric_highlights?: Array<Record<string, unknown>>
  matched_metrics?: Array<Record<string, unknown>>
}

export interface IntakeResult {
  intent: IntakeIntent
  problem_shape?: ProblemShape
  solver_available?: boolean
  matched_model_id: string | null
  uncovered_actions?: string[]
  refined_problem: string
  reason: string
  rephrase_suggestions: string[]
  judged_by: 'llm' | 'fallback'
  judge_model?: string | null
  turn_context?: DecisionTurnContext | null
  available_models: DecisionModelSummary[]
}

export interface ContextMetricItem {
  key: string
  name: string
  unit?: string
  description?: string
  table_name?: string
  source_id?: string
  datasource?: string | null
  decision_role?: 'outcome_kpi' | 'control_lever' | 'observability'
  actionable?: boolean
}

export interface ContextEntityItem {
  key: string
  label: string
  description?: string
  constraint_count: number
  action_count: number
}

export interface ContextTableItem {
  datasource: string
  table: string
  label: string
}

export interface TurnMappedDetail {
  fact_key: string
  label: string
  unit?: string
  role?: FactRoleKind
  fact_dimension?: string
  value: unknown
  source_label: string
  candidate_label?: string
  candidate_dimension?: string
  dimension_ok?: boolean
  range_ok?: boolean
  period_note?: string | null
}

export interface TurnRejectedMapping {
  fact_key: string
  label: string
  candidate_label: string
  candidate_value: unknown
  candidate_dimension?: string
  fact_dimension?: string
  dimension_ok?: boolean
  range_ok?: boolean
  reason: string
}

export interface TurnPrefillResult {
  model_id: string
  turn_id: string
  facts: Record<string, unknown>
  fact_sources: Record<string, FactSourceKind>
  missing_keys: string[]
  mapped_details: TurnMappedDetail[]
  reference_hints?: Record<string, string>
  rejected_mappings?: TurnRejectedMapping[]
  turn_summary: {
    turn_id: string
    question: string
    query_count: number
    tables: string[]
    period_note?: string | null
  }
}

export interface DecisionTableSample {
  datasource: string
  table: string
  sampled_rows: number
  columns: string[]
  rows: Array<Record<string, unknown>>
}

export interface OptVariable {
  key: string
  label: string
  unit?: string
  dimension?: string
  low: number
  high?: number | null
  is_integer?: boolean
  description?: string
}

export interface OptTerm {
  var: string
  coeff: number
}

export interface OptObjective {
  label: string
  unit?: string
  direction: 'maximize' | 'minimize'
  terms: OptTerm[]
  constant?: number
}

export interface OptConstraint {
  key: string
  label: string
  unit?: string
  sense: '<=' | '>=' | '=='
  rhs: number
  terms: OptTerm[]
}

export interface OptimizationDraft {
  problem: string
  title: string
  variables: OptVariable[]
  objective: OptObjective
  constraints: OptConstraint[]
  assumptions?: string[]
  generated_by?: 'llm' | 'user' | 'deterministic'
  confirmed?: boolean
}

export interface ShadowPriceItem {
  constraint_key: string
  constraint_label: string
  unit?: string
  sense: '<=' | '>=' | '=='
  rhs: number
  lhs_value: number
  slack: number
  binding: boolean
  shadow_price: number
  marginal_improvement: number
  is_lp_relaxation?: boolean
  interpretation: string
}

export interface OptimizationSolution {
  status: 'OPTIMAL' | 'INFEASIBLE' | 'UNBOUNDED' | 'ERROR'
  engine: string
  objective_value?: number | null
  objective_label: string
  objective_unit?: string
  direction: 'maximize' | 'minimize'
  values: Record<string, number>
  variable_results: Array<{
    key: string
    label: string
    unit?: string
    value: number
    low: number
    high?: number | null
    is_integer?: boolean
  }>
  shadow_prices: ShadowPriceItem[]
  has_integers?: boolean
  optimality_gap_pct?: number | null
  elapsed_ms?: number
  autonomy_level?: 'L1'
  disclaimer: string
  summary: string
}

export interface OptimizationPayload {
  draft: OptimizationDraft
  solution: OptimizationSolution
  generated_at?: string
}

export interface PilotDesignResult {
  param_key: string
  param_label: string
  metric_kind: 'proportion' | 'mean'
  baseline_value: number
  target_value: number
  mde: number
  alpha: number
  power: number
  z_alpha: number
  z_power: number
  sample_size_per_arm: number
  treatment_sample_size: number
  control_sample_size: number
  total_sample_size: number
  daily_traffic: number
  estimated_days: number
  recommended_split: string
  success_criterion: string
  stop_rules: string[]
  formula_note: string
}

export interface DecisionContextResponse {
  metrics: ContextMetricItem[]
  entities: ContextEntityItem[]
  tables?: ContextTableItem[]
  turn_context: DecisionTurnContext | null
  experimental_enabled: boolean
}

export interface WorksheetParameter {
  key: string
  label: string
  unit: string
  value: number
  provenance: 'measured' | 'assumption'
  source: string
  range: [number, number]
  dimension?: string
  note?: string
  evidence_grade?: CausalGrade
  evidence_source?: string | null
  distribution?: Record<string, unknown> | null
  distribution_source?: 'history' | 'forecast' | 'ai_assumption' | 'user_defined'
  distribution_note?: string
}

export interface WorksheetObjective {
  key: string
  label: string
  unit?: string
  direction: 'maximize' | 'minimize'
  weight: number
}

export interface OptionFeasibility {
  feasible: boolean
  violations: string[]
}

export interface PlausibilityFinding {
  rule_pack: string
  code: string
  severity: 'info' | 'warning' | 'error'
  option_id?: string | null
  metric_key?: string | null
  message: string
}

export interface WorksheetBuildFailure {
  stage: 'initial_generate' | 'repair_retry' | 'validation' | 'unexpected'
  reason: string
  retryable: boolean
  model_id?: string | null
  failed_at: string
  elapsed_ms?: number | null
  draft_excerpt?: string | null
}

export interface Worksheet {
  worksheet_id: string
  problem: string
  source_problem?: string
  turn_id?: string | null
  turn_summary?: {
    turn_id?: string
    question?: string
    root_question?: string
    query_count?: number
    tables?: string[]
  } | null
  build_status?: 'ready' | 'failed'
  build_failure?: WorksheetBuildFailure | null
  template_mode?: boolean
  parameters: WorksheetParameter[]
  unused_measured_parameters?: WorksheetParameter[]
  options: OptionDef[]
  formulas: Record<string, string>
  objectives?: WorksheetObjective[]
  hard_constraints?: string[]
  part_of?: Record<string, string[]>
  ranking_mode?: RankingMode
  problem_shape?: 'compare_options' | 'combinatorial'
  degraded_from_combinatorial?: boolean
  outcome_key: string
  ui_metrics: UiMetricSpec[]
  notes: string[]
  generated_by: 'llm' | 'deterministic'
  promoted_model_id?: string | null
  owner_key?: string | null
  created_at: string
  updated_at: string
}

export interface TornadoBar {
  param_key: string
  param_label: string
  unit: string
  provenance: 'measured' | 'assumption'
  low_value: number
  high_value: number
  low_outcome: number
  high_outcome: number
  spread: number
  flips_winner: boolean
  winner_at_low: string
  winner_at_high: string
}

export interface BreakEven {
  param_key: string
  param_label: string
  unit: string
  option_id: string
  vs_option_id: string
  threshold: number
  direction: 'above' | 'below'
  kind?: 'vs_baseline' | 'rank_flip'
  summary: string
}

export interface DecisiveAssumption {
  param_key: string
  param_label: string
  source: string
  flips_winner: boolean
  spread: number
  hint: string
  evidence_grade?: CausalGrade
  correlation_warning?: string | null
}

export interface ExploreResult {
  worksheet_id: string
  build_status?: 'ready' | 'failed'
  template_mode?: boolean
  outcome_key: string
  outcome_label: string
  outcome_unit: string
  outcome_direction?: 'maximize' | 'minimize'
  objectives?: WorksheetObjective[]
  ranking_mode?: RankingMode
  per_option: Record<string, Record<string, number>>
  feasibility?: Record<string, OptionFeasibility>
  scores?: Record<string, number | null>
  pareto_option_ids?: string[]
  best_option_id: string | null
  baseline_option_id: string | null
  no_feasible_option?: boolean
  no_feasible_improvement?: boolean
  tornado: TornadoBar[]
  break_even: BreakEven[]
  decisive_assumptions: DecisiveAssumption[]
  plausibility_findings?: PlausibilityFinding[]
  unused_measured_keys?: string[]
  economic_warnings: string[]
}

export interface WorksheetSimulationResult {
  worksheet_id: string
  trials: number
  seed: number
  elapsed_ms: number
  outcome_key: string
  outcome_label: string
  outcome_unit: string
  outcome_direction: 'maximize' | 'minimize'
  ranking_mode: RankingMode
  win_probability_by_option: Record<string, number>
  breach_probability_by_option: Record<string, number>
  percentiles_by_option: Record<string, { p10: number; p50: number; p90: number; mean?: number }>
  perturbed_parameters: Array<{
    key: string
    label: string
    provenance: 'measured' | 'assumption'
    kind: 'triangular' | 'normal' | 'uniform'
    low: number
    high: number
    mode?: number | null
    mean?: number | null
    std?: number | null
    distribution_source?: 'history' | 'forecast' | 'ai_assumption' | 'user_defined'
    distribution_note?: string
  }>
  ai_assumption_param_count?: number
  history_param_count?: number
  forecast_param_count?: number
  assumptions_note: string
}

export interface WorksheetPayload {
  worksheet: Worksheet
  evaluation: ExploreResult
}

export interface PromotionBindingSuggestion {
  param_key: string
  param_label: string
  param_unit?: string
  param_dimension?: string
  param_role: FactRoleKind
  binding: string
  metric_key: string
  metric_name: string
  metric_unit?: string
  metric_dimension?: string
  dimension_ok: boolean
  confidence: 'high' | 'medium' | 'low' | string
  already_bound: boolean
  recommended: boolean
  reason: string
}

export interface PromotionUnmatchedParam {
  param_key: string
  param_label: string
  param_role: FactRoleKind
  reason: string
}

export interface PromotionConstraintSuggestion {
  expr: string
  reason: string
  existing: boolean
}

export interface WorksheetPromotionSuggestion {
  worksheet_id: string
  generated_by: 'llm' | 'deterministic'
  title: string
  industry: string
  approver_role: string
  suggested_bindings: PromotionBindingSuggestion[]
  unmatched_params: PromotionUnmatchedParam[]
  suggested_hard_constraints: PromotionConstraintSuggestion[]
  summary: string
}

export interface DecisionOption {
  option_id: string
  summary: string
  is_baseline: boolean
  feasible: boolean
  constraint_violations: string[]
  projected_metrics: Record<string, number>
  metric_deltas_vs_baseline?: Record<string, number>
  weighted_score?: number | null
  pareto_rank?: number | null
  strategy_tag?: string | null
  trade_offs: string[]
  action_params?: Record<string, unknown>
  action_plan?: Array<Record<string, unknown>>
  resource_claims?: Array<Record<string, unknown>>
}

export interface DecisionAssumption {
  key: string
  label?: string
  value: unknown
  editable?: boolean
  range?: [number, number] | number[] | null
  causal_grade?: CausalGrade
  note?: string
}

export interface DecisionEvidenceRef {
  claim: string
  source: string
  snapshot_time: string
  formula_or_query?: string
  artifact_alias?: string | null
  artifact_sha256?: string | null
  causal_grade?: CausalGrade
}

export interface DecisionMissingInput {
  field: string
  reason: string
  acquisition_hint?: string
  required?: boolean
  owner_role?: string | null
}

export interface DecisionStageTrace {
  stage: number
  name: string
  gate: string
  status: 'passed' | 'blocked' | 'skipped'
  detail?: string
  elapsed_ms?: number
}

export interface DecisionPreflightCheck {
  item: number | string
  code?: string
  passed: boolean
  message: string
}

export interface DecisionEconomicAudit {
  passed: boolean
  magnitude_anomaly?: boolean
  anomaly_cause?: 'none' | 'unit_mismatch' | 'optimistic_assumption_or_scale_mismatch' | string
  anomalous_option_ids?: string[]
  diagnostic_hints?: string[]
  summary?: string
  findings: Array<{
    code?: string
    severity: 'warning' | 'error' | string
    option_id?: string | null
    metric_key?: string | null
    message: string
    recommendation?: string
  }>
}

export interface DecisionSimulationSummary {
  engine: string
  seed?: number | null
  evaluations: number
  mc_trials?: number
  vectorized?: boolean
  feasible_count: number
  pareto_count: number
  budget_exhausted: boolean
  elapsed_ms: number
  breach_probability_by_option?: Record<string, number>
  win_probability_by_option?: Record<string, number>
  percentiles_by_option?: Record<string, Record<string, Record<string, number>>>
  tornado_sensitivity?: Array<Record<string, unknown>>
  safety_margins?: Array<{
    option_id: string
    variable: string
    label?: string
    summary?: string
    max_drift_pct?: number | null
  }>
}

export interface L3GuardrailResult {
  expression: string
  passed: boolean
  slack?: number | null
  detail?: string
}

export interface DecisionOutput {
  decision_id: string
  request_id: string
  decision_domain: string
  session_id?: string | null
  run_id?: string | null
  manifest_hash?: string | null
  status: DecisionStatus
  autonomy_level: AutonomyLevel
  requested_autonomy?: AutonomyLevel | null
  max_autonomy?: AutonomyLevel | null
  autonomy_downgrade_reason?: string | null
  l3_guardrail_results?: L3GuardrailResult[]
  governance_tier?: 'sandbox' | 'governed'
  economic_audit?: DecisionEconomicAudit | null
  dimensional_checks?: Array<{ expr: string; severity: string; message: string }>
  causal_advisories?: string[]
  method_used?: {
    method_id: string
    version?: string
    execution_engine: string
    policy_version?: string
  } | null
  recommended_option_id?: string | null
  baseline_option_id?: string | null
  options: DecisionOption[]
  assumptions: DecisionAssumption[]
  sensitivity_matrix?: Record<string, unknown> | null
  simulation_summary?: DecisionSimulationSummary | null
  evidence_refs: DecisionEvidenceRef[]
  missing_inputs: DecisionMissingInput[]
  refusal_reason?: string | null
  contention_warnings?: Array<Record<string, unknown>>
  hitl_required: boolean
  required_approver_role?: string | null
  approver_groups?: string[]
  approval_policy?: 'any' | 'all'
  execution_environment?: 'ledger_only' | 'simulated' | 'live'
  rollback_or_followup?: string | null
  as_of_timestamp?: string
  valid_until?: string
  fact_fingerprint?: string | null
  fact_sources?: Record<string, FactSourceKind>
  data_basis?: DataBasisKind
  example_fact_keys?: string[]
  measured_fact_count?: number
  assumption_fact_count?: number
  shadow_mode?: boolean
  preflight_checks: DecisionPreflightCheck[]
  stage_trace: DecisionStageTrace[]
  ui_schema?: {
    primary_metrics?: UiMetricSpec[]
    visual_plugin?: string | null
    [k: string]: unknown
  }
  created_at?: string
}

export interface DriftReport {
  decision_id: string
  option_id: string
  projected_metrics: Record<string, number>
  actual_metrics: Record<string, number>
  metric_drifts: Record<
    string,
    {
      projected: number | null
      actual: number
      absolute_drift: number | null
      relative_drift: number | null
    }
  >
  max_abs_relative_drift: number
  drifted: boolean
  drift_threshold: number
  observed_at: string
}

export interface DecisionRecord {
  decision_id: string
  request_id?: string
  model_id?: string
  model_version?: string
  method_id?: string
  decision_domain: string
  trigger_event: string
  status: DecisionStatus
  autonomy_level: AutonomyLevel
  recommended_option_id?: string | null
  chosen_option_id?: string | null
  approval_task_id?: string | null
  approval_status: ApprovalStatus | string
  approval_submitted_by?: string | null
  approval_submitted_at?: string | null
  approval_resolved_by?: string | null
  approval_resolved_at?: string | null
  approval_comment?: string | null
  override_applied?: boolean
  override_reason_code?: string | null
  override_reason_note?: string | null
  execution_state?: string | null
  execution?: Record<string, unknown> | null
  default_review_days?: number
  review_at?: string | null
  outcome_due_at?: string | null
  outcome_metric_bindings?: Record<string, string>
  owner_key?: string | null
  run_id?: string | null
  manifest_hash?: string | null
  request?: Record<string, unknown>
  output?: DecisionOutput
  outcome?: {
    actual_metrics: Record<string, number>
    observed_at: string
    notes?: string
    actor?: string
    evidence_refs?: DecisionEvidenceRef[]
    drift_report?: DriftReport
  } | null
  drift_report?: DriftReport | null
  created_at: string
  updated_at?: string
}

export interface DecisionExecutionReceipt {
  action_record_id?: string | null
  capability: string
  args?: Record<string, unknown>
  rollback_capability?: string | null
  state: string
  connector_mode?: string
  environment?: string
  idempotency_key?: string
  payload_hash?: string
  simulated?: boolean
  is_compensation?: boolean
  compensated_idempotency_key?: string
  error?: string | null
  summary?: string
}

export interface DecisionExecutionResult {
  decision_id: string
  option_id?: string | null
  state: string
  autonomy_level: AutonomyLevel
  shadow_mode?: boolean
  override_applied?: boolean
  override_reason_code?: OverrideReasonCode | null
  override_note?: string
  task_id?: string | null
  action_receipts?: DecisionExecutionReceipt[]
  idempotency_key?: string | null
  message?: string
  summary?: string
  executed_at?: string
}

export interface CalibrationProposal {
  proposal_id: string
  method_id: string
  category: 'override_pattern' | 'metric_drift' | 'assumption_bias'
  severity: 'info' | 'warning' | 'high'
  title: string
  evidence_count: number
  summary: string
  suggested_change: Record<string, unknown>
  requires_human_approval?: boolean
}

export interface ModelPerformanceReport {
  model_id: string
  version: string
  title: string
  total_decisions: number
  total_executed: number
  total_overridden: number
  override_rate: number
  outcome_count: number
  total_drifted: number
  sufficient_samples: boolean
  min_outcome_samples: number
  status_message: string
  median_drift_by_metric: Record<string, { count: number; median_relative_drift: number; mean_relative_drift: number }>
  override_breakdown: Record<string, number>
  proposals: CalibrationProposal[]
}

export interface PolicyReplayReport {
  replay_id: string
  source_method_id?: string | null
  target_method_id?: string | null
  policy_overrides: Record<string, unknown>
  cases_evaluated: number
  cases_changed: number
  flip_rate: number
  status_transitions: Record<string, number>
  aggregate_metric_deltas: Record<string, number>
  newly_blocked_loss_cases: number
  cases: Array<{
    decision_id: string
    request_id: string
    original_status: DecisionStatus
    replayed_status: DecisionStatus
    original_recommended?: string | null
    replayed_recommended?: string | null
    changed: boolean
    metric_deltas: Record<string, number>
    had_negative_actual_outcome?: boolean | null
  }>
  created_at: string
}

export interface DecisionSubmitApprovalResult {
  decision_id: string
  approval_task_id: string | null
  approval_status: ApprovalStatus | string
  chosen_option_id: string
  override_applied?: boolean
  summary: string
}

export interface DecisionMethodDescriptor {
  method_id: string
  version: string
  decision_domain: string
  label: string
  description: string
  execution_engine: string
  default_autonomy_level: AutonomyLevel
  default_ttl_seconds: number
  fact_schema: Record<string, unknown>
  policy_schema: Record<string, unknown>
  tunable_params: Array<Record<string, unknown>>
  stress_distributions: Array<Record<string, unknown>>
  golden_cases: Array<Record<string, unknown>>
  ui_schema: Record<string, unknown>
}

export interface DecisionSummaryPendingItem {
  decision_id: string
  trigger_event: string
  model_id: string
  model_title: string
  chosen_option_id?: string | null
  recommended_option_id?: string | null
  autonomy_level: AutonomyLevel
  approval_task_id?: string | null
  created_at: string
  updated_at: string
}

export interface DecisionSummaryDriftedItem {
  decision_id: string
  trigger_event: string
  model_id: string
  model_title: string
  max_abs_relative_drift: number
  updated_at: string
}

export interface DecisionSummaryRiskAssumption {
  worksheet_id: string
  problem: string
  param_key: string
  param_label: string
  evidence_grade?: CausalGrade
  flips_winner: boolean
  correlation_warning?: string | null
  note?: string
}

export interface DecisionSummaryModelOverride {
  model_id: string
  title: string
  total_decisions: number
  executed_count: number
  override_count: number
  override_rate: number
  outcome_count: number
  drifted_count: number
}

export interface DecisionSummaryReport {
  generated_at: string
  month: string
  total_decisions: number
  total_worksheets: number
  pending_approvals_count: number
  pending_approvals: DecisionSummaryPendingItem[]
  approved_this_month_count: number
  executed_this_month_count: number
  drifted_count: number
  drifted_decisions: DecisionSummaryDriftedItem[]
  high_risk_assumptions_count: number
  high_risk_assumptions: DecisionSummaryRiskAssumption[]
  model_override_rates: DecisionSummaryModelOverride[]
}

export interface DecisionPolicyVersion {
  policy_version: string
  method_id: string
  policy_overrides: Record<string, unknown>
  assumptions_override: Record<string, unknown>
  published_by: string
  published_at: string
  note: string
  source_replay_id?: string | null
  active: boolean
  rolled_back_from?: string | null
}

export interface FactGroundingResult {
  facts: Record<string, unknown>
  fact_timestamps: Record<string, string>
  evidence_refs: Array<Record<string, unknown>>
  ontology_hard_constraints: string[]
  ontology_freshness_ttl?: number | null
  unresolved_refs: Array<{ ref: string; reason: string }>
  grounded_count: number
}

export interface PlatformJobItem {
  job_id: string
  kind: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  owner?: string | null
  visibility?: 'private' | 'shared'
  dedupe_key?: string | null
  href: string
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  source_id?: string | null
  meta: Record<string, unknown>
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at: string
}

export interface BackgroundTaskSummaryItem {
  id: string
  source: string
  category: string
  kind: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  href: string
  cancellable: boolean
  cancel_endpoint?: string | null
}

export interface DecisionJobItem {
  job_id: string
  kind: 'evaluate' | 'replay' | 'trigger_fire'
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  owner?: string | null
  stream_session_id: string
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  decision_id?: string | null
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at: string
}

export class HarnessApiError extends Error {
  readonly status: number
  readonly code?: string
  readonly detail: string
  readonly body?: unknown

  constructor(status: number, detail: string, opts?: { code?: string; body?: unknown }) {
    super(`HTTP ${status}: ${detail}`)
    this.name = 'HarnessApiError'
    this.status = status
    this.detail = detail
    this.code = opts?.code
    this.body = opts?.body
  }
}

export interface DiagnosticItem {
  code: string
  severity: 'error' | 'warning' | 'info'
  source: 'sqlcheck' | 'coverage' | 'caliber' | 'evidence' | 'claims' | 'governance'
  message: string
  for_model?: string
  target?: string | null
  detail?: Record<string, unknown>
}

export interface CaliberProof {
  status: 'equivalent_proven' | 'caliber_direct' | 'related_caliber' | 'ad_hoc_reasoning' | 'divergent'
  metric_key?: string | null
  metric_name?: string | null
  compiled_sql?: string | null
  diffs: Array<{ aspect: string; text: string; query?: unknown; caliber?: unknown }>
  summary: string
}

export interface EvidenceEntry {
  kind: 'query' | 'analysis' | 'metric' | 'knowledge' | 'attribution_tree' | 'tool'
  alias: string
  artifact?: string
  schema_artifact?: string
  source?: string
  sql?: string
  columns?: string[]
  row_count?: number
  truncated?: boolean
  elapsed_ms?: number
  caliber_proof?: CaliberProof | null
  zero_columns?: string[]
  op?: string
  verdict?: string
  metric_key?: string
  metric_name?: string
  enriched_events?: string[]
  pruned_background_events?: string[]
}

export interface AttributionTree {
  alias: string
  artifact?: string
  kind: 'attribution_tree'
  mode: HarnessMode
  metric_key: string
  metric_name: string
  datasource: string
  base_period: string
  target_period: string
  time_grain: string
  verdict: 'normal_fluctuation' | 'partial_target_halted' | 'attributed' | 'localized_without_events'
  epistemic_tier: string
  epistemic_notice: string
  used_unconfirmed_topology: boolean
  unconfirmed_items: string[]
  pending_proposed_count: number
  stages: {
    l0_gate: Record<string, unknown>
    l1_factors: Record<string, unknown>
    l2_entities: Record<string, unknown>
    l3_topology_events: Record<string, unknown>
  }
  evidence_refs: string[]
}

export interface PermissionRequest {
  id: string
  session_id: string
  turn_id?: string | null
  category: string
  tool_name: string
  summary: string
  arguments: Record<string, unknown>
  status: 'pending' | 'approved_once' | 'approved_always' | 'rejected'
  created_at: string
  resolved_at?: string | null
  note?: string
}

export interface SolidifiedWorkflow {
  workflow_id: string
  name: string
  graph_hash: string
  nodes_count: number
  metrics_count: number
  lint_valid: boolean
  lint_issues: Array<{ level: string; message: string; node_id?: string | null }>
  studio_path: string
}

export interface HarnessTurn {
  id: string
  run_id: string
  kind: 'primary' | 'subagent' | 'attribution'
  subagent?: string
  mode: HarnessMode
  prompt: string
  raw_source?: string
  answer: string
  tier: IssuanceTier
  stats?: Record<string, number>
  diagnostics: DiagnosticItem[]
  caliber_matches?: Record<string, CaliberProof>
  attribution_tree?: AttributionTree | null
  reconciliation?: {
    compared: boolean
    dialect?: string
    primary_alias?: string
    blind_alias?: string
    primary_sql?: string
    blind_sql?: string
    sql_equivalent?: boolean
    values_equal?: boolean
    differences?: Array<{ aspect: string; text: string }>
  }
  tool_trace?: Array<{ call_id: string; tool: string; args: Record<string, unknown>; ok: boolean; error?: string }>
  repairs_attempted?: number
  seal?: {
    run_id: string
    doc_artifact: string
    manifest_hash: string
    manifest_seq: number
    tier: IssuanceTier
    sealed_at: string
  }
  created_at: string
}

export interface HarnessSessionSummary {
  id: string
  title: string
  mode: HarnessMode
  status: string
  turns_count: number
  evidence_count: number
  latest_tier?: IssuanceTier | null
  latest_run_id?: string | null
  parent_session_id?: string | null
  solidified_workflows: SolidifiedWorkflow[]
  created_at: string
  updated_at: string
}

export interface HarnessSession extends HarnessSessionSummary {
  workspace_root: string
  config_path?: string | null
  config: Record<string, unknown>
  evidence_catalog: Record<string, EvidenceEntry>
  turns: HarnessTurn[]
  pending_permissions?: PermissionRequest[]
  latest_manifest_hash?: string | null
}

export interface HarnessEvent {
  seq: number
  type: string
  session_id: string
  turn_id?: string | null
  run_id?: string | null
  ts: string
  data: Record<string, unknown>
}

export interface HarnessToolDescriptor {
  name: string
  description: string
  category: string
  source: 'builtin' | 'analysis' | 'custom' | 'http' | 'plugin'
  parameters: Record<string, unknown>
  record_evidence?: boolean
  metadata?: Record<string, unknown>
}

export interface WebhookItem {
  id: string
  url: string
  events: string[]
  has_secret: boolean
  enabled: boolean
  allow_private: boolean
  description: string
  created_at: string
  updated_at: string
}

export interface WebhookDelivery {
  id: string
  webhook_id: string
  event_type: string
  session_id: string
  url: string
  ok: boolean
  status_code?: number | null
  attempts: number
  latency_ms: number
  error?: string | null
  created_at: string
}

export interface HarnessStatus {
  version: string
  workspace_root: string
  config_path?: string | null
  config: Record<string, unknown>
  modes: Array<{ name: HarnessMode; label: string; description: string }>
  subagents: Array<{ name: string; label: string; description: string }>
  pending_permissions: PermissionRequest[]
  sessions_count: number
  tools_count?: number
  webhooks_count?: number
  protocols?: Record<string, string>
}

export interface HarnessClientOptions {
  baseUrl?: string
  /** Optional AgentLab Access Key (`agl_...`) or standalone Harness Bearer token */
  apiKey?: string
  headers?: Record<string, string>
  fetchImpl?: typeof fetch
  timeoutMs?: number
  maxRetries?: number
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

export function createHarnessClient(options: HarnessClientOptions = {}) {
  const baseUrl = (options.baseUrl ?? '').replace(/\/$/, '')
  const fetchFn = options.fetchImpl ?? fetch
  const timeoutMs = options.timeoutMs ?? 180_000
  const maxRetries = Math.max(0, options.maxRetries ?? 2)
  const baseHeaders: Record<string, string> = {
    'X-AgentLab-Request': '1',
    ...(options.apiKey ? { Authorization: `Bearer ${options.apiKey}` } : {}),
    ...(options.headers ?? {}),
  }

  async function rawRequest(path: string, init: RequestInit = {}): Promise<Response> {
    const method = (init.method ?? 'GET').toUpperCase()
    const mergedHdrs = {
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...baseHeaders,
      ...((init.headers as Record<string, string>) ?? {}),
    }
    const hasIdem = Object.keys(mergedHdrs).some((k) => k.toLowerCase() === 'idempotency-key')
    const effectiveRetries = method === 'GET' || method === 'HEAD' || method === 'OPTIONS' || hasIdem ? maxRetries : 0
    let attempt = 0
    while (true) {
      const controller = init.signal ? undefined : new AbortController()
      const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : undefined
      try {
        const res = await fetchFn(`${baseUrl}${path}`, {
          ...init,
          ...(options.apiKey ? {} : { credentials: 'same-origin' as RequestCredentials }),
          signal: init.signal ?? controller?.signal,
          headers: mergedHdrs,
        })
        if ((res.status === 429 || res.status === 502 || res.status === 503 || res.status === 504) && attempt < effectiveRetries) {
          const retryAfter = Number(res.headers.get('retry-after'))
          const waitMs = Number.isFinite(retryAfter) && retryAfter > 0 ? Math.min(retryAfter * 1000, 5000) : Math.min(300 * 2 ** attempt, 3000)
          attempt += 1
          await sleep(waitMs)
          continue
        }
        if (!res.ok) {
          let detail = `${res.status} ${res.statusText}`
          let code: string | undefined
          let body: unknown
          try {
            body = await res.json()
            if (body && typeof body === 'object') {
              const b = body as { detail?: string; message?: string; code?: string }
              detail = b.detail || b.message || detail
              code = b.code
            }
          } catch {
            // ignore JSON parse failure
          }
          throw new HarnessApiError(res.status, detail, { code, body })
        }
        return res
      } catch (err) {
        if (err instanceof HarnessApiError || init.signal?.aborted || controller?.signal.aborted || attempt >= effectiveRetries) {
          throw err
        }
        attempt += 1
        await sleep(Math.min(250 * 2 ** attempt, 2000))
      } finally {
        if (timer) clearTimeout(timer)
      }
    }
  }

  async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
    const res = await rawRequest(path, init)
    return (await res.json()) as T
  }

  async function requestText(path: string, init: RequestInit = {}): Promise<string> {
    const res = await rawRequest(path, init)
    return await res.text()
  }

  async function* parseSseStream(res: Response): AsyncGenerator<HarnessEvent, void, undefined> {
    if (!res.body) {
      throw new HarnessApiError(res.status, 'Stream body is empty')
    }
    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    while (true) {
      const { value, done } = await reader.read()
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true })
      const normalized = buffer.replace(/\r\n/g, '\n')
      const blocks = normalized.split('\n\n')
      buffer = done ? '' : (blocks.pop() ?? '')
      for (const block of blocks) {
        if (!block.trim()) continue
        let evType = 'message'
        const dataLines: string[] = []
        for (const rawLine of block.split('\n')) {
          const line = rawLine.trimEnd()
          if (line.startsWith('event:')) evType = line.slice(6).trim()
          else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
        }
        if (dataLines.length > 0) {
          const parsed = JSON.parse(dataLines.join('\n')) as HarnessEvent
          if (!parsed.type) parsed.type = evType
          yield parsed
        }
      }
      if (done) break
    }
  }

  const sessions = {
    list: (limit = 50) =>
      requestJson<{ sessions: HarnessSessionSummary[] }>(`/api/harness/sessions?limit=${limit}`),
    create: (input: {
      title?: string
      mode?: HarnessMode
      model?: Record<string, unknown>
      permissions?: Record<string, string>
      workspace_dir?: string
    } = {}) =>
      requestJson<HarnessSession>('/api/harness/sessions', {
        method: 'POST',
        body: JSON.stringify(input),
      }),
    get: (sessionId: string) =>
      requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`),
    update: (
      sessionId: string,
      patch: { mode?: HarnessMode; title?: string; model?: Record<string, unknown>; permissions?: Record<string, string> },
    ) =>
      requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'PATCH',
        body: JSON.stringify(patch),
      }),
    delete: (sessionId: string) =>
      requestJson<{ deleted: boolean; session_id: string }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'DELETE',
      }),
    fork: (sessionId: string, title?: string) =>
      requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/fork`, {
        method: 'POST',
        body: JSON.stringify({ title }),
      }),
    cancel: (sessionId: string) =>
      requestJson<{ session_id: string; cancelled: boolean }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/cancel`, {
        method: 'POST',
      }),
    compact: (sessionId: string, keepRecent = 4) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/compact`, {
        method: 'POST',
        body: JSON.stringify({ keep_recent: keepRecent }),
      }),
    export: (sessionId: string) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/export`),
    import: (archive: Record<string, unknown>, preserveId = false) =>
      requestJson<HarnessSession>('/api/harness/sessions/import', {
        method: 'POST',
        body: JSON.stringify({ ...archive, preserve_id: preserveId }),
      }),
    runTurn: (sessionId: string, prompt: string, mode?: HarnessMode) =>
      requestJson<HarnessTurn>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/turns`, {
        method: 'POST',
        body: JSON.stringify({ prompt, mode, stream: false }),
      }),
    async *streamTurn(
      sessionId: string,
      prompt: string,
      opts: { mode?: HarnessMode; interactivePermissions?: boolean; signal?: AbortSignal } = {},
    ): AsyncGenerator<HarnessEvent, void, undefined> {
      const res = await rawRequest(`/api/harness/sessions/${encodeURIComponent(sessionId)}/turns`, {
        method: 'POST',
        signal: opts.signal,
        body: JSON.stringify({
          prompt,
          mode: opts.mode,
          stream: true,
          interactive_permissions: opts.interactivePermissions ?? true,
        }),
      })
      yield* parseSseStream(res)
    },
    events: (sessionId: string, afterSeq = 0) =>
      requestJson<{ session_id: string; events: HarnessEvent[] }>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/events?after_seq=${afterSeq}&follow=false`,
      ),
    async *streamEvents(
      sessionId: string,
      opts: { afterSeq?: number; signal?: AbortSignal } = {},
    ): AsyncGenerator<HarnessEvent, void, undefined> {
      const res = await rawRequest(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/events?after_seq=${opts.afterSeq ?? 0}&follow=true`,
        { signal: opts.signal },
      )
      yield* parseSseStream(res)
    },
    query: (sessionId: string, body: { datasource: string; sql: string; direct_metric_key?: string }) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/query`, {
        method: 'POST',
        body: JSON.stringify(body),
      }),
    invokeTool: (
      sessionId: string,
      toolName: string,
      argumentsObj: Record<string, unknown> = {},
      interactivePermissions = false,
    ) =>
      requestJson<Record<string, unknown>>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/tools/${encodeURIComponent(toolName)}`,
        {
          method: 'POST',
          body: JSON.stringify({ arguments: argumentsObj, interactive_permissions: interactivePermissions }),
        },
      ),
    replyPermission: (sessionId: string, requestId: string, decision: PermissionDecision, note = '') =>
      requestJson<PermissionRequest>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/permissions/${encodeURIComponent(requestId)}`,
        {
          method: 'POST',
          body: JSON.stringify({ decision, note }),
        },
      ),
    listEvidence: (sessionId: string) =>
      requestJson<{ session_id: string; count: number; entries: Record<string, EvidenceEntry> }>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/evidence`,
      ),
    getEvidence: (sessionId: string, alias: string) =>
      requestJson<{
        session_id: string
        alias: string
        entry: EvidenceEntry
        snapshot?: {
          columns: string[]
          rows: unknown[][]
          row_count: number
          sql: string
          source: string
          elapsed_ms: number
        }
        sha256_verified: boolean
      }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/evidence/${encodeURIComponent(alias)}`),
    triggerSubagent: (sessionId: string, subagentName: string, task?: string, opts: { background?: boolean } = {}) =>
      requestJson<HarnessTurn | PlatformJobItem>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(subagentName)}${opts.background ? '?background=true' : ''}`,
        {
          method: 'POST',
          body: JSON.stringify({ task }),
        },
      ),
    attribute: (
      sessionId: string,
      body: {
        metric_key: string
        target_period?: string
        base_period?: string
        date_from?: string
        date_to?: string
        time_grain?: string
        max_object_hops?: number
        force_drill?: boolean
        mode?: HarnessMode
      },
      opts: { background?: boolean } = {},
    ) =>
      requestJson<HarnessTurn | PlatformJobItem>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/attribute${opts.background ? '?background=true' : ''}`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        },
      ),
    solidify: (sessionId: string, body: { name?: string; description?: string; report_template?: string } = {}) =>
      requestJson<SolidifiedWorkflow>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/solidify`, {
        method: 'POST',
        body: JSON.stringify(body),
      }),
    verify: (sessionId: string) =>
      requestJson<{
        session_id: string
        sealed: boolean
        ok: boolean
        run_id?: string
        artifacts_total?: number
        artifacts_corrupted?: string[]
        manifest?: { ok: boolean; message: string; events: number; sealed_at: number }
      }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/verify`),
    bundleHtml: (sessionId: string) =>
      requestText(`/api/harness/sessions/${encodeURIComponent(sessionId)}/bundle.html`),
    proof: (sessionId: string) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/proof.json`),
    bundleUrl: (sessionId: string) => `${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/bundle.html`,
    proofUrl: (sessionId: string) => `${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/proof.json`,
  }

  return {
    tally: createTallyClient(requestJson),
    status: () => requestJson<HarnessStatus>('/api/harness/status'),
    capabilities: () => requestJson<Record<string, unknown>>('/api/harness/capabilities'),

    async ask(
      prompt: string,
      opts: { sessionId?: string; mode?: HarnessMode; title?: string } = {},
    ): Promise<HarnessTurn & { session_id: string }> {
      let sid = opts.sessionId
      if (!sid) {
        const created = await sessions.create({ title: opts.title, mode: opts.mode ?? 'governed' })
        sid = created.id
      }
      const turn = await sessions.runTurn(sid, prompt, opts.mode)
      return { ...turn, session_id: sid }
    },

    workspace: {
      init: (directory?: string, name?: string) =>
        requestJson<Record<string, unknown>>('/api/harness/workspace/init', {
          method: 'POST',
          body: JSON.stringify({ directory, name }),
        }),
      sync: (directory?: string) =>
        requestJson<Record<string, unknown>>('/api/harness/workspace/sync', {
          method: 'POST',
          body: JSON.stringify({ directory }),
        }),
      export: (directory?: string) =>
        requestJson<Record<string, unknown>>('/api/harness/workspace/export', {
          method: 'POST',
          body: JSON.stringify({ directory }),
        }),
    },

    sessions,

    tools: {
      list: () => requestJson<{ count: number; tools: HarnessToolDescriptor[] }>('/api/harness/tools'),
    },

    permissions: {
      list: (opts: { sessionId?: string; status?: 'pending' | 'all'; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.sessionId) qs.set('session_id', opts.sessionId)
        if (opts.status) qs.set('status', opts.status)
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; permissions: PermissionRequest[] }>(`/api/harness/permissions${suffix}`)
      },
    },

    datasources: {
      list: () => requestJson<{ count: number; datasources: Array<Record<string, unknown>> }>('/api/harness/datasources'),
      create: (
        body: {
          name: string
          kind?: string
          database?: string
          host?: string
          port?: number
          username?: string
          password?: string
          description?: string
          readonly?: boolean
          mask_columns?: string[]
          introspect?: boolean
        },
        opts: { backgroundIntrospect?: boolean } = {},
      ) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/datasources${opts.backgroundIntrospect ? '?background_introspect=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
    },

    calibers: {
      list: () =>
        requestJson<{ metrics: Array<Record<string, unknown>>; caliber_workflows: Array<Record<string, unknown>> }>(
          '/api/harness/calibers',
        ),
      prove: (body: { sql: string; datasource?: string; metric_key?: string }) =>
        requestJson<Record<string, unknown>>('/api/harness/calibers/prove', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      export: (format: 'osi' | 'metricflow_yaml' = 'osi') =>
        format === 'metricflow_yaml'
          ? requestText(`/api/harness/calibers/export?format=${format}`)
          : requestJson<Record<string, unknown>>(`/api/harness/calibers/export?format=${format}`),
    },

    workflows: {
      list: (limit = 50) =>
        requestJson<{ count: number; workflows: Array<Record<string, unknown>> }>(`/api/harness/workflows?limit=${limit}`),
      lint: (workflowId: string, level: 'published' | 'governed' = 'governed') =>
        requestJson<Record<string, unknown>>(`/api/harness/workflows/${encodeURIComponent(workflowId)}/lint`, {
          method: 'POST',
          body: JSON.stringify({ level }),
        }),
      run: (workflowId: string, body: { inputs?: Record<string, unknown>; run_class?: 'formal' | 'exploratory' } = {}) =>
        requestJson<Record<string, unknown>>(`/api/harness/workflows/${encodeURIComponent(workflowId)}/run`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
    },

    webhooks: {
      list: () => requestJson<{ count: number; webhooks: WebhookItem[] }>('/api/harness/webhooks'),
      register: (body: {
        url: string
        events?: string[]
        secret?: string
        enabled?: boolean
        allow_private?: boolean
        description?: string
      }) =>
        requestJson<WebhookItem>('/api/harness/webhooks', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      delete: (webhookId: string) =>
        requestJson<{ deleted: boolean; id: string }>(`/api/harness/webhooks/${encodeURIComponent(webhookId)}`, {
          method: 'DELETE',
        }),
      deliveries: (webhookId: string, limit = 50) =>
        requestJson<{ webhook_id: string; count: number; deliveries: WebhookDelivery[] }>(
          `/api/harness/webhooks/${encodeURIComponent(webhookId)}/deliveries?limit=${limit}`,
        ),
    },

    runs: {
      verify: (runId: string) =>
        requestJson<Record<string, unknown>>(`/api/harness/runs/${encodeURIComponent(runId)}/verify`),
      proof: (runId: string) =>
        requestJson<Record<string, unknown>>(`/api/harness/runs/${encodeURIComponent(runId)}/proof.json`),
      bundleHtml: (runId: string) =>
        requestText(`/api/harness/runs/${encodeURIComponent(runId)}/bundle.html`),
      bundleUrl: (runId: string) => `${baseUrl}/api/harness/runs/${encodeURIComponent(runId)}/bundle.html`,
      proofUrl: (runId: string) => `${baseUrl}/api/harness/runs/${encodeURIComponent(runId)}/proof.json`,
    },

    diagnostics: {
      checkSql: (datasource: string, sql: string) =>
        requestJson<{
          has_errors: boolean
          diagnostics: DiagnosticItem[]
          caliber_proof?: CaliberProof | null
        }>('/api/harness/diagnostics/sql', {
          method: 'POST',
          body: JSON.stringify({ datasource, sql }),
        }),
      verifyDraft: (draft: string, sessionId?: string, mode: HarnessMode = 'governed') =>
        requestJson<{
          tier: IssuanceTier
          markdown: string
          diagnostics: DiagnosticItem[]
          needs_repair: boolean
          repair_prompt: string
        }>('/api/harness/diagnostics/draft', {
          method: 'POST',
          body: JSON.stringify({ draft, session_id: sessionId, mode }),
        }),
    },

    ontology: {
      inspect: (includeProposed = true) =>
        requestJson<Record<string, unknown>>(`/api/harness/ontology?include_proposed=${includeProposed}`),
      discover: (
        body: { datasource?: string; source_ids?: string[]; note?: string; use_llm?: boolean; dry_run?: boolean } = {},
        opts: { background?: boolean } = {},
      ) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/ontology/discover${opts.background ? '?background=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      review: (body: {
        subject_kind: 'entity' | 'metric'
        subject_key: string
        target_kind: 'binding' | 'caliber_param' | 'relation' | 'event_binding' | 'action_binding' | 'constraint_rule' | 'link'
        item_id: string
        status: 'confirmed' | 'verified' | 'rejected'
        reason?: string
      }) =>
        requestJson<Record<string, unknown>>('/api/harness/ontology/review', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
    },

    openai: {
      models: () => requestJson<{ object: 'list'; data: Array<{ id: string; object: string; owned_by: string }> }>('/api/v1/models'),
      chatCompletions: (body: {
        model?: string
        messages: Array<{ role: string; content: string }>
        session_id?: string
        temperature?: number
        max_tokens?: number
        metadata?: Record<string, unknown>
      }) =>
        requestJson<Record<string, unknown>>('/api/v1/chat/completions', {
          method: 'POST',
          body: JSON.stringify({ model: 'agentlab-harness-governed', stream: false, ...body }),
        }),
    },

    jobs: {
      summary: (opts: { activeOnly?: boolean; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.activeOnly !== undefined) qs.set('active_only', String(opts.activeOnly))
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; active_count: number; items: BackgroundTaskSummaryItem[] }>(`/api/jobs/summary${suffix}`)
      },
      list: (opts: { activeOnly?: boolean; kind?: string; dedupeKey?: string; includeResult?: boolean; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.activeOnly !== undefined) qs.set('active_only', String(opts.activeOnly))
        if (opts.kind) qs.set('kind', opts.kind)
        if (opts.dedupeKey) qs.set('dedupe_key', opts.dedupeKey)
        if (opts.includeResult !== undefined) qs.set('include_result', String(opts.includeResult))
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; active_count: number; jobs: PlatformJobItem[] }>(`/api/jobs${suffix}`)
      },
      get: (jobId: string) => requestJson<PlatformJobItem>(`/api/jobs/${encodeURIComponent(jobId)}`),
      cancel: (jobId: string) =>
        requestJson<PlatformJobItem>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
      async *streamEvents(
        jobId: string,
        opts: { afterSeq?: number; signal?: AbortSignal } = {},
      ): AsyncGenerator<HarnessEvent, void, undefined> {
        const res = await rawRequest(
          `/api/jobs/${encodeURIComponent(jobId)}/events?after_seq=${opts.afterSeq ?? 0}`,
          { signal: opts.signal },
        )
        yield* parseSseStream(res)
      },
    },

    decisions: {
      intake: (body: { problem?: string; turn_id?: string | null; use_llm?: boolean }) =>
        requestJson<IntakeResult>('/api/decisions/intake', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      context: (turnId?: string) =>
        requestJson<DecisionContextResponse>(
          turnId ? `/api/decisions/context?turn_id=${encodeURIComponent(turnId)}` : '/api/decisions/context',
        ),
      summary: () => requestJson<DecisionSummaryReport>('/api/decisions/summary'),
      prefillTurn: (body: { model_id: string; turn_id: string; use_llm?: boolean }) =>
        requestJson<TurnPrefillResult>('/api/decisions/prefill-turn', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      tableSample: (body: { datasource: string; table: string; limit?: number }) =>
        requestJson<DecisionTableSample>('/api/decisions/table-sample', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      harvestOutcomes: (body: { now?: string; limit?: number } = {}) =>
        requestJson<{
          checked: number
          due_count: number
          harvested_count: number
          skipped_count: number
          harvested: Array<Record<string, unknown>>
          due_without_bindings: string[]
          errors: Array<{ decision_id: string; error: string }>
          run_at: string
        }>('/api/decisions/harvest-outcomes', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      optimize: (body: { problem?: string; turn_id?: string | null; use_llm?: boolean; draft?: OptimizationDraft }) =>
        requestJson<OptimizationPayload>('/api/decisions/optimize', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      solveOptimization: (draft: OptimizationDraft) =>
        requestJson<OptimizationPayload>('/api/decisions/optimize/solve', {
          method: 'POST',
          body: JSON.stringify(draft),
        }),
      promoteOptimization: (body: { draft: OptimizationDraft; model_id?: string }) =>
        requestJson<{ model: DecisionModel; solution: OptimizationSolution }>('/api/decisions/optimize/promote', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      worksheets: {
        create: (
          body: {
            problem?: string
            turn_id?: string | null
            use_llm?: boolean
            degraded_from_combinatorial?: boolean
          },
          opts: { background?: boolean } = {},
        ) =>
          requestJson<WorksheetPayload | PlatformJobItem>(
            `/api/decisions/worksheets${opts.background ? '?background=true' : ''}`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
        rebuild: (
          worksheetId: string,
          body: { use_llm?: boolean } = { use_llm: true },
          opts: { background?: boolean } = {},
        ) =>
          requestJson<WorksheetPayload | PlatformJobItem>(
            `/api/decisions/worksheets/${encodeURIComponent(worksheetId)}/rebuild${opts.background ? '?background=true' : ''}`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
        list: (limit = 30) =>
          requestJson<{ count: number; worksheets: Worksheet[] }>(
            `/api/decisions/worksheets?limit=${limit}`,
          ),
        get: (worksheetId: string) =>
          requestJson<WorksheetPayload>(`/api/decisions/worksheets/${encodeURIComponent(worksheetId)}`),
        update: (
          worksheetId: string,
          body: {
            problem?: string
            parameters?: WorksheetParameter[]
            options?: OptionDef[]
            formulas?: Record<string, string>
            objectives?: WorksheetObjective[]
            hard_constraints?: string[]
            ranking_mode?: RankingMode
            outcome_key?: string
            ui_metrics?: UiMetricSpec[]
          },
        ) =>
          requestJson<WorksheetPayload>(`/api/decisions/worksheets/${encodeURIComponent(worksheetId)}`, {
            method: 'PUT',
            body: JSON.stringify(body),
          }),
        evaluate: (
          worksheetId: string,
          overrides: Record<string, number> = {},
          opts?: {
            ranking_mode?: RankingMode
            objective_weights?: Record<string, number>
            objective_directions?: Record<string, 'maximize' | 'minimize'>
          },
        ) =>
          requestJson<ExploreResult>(
            `/api/decisions/worksheets/${encodeURIComponent(worksheetId)}/evaluate`,
            {
              method: 'POST',
              body: JSON.stringify({ overrides, ...(opts ?? {}) }),
            },
          ),
        simulate: (
          worksheetId: string,
          body: {
            trials?: number
            seed?: number
            distributions?: Record<string, Record<string, unknown>>
            overrides?: Record<string, number>
            ranking_mode?: RankingMode
            objective_weights?: Record<string, number>
            objective_directions?: Record<string, 'maximize' | 'minimize'>
          } = {},
          opts: { background?: boolean } = {},
        ) =>
          requestJson<WorksheetSimulationResult | PlatformJobItem>(
            `/api/decisions/worksheets/${encodeURIComponent(worksheetId)}/simulate${opts.background ? '?background=true' : ''}`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
        promote: (
          worksheetId: string,
          body: {
            model_id?: string
            title?: string
            industry?: string
            approver_role?: string
            fact_bindings?: Record<string, string>
            hard_constraints?: string[]
          } = {},
        ) =>
          requestJson<{ model: DecisionModel; worksheet: Worksheet }>(
            `/api/decisions/worksheets/${encodeURIComponent(worksheetId)}/promote`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
        pilotDesign: (
          worksheetId: string,
          body: {
            param_key: string
            param_label?: string
            metric_kind: 'proportion' | 'mean'
            baseline_value: number
            mde: number
            std_dev?: number
            daily_traffic?: number
            alpha?: number
            power?: number
            treatment_share?: number
          },
        ) =>
          requestJson<PilotDesignResult>(
            `/api/decisions/worksheets/${encodeURIComponent(worksheetId)}/pilot-design`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
        pilotComplete: (
          worksheetId: string,
          body: {
            param_key: string
            observed_value: number
            sample_size: number
            p_value?: number
            passed?: boolean
            notes?: string
          },
        ) =>
          requestJson<WorksheetPayload & { upgraded_param: WorksheetParameter }>(
            `/api/decisions/worksheets/${encodeURIComponent(worksheetId)}/pilot-complete`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
      },
      models: {
        list: (opts: { status?: string; industry?: string } = {}) => {
          const qs = new URLSearchParams()
          if (opts.status) qs.set('status', opts.status)
          if (opts.industry) qs.set('industry', opts.industry)
          const suffix = qs.toString() ? `?${qs.toString()}` : ''
          return requestJson<{ count: number; models: DecisionModel[] }>(
            `/api/decision-models${suffix}`,
          )
        },
        get: (modelId: string, version?: string) =>
          requestJson<{ model: DecisionModel }>(
            version
              ? `/api/decision-models/${encodeURIComponent(modelId)}?version=${encodeURIComponent(version)}`
              : `/api/decision-models/${encodeURIComponent(modelId)}`,
          ),
        create: (model: Partial<DecisionModel>) =>
          requestJson<{ model: DecisionModel }>('/api/decision-models', {
            method: 'POST',
            body: JSON.stringify(model),
          }),
        update: (modelId: string, model: Partial<DecisionModel>) =>
          requestJson<{ model: DecisionModel }>(`/api/decision-models/${encodeURIComponent(modelId)}`, {
            method: 'PUT',
            body: JSON.stringify(model),
          }),
        publish: (modelId: string) =>
          requestJson<{ model: DecisionModel; golden_verification: Array<Record<string, unknown>> }>(
            `/api/decision-models/${encodeURIComponent(modelId)}/publish`,
            {
              method: 'PUT',
            },
          ),
        delete: (modelId: string) =>
          requestJson<{ deleted: boolean; model_id: string }>(`/api/decision-models/${encodeURIComponent(modelId)}`, {
            method: 'DELETE',
          }),
        performance: (modelId: string, limit = 200) =>
          requestJson<ModelPerformanceReport>(
            `/api/decision-models/${encodeURIComponent(modelId)}/performance?limit=${limit}`,
          ),
        replay: (
          modelId: string,
          body: {
            policy_overrides?: Record<string, unknown>
            assumptions_override?: Record<string, unknown>
            hard_constraints_override?: string[]
            limit?: number
          } = {},
          opts: { background?: boolean } = {},
        ) =>
          requestJson<PolicyReplayReport | PlatformJobItem>(
            `/api/decision-models/${encodeURIComponent(modelId)}/replay${opts.background ? '?background=true' : ''}`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
        acceptCalibration: (
          modelId: string,
          body: {
            proposal_id?: string
            policy_overrides?: Record<string, unknown>
            assumptions_override?: Record<string, unknown>
            note?: string
          },
        ) =>
          requestJson<{ model: DecisionModel; summary: string }>(
            `/api/decision-models/${encodeURIComponent(modelId)}/calibration/accept`,
            {
              method: 'POST',
              body: JSON.stringify(body),
            },
          ),
      },
      evaluate: (body: Record<string, unknown>, opts: { background?: boolean } = {}) =>
        requestJson<DecisionOutput | PlatformJobItem>(
          `/api/decisions${opts.background ? '?background=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      list: (opts: { status?: DecisionStatus; modelId?: string; decisionDomain?: string; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.status) qs.set('status', opts.status)
        if (opts.modelId) qs.set('model_id', opts.modelId)
        if (opts.decisionDomain) qs.set('decision_domain', opts.decisionDomain)
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; decisions: DecisionRecord[] }>(`/api/decisions${suffix}`)
      },
      get: (decisionId: string) =>
        requestJson<DecisionRecord>(`/api/decisions/${encodeURIComponent(decisionId)}`),
      submitApproval: (
        decisionId: string,
        body: {
          option_id?: string
          actor?: string
          override_reason_code?: OverrideReasonCode
          override_reason_note?: string
          approvers?: Array<Record<string, unknown>>
          approval_policy?: Record<string, unknown>
        } = {},
      ) =>
        requestJson<DecisionSubmitApprovalResult>(`/api/decisions/${encodeURIComponent(decisionId)}/submit-approval`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      execute: (
        decisionId: string,
        body: {
          option_id?: string
          approved?: boolean
          environment?: 'ledger_only' | 'simulated' | 'live' | 'test' | 'prod'
          override_reason_code?: OverrideReasonCode
          override_note?: string
          idempotency_key?: string
        } = {},
        opts: { background?: boolean } = {},
      ) =>
        requestJson<DecisionExecutionResult | PlatformJobItem>(
          `/api/decisions/${encodeURIComponent(decisionId)}/execute${opts.background ? '?background=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      rollback: (
        decisionId: string,
        body: { reason?: string; environment?: 'ledger_only' | 'simulated' | 'live' | 'test' | 'prod' } = {},
      ) =>
        requestJson<Record<string, unknown>>(`/api/decisions/${encodeURIComponent(decisionId)}/rollback`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      recordOutcome: (
        decisionId: string,
        body: {
          actual_metrics: Record<string, number>
          observed_at?: string
          notes?: string
          actor?: string
          drift_threshold?: number
        },
      ) =>
        requestJson<{ decision: DecisionRecord; drift_report: DriftReport }>(
          `/api/decisions/${encodeURIComponent(decisionId)}/outcome`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
    },
  }
}

export type HarnessClient = ReturnType<typeof createHarnessClient>
