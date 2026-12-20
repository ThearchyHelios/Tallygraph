/**
 * 企业决策智能前端 API 客户端（/api/decisions* 与 /api/decision-models*）。
 *
 * 严格对应重构后的两条诚实路径与约 12 组精简端点：
 * - 统一入口判断：`POST /decisions/intake`、`GET /decisions/context`
 * - 路径 A 假设推演工作表：`/decisions/worksheets` CRUD + `/evaluate` + `/promote`
 * - 受管决策模型库：`/decision-models` CRUD + `/publish`
 * - 路径 B 受管决策评估：`/decisions`（支持 `?background=true` 复用平台后台作业）+ `/submit-approval` + `/outcome`
 */
import { del, get, post, put } from './http'
import type { PlatformJob } from './jobs'

export type IntakeIntent = 'not_decision' | 'open_goal' | 'tradeoff'
export type ProblemShape = 'compare_options' | 'combinatorial' | 'diagnostic' | 'realtime_control'
export type RankingMode = 'weighted' | 'lexicographic'
export type DecisionStatus = 'RECOMMENDED' | 'NEEDS_INPUT' | 'REFUSED'
export type AutonomyLevel = 'L1' | 'L2' | 'L3' | 'L4'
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
  lever_meta?: Record<string, { label?: string; unit?: string }>
  formulas?: Record<string, string>
  trade_offs?: string[]
  pros?: string[]
  cons?: string[]
}

export interface FactDef {
  key: string
  label: string
  unit?: string
  dimension?: string
  binding?: string | null
  default?: number | string | null
  required?: boolean
  is_percent?: boolean
  value_type?: 'number' | 'integer' | 'percent' | 'string'
  min?: number | null
  max?: number | null
  step?: number | null
  hint?: string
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
  freshness_ttl_seconds?: number
  ttl_seconds?: number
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

export interface DecisionContextResponse {
  metrics: ContextMetricItem[]
  entities: ContextEntityItem[]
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

export interface WorksheetPayload {
  worksheet: Worksheet
  evaluation: ExploreResult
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
  item: string
  passed: boolean
  message: string
}

export interface DecisionEconomicAudit {
  passed: boolean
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
  safety_margins?: Array<{
    option_id: string
    variable: string
    label?: string
    summary?: string
    max_drift_pct?: number | null
  }>
}

export interface DecisionOutput {
  decision_id: string
  request_id: string
  decision_domain: string
  autonomy_level: AutonomyLevel
  requested_autonomy?: AutonomyLevel | null
  max_autonomy?: AutonomyLevel | null
  autonomy_downgrade_reason?: string | null
  l3_guardrail_results?: Array<{
    expression: string
    passed: boolean
    slack?: number | null
    detail?: string
  }>
  status: DecisionStatus
  method_used?: { method_id: string; execution_engine: string } | null
  recommended_option_id?: string | null
  baseline_option_id?: string | null
  options: DecisionOption[]
  assumptions: DecisionAssumption[]
  evidence_refs: DecisionEvidenceRef[]
  missing_inputs: DecisionMissingInput[]
  refusal_reason?: string | null
  economic_audit?: DecisionEconomicAudit | null
  simulation_summary?: DecisionSimulationSummary | null
  preflight_checks: DecisionPreflightCheck[]
  stage_trace: DecisionStageTrace[]
  ui_schema?: {
    primary_metrics?: UiMetricSpec[]
    visual_plugin?: string | null
    [k: string]: unknown
  }
  hitl_required: boolean
  required_approver_role?: string | null
  approver_groups?: string[]
  approval_policy?: 'any' | 'all'
  rollback_or_followup?: string | null
  valid_until?: string
  fact_fingerprint?: string | null
  run_id?: string | null
  manifest_hash?: string | null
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
    drift_report?: DriftReport
  } | null
  drift_report?: DriftReport | null
  created_at: string
  updated_at?: string
}

export interface DecisionSubmitApprovalResult {
  decision_id: string
  approval_task_id: string | null
  approval_status: ApprovalStatus | string
  chosen_option_id: string
  override_applied?: boolean
  summary: string
}

export const decisions = {
  intake: (body: { problem?: string; turn_id?: string | null; use_llm?: boolean }) =>
    post<IntakeResult>('/decisions/intake', body),

  context: (turnId?: string | null) =>
    get<DecisionContextResponse>(
      turnId ? `/decisions/context?turn_id=${encodeURIComponent(turnId)}` : '/decisions/context',
    ),

  createWorksheet: (body: {
    problem?: string
    turn_id?: string | null
    use_llm?: boolean
    degraded_from_combinatorial?: boolean
  }) => post<WorksheetPayload>('/decisions/worksheets', body),

  createWorksheetBackground: (body: {
    problem?: string
    turn_id?: string | null
    use_llm?: boolean
    degraded_from_combinatorial?: boolean
  }) => post<PlatformJob>('/decisions/worksheets?background=true', body),

  rebuildWorksheet: (worksheetId: string, body: { use_llm?: boolean } = { use_llm: true }) =>
    post<WorksheetPayload>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/rebuild`, body),

  rebuildWorksheetBackground: (worksheetId: string, body: { use_llm?: boolean } = { use_llm: true }) =>
    post<PlatformJob>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/rebuild?background=true`, body),

  listWorksheets: (limit = 30) =>
    get<{ worksheets: Worksheet[]; count: number }>(`/decisions/worksheets?limit=${limit}`),

  getWorksheet: (worksheetId: string) =>
    get<WorksheetPayload>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}`),

  updateWorksheet: (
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
  ) => put<WorksheetPayload>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}`, body),

  evaluateWorksheet: (
    worksheetId: string,
    overrides: Record<string, number>,
    opts?: {
      ranking_mode?: RankingMode
      objective_weights?: Record<string, number>
      objective_directions?: Record<string, 'maximize' | 'minimize'>
    },
  ) =>
    post<ExploreResult>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/evaluate`, {
      overrides,
      ...(opts ?? {}),
    }),

  promoteWorksheet: (
    worksheetId: string,
    body: {
      model_id?: string
      title?: string
      industry?: string
      approver_role?: string
      fact_bindings?: Record<string, string>
      hard_constraints?: string[]
    },
  ) =>
    post<{ model: DecisionModel; worksheet: Worksheet }>(
      `/decisions/worksheets/${encodeURIComponent(worksheetId)}/promote`,
      body,
    ),

  listModels: (opts?: { status?: string; industry?: string }) => {
    const qs = new URLSearchParams()
    if (opts?.status) qs.set('status', opts.status)
    if (opts?.industry) qs.set('industry', opts.industry)
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ models: DecisionModel[]; count: number }>(`/decision-models${suffix}`)
  },

  getModel: (modelId: string, version?: string) =>
    get<{ model: DecisionModel }>(
      version
        ? `/decision-models/${encodeURIComponent(modelId)}?version=${encodeURIComponent(version)}`
        : `/decision-models/${encodeURIComponent(modelId)}`,
    ),

  createModel: (model: Partial<DecisionModel>) => post<{ model: DecisionModel }>('/decision-models', model),

  updateModel: (modelId: string, model: Partial<DecisionModel>) =>
    put<{ model: DecisionModel }>(`/decision-models/${encodeURIComponent(modelId)}`, model),

  publishModel: (modelId: string) =>
    put<{ model: DecisionModel; golden_verification: Array<Record<string, unknown>> }>(
      `/decision-models/${encodeURIComponent(modelId)}/publish`,
      {},
    ),

  deleteModel: (modelId: string) => del(`/decision-models/${encodeURIComponent(modelId)}`),

  evaluate: (body: Record<string, unknown>) => post<DecisionOutput>('/decisions', body),

  evaluateBackground: (body: Record<string, unknown>) => post<PlatformJob>('/decisions?background=true', body),

  list: (opts?: { status?: string; model_id?: string; decision_domain?: string; limit?: number }) => {
    const qs = new URLSearchParams()
    if (opts?.status) qs.set('status', opts.status)
    if (opts?.model_id) qs.set('model_id', opts.model_id)
    if (opts?.decision_domain) qs.set('decision_domain', opts.decision_domain)
    if (opts?.limit) qs.set('limit', String(opts.limit))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ decisions: DecisionRecord[]; count: number }>(`/decisions${suffix}`)
  },

  get: (decisionId: string) => get<DecisionRecord>(`/decisions/${encodeURIComponent(decisionId)}`),

  submitApproval: (
    decisionId: string,
    body: {
      option_id?: string
      override_reason_code?: OverrideReasonCode
      override_reason_note?: string
    },
  ) => post<DecisionSubmitApprovalResult>(`/decisions/${encodeURIComponent(decisionId)}/submit-approval`, body),

  recordOutcome: (
    decisionId: string,
    body: {
      actual_metrics: Record<string, number>
      notes?: string
      drift_threshold?: number
    },
  ) =>
    post<{ decision: DecisionRecord; drift_report: DriftReport }>(
      `/decisions/${encodeURIComponent(decisionId)}/outcome`,
      body,
    ),

  experimental: {
    listReservations: () =>
      get<{ reservations: Array<Record<string, unknown>>; count: number }>('/decisions/experimental/reservations'),
    listTriggers: () =>
      get<{ triggers: Array<Record<string, unknown>>; count: number }>('/decisions/experimental/triggers'),
    getCalibration: (methodId?: string) =>
      get<Record<string, unknown>>(
        methodId
          ? `/decisions/experimental/calibration?method_id=${encodeURIComponent(methodId)}`
          : '/decisions/experimental/calibration',
      ),
  },
}
