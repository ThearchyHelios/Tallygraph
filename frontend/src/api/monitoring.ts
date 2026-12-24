import { actorHeader, del, get, patch, post, request, type RequestOptions } from './http'
import type { WatchDefinition } from './watchDefinition'

export type WatchQuestionDraft = WatchDefinition & {
  ref: string
  turn_id: string
  grain: 'day' | 'week' | 'month'
  timezone: string
  start: string
  end: string
  filters: string[]
  objects: Array<{ref: string; label: string}>
  watches: Array<Pick<MonitoringWatch, 'id' | 'name' | 'state'>>
}

// ---------------------------------------------------------------------------
// Shared Types (aligned with backend/app/api/monitoring.py)
// ---------------------------------------------------------------------------

export interface SemanticMetricSummary {
  id: string
  key: string
  name: string
  unit: string
  description?: string
  status: string
  source_id: string
  source_name?: string
  default_time_grain?: string
  dimensions?: Array<{ key: string; label?: string; column?: string; entity_key?: string }>
}

export type WatchAdjustment = { evidence: string } & (
  { field: 'cron'; value: string } |
  { field: 'threshold' | 'upper' | 'recover_threshold' | 'consecutive' | 'recover_periods'; value: number }
)
export interface WatchAdvice {
  source: 'unavailable' | 'assisted'
  unclear: boolean
  changes: WatchAdjustment[]
}

export interface MonitoringWatchVersion {
  id: string
  watch_id: string
  version: number
  metric_key: string
  metric_version: number
  source_id: string
  definition_hash: string
  dependency_hash: string
  grain: string
  timezone: string
  scope: Record<string, unknown>
  scope_hash: string
  calendar_ref: string
  calendar_tags: Record<string, string>
  baseline: Record<string, unknown>
  rule: Record<string, unknown>
  budget: Record<string, unknown>
  reconcile_spec: Record<string, unknown> | null
  schedule: Record<string, unknown>
  schedule_id: string | null
  execution_principal_ref: string
  notifications: Array<Record<string, unknown>>
  require_verified_trust: boolean
  event_policy?: Record<string, unknown> | null
  rolled_back_from_version: number | null
  note: string
  created_by: string
  created_at: string | null
}

export interface MonitoringWatch {
  id: string
  owner: string
  name: string
  description: string
  metric_key: string
  state: 'draft' | 'shadow' | 'active' | 'paused' | 'archived'
  active_version: number | null
  latest_version: number
  schedule_id: string | null
  next_check_at: string | null
  last_checked_at: string | null
  watermark_period: string | null
  draft_config: Record<string, unknown>
  revision: number
  last_error: string | null
  allowed_actions: string[]
  active_version_detail?: MonitoringWatchVersion | null
  latest_version_detail?: MonitoringWatchVersion | null
  created_at: string | null
  updated_at: string | null
  validation?: WatchValidationResult
}

export interface WatchValidationResult {
  has_reconcile_spec?: boolean
  calendar_ref?: string
  valid: boolean
  issues: Array<{ code: string; field?: string; blocking?: boolean; message: string }>
  warnings: Array<{ code: string; message: string }>
  resolved_scope?: Record<string, unknown>
  scope_label?: string
  budget_preview?: Record<string, unknown>
}

export interface MonitoringObservation {
  id: string
  watch_id: string
  version: number
  scope_hash: string
  scope: Record<string, unknown>
  period_start: string
  period_end: string
  base_period: string | null
  input_digest: string
  diagnosis_run_id: string | null
  trigger_kind: string
  trigger_ref: string | null
  metric_value: number | null
  base_value: number | null
  expected_value: number | null
  actual_base_value: number | null
  delta_vs_expected: number | null
  delta_vs_actual_base: number | null
  pct_change_vs_expected: number | null
  unit: string
  quality_status: string
  trust_level: string
  gate_status: string
  breached: boolean
  consecutive_breach_count: number
  consecutive_recover_count: number
  diagnosis_status: string
  attempts: number
  is_superseded: boolean
  superseded_reason: string | null
  rule_eval: Record<string, unknown>
  quality_summary: Record<string, unknown>
  last_error: string | null
  observed_at: string | null
}

interface FollowupCounts {
  open_incident_count: number
  pending_review_count: number
  followup_count: number
}

export interface WatchHealth extends FollowupCounts {
  watch_id: string
  name: string
  state: string
  active_version: number | null
  watermark_period: string | null
  next_check_at: string | null
  last_checked_at: string | null
  healthy: boolean
  schedule_coverage?: {
    state: 'complete' | 'waiting' | 'paused' | 'disabled' | 'pending' | 'checking' | 'failed' | 'incomplete'
    version: number | null
    last_period: string | null
    pending_from: string | null
    pending_due_at: string | null
    retry_available: boolean
    backfilled_periods: number
    skipped_periods: number
    missing_records: number
    total_records: number
    error: string
    items: Array<{
      period: string
      scope_hash: string
      scope_label: string
      due_at: string
      checked_at: string | null
      kind: 'scheduled' | 'gap_backfill' | 'skipped' | 'incomplete'
      gate_status: string | null
      reason: string
    }>
  }
  definition_drifted: boolean
  last_error: string | null
  total_observations: number
  quality_blocked_count: number
  by_gate_status: Record<string, number>
  by_diagnosis_status: Record<string, number>
  by_trust_level: Record<string, number>
}

export interface ReplayDayDetail {
  period: string
  value: number | null
  unit: string
  expected_value: number | null
  actual_base_period: string | null
  actual_base_value: number | null
  delta_vs_expected: number | null
  pct_change_vs_expected: number | null
  raw_breached: boolean
  triggered: boolean
  recovered: boolean
  gate_status: string
  quality_status?: string
  trust_level?: string
  consecutive_breach_count: number
  consecutive_recover_count: number
  severity: string
  reasons: string[]
  details: Record<string, unknown>
}

export interface MonitoringTargetConfig {
  mode: 'overall' | 'per_object' | 'both'
  split_by: string[]
  include_parent_dims?: boolean
  new_object_policy?: 'auto_include_authorized' | 'require_approval'
  max_objects?: number
  max_concurrent_objects?: number
  object_snapshot?: Array<Record<string, string>>
  object_snapshot_version?: number
}

export interface MetricContextDimensionValue {
  value: string
  label: string
  aliases: string[]
  in_live_data: boolean
}

export interface MetricContextDimension {
  key: string
  label: string
  entity_key: string
  entity_label: string
  entity_aliases: string[]
  value_count: number
  values: MetricContextDimensionValue[]
}

export interface MetricMonitoringContext {
  ok: boolean
  metric_key: string
  metric_name: string
  unit: string
  default_time_grain: string
  has_data: boolean
  published_timezone?: string | null
  history_status?: 'unavailable' | 'limited' | 'complete'
  date_range: {
    min_date: string | null
    max_date: string | null
    watermark_period: string | null
    total_periods: number
    suggested_base_period: string | null
    suggested_target_period: string | null
    suggested_replay_start: string | null
    suggested_replay_end: string | null
  }
  dimensions: MetricContextDimension[]
  composite_objects: Array<{
    scope: Record<string, string>
    label: string
    parent_dim: string
    child_dim: string
  }>
  same_name_child_codes: Record<string, Array<Record<string, string>>>
  empty_hint: string | null
}

export interface WatchReplaySubjectSummary {
  scope: Record<string, unknown>
  scope_hash: string
  scope_label: string
  is_overall: boolean
  is_new_object: boolean
  total_checks: number
  breach_count: number
  triggered_dates: string[]
  recovery_dates: string[]
  insufficient_data_count: number
  missing_data_count: number
  data_quality_blocked_count: number
  recovery_count: number
  estimated_diagnosis_jobs: number
  daily_details: ReplayDayDetail[]
}

export interface ReplayChange {
  period: string
  subject: string
  before: string
  after: string
}

export interface ActivationReview {
  allowed: boolean
  version: number
  revision: number
  period: string
  triggered: number
  recipients: number
  notification_eligible: boolean
  eligible_channels?: string[]
  message: string
  receipt: string
  evidence: WatchReplayResult['evidence']
}

export interface WatchReplayResult {
  companion?: WatchReplayResult
  changes?: {
    added: ReplayChange[]
    removed: ReplayChange[]
    excluded: ReplayChange[]
    comparable: number
    unchanged: number
  }
  evidence: {
    status: 'preview' | 'blocked' | 'insufficient' | 'partial' | 'observed' | 'simulation' | 'verified'
    advice: string
    periods: number
    checks: number
    usable: number
    verified: number
    excluded: number
    coverage: number | null
    reconciliations: number
  }
  ok: boolean
  read_only: boolean
  notifications_sent: number
  monitoring_mode?: 'overall' | 'per_object' | 'both'
  split_dims?: string[]
  subject_count?: number
  overall_replay?: WatchReplaySubjectSummary | null
  by_subject?: WatchReplaySubjectSummary[]
  masked_by_overall_anomalies?: Array<{
    period: string
    scope: Record<string, unknown>
    scope_label: string
    object_value: number | null
    object_expected: number | null
    object_delta: number | null
    overall_value: number | null
    overall_expected: number | null
    overall_gate_status: string | null
  }>
  pending_new_objects?: Array<{ scope: Record<string, unknown>; scope_label: string }>
  object_snapshot_version?: number
  verification_mode: 'full_verified' | 'fast_preview_unverified'
  reconciliation_executed: boolean
  unverified_warning: string | null
  what_if_override?: boolean
  watch_id: string
  watch_name: string
  version: number
  metric_key: string
  scope: Record<string, unknown>
  start_period: string
  end_period: string
  total_checks: number
  breach_count: number
  triggered_dates: string[]
  recovery_dates: string[]
  consecutive_anomaly_spans: Array<{
    start_period: string
    end_period: string
    recovered_period: string | null
    scope_label?: string
    scope?: Record<string, unknown>
  }>
  insufficient_data_count: number
  missing_data_count: number
  data_quality_blocked_count: number
  recovery_count: number
  estimated_diagnosis_jobs: number
  daily_details: ReplayDayDetail[]
}

export interface IncidentTimelineEvent {
  id: string
  incident_id: string
  request_id: string
  action: string
  from_state: string
  to_state: string
  actor: string
  reason: string
  evidence_refs: string[]
  observation_id: string | null
  diagnosis_run_id: string | null
  notify_dedupe_key: string | null
  meta: Record<string, unknown>
  created_at: string | null
}

export interface VerifiedClaim {
  leaders?: string[]
  direction?: string
  claim_id: string
  text: string
  kind: string
  run_id: string
  revision: number
  base_period: string
  target_period: string
  scope: Record<string, unknown>
}
export interface ClaimTrace {
  claim: VerifiedClaim
  facts: Array<{
    fact_id: string
    kind: string
    subject: string
    event_scope?: Record<string, unknown>
    rule_version?: string
    display_name?: string
    value: string
    unit: string
    period?: string
    operator: string
    object_path: { axis?: string }
    evidence_refs: Array<{ kind: string; artifact?: string; path?: Array<string | number>; revision: number }>
  }>
  verification: string
  verification_basis: string
  coverage: string
  as_of_utc: string
  timezone: string
  data_revision: string | null
  calendar_revision: string
  supersession: { current: boolean; reason: string }
}

interface IncidentTiming {
  onset_period: string | null
  trigger_period: string
  first_detected_at: string
  limitation: string | null
}

export interface MonitoringIncident {
  incident_timing?: IncidentTiming | null
  is_active: boolean
  needs_review: boolean
  needs_followup: boolean
  verified_claims?: VerifiedClaim[]
  next_step?: string | null
  id: string
  episode_key: string
  watch_id: string
  watch_name?: string
  watch_owner?: string
  watch_state?: string
  watch_version: number
  metric_key: string
  scope_hash: string
  scope_label: string
  direction: string
  state: string
  resolution_state: string
  metric_recovered: boolean
  recovered_at: string | null
  severity: string
  first_observation_id: string | null
  latest_observation_id: string | null
  first_period: string
  latest_period: string
  peak_delta: number | null
  latest_delta: number | null
  latest_metric_value?: number | null
  latest_expected_value?: number | null
  unit?: string
  trust_level?: string
  quality_status?: string
  consecutive_periods: number
  occurrence_count: number
  latest_diagnosis_run_id: string | null
  summary_title: string
  summary_fact_card: Record<string, unknown>
  investigation_summary: Record<string, unknown>
  revision: number
  allowed_actions: string[]
  opened_at: string | null
  last_seen_at: string | null
  closed_at: string | null
  timeline?: IncidentTimelineEvent[]
}

export interface CheckSheetPeriodRow {
  role: 'base' | 'target'
  period: string
  calendar_tag?: string | null
  primary_value: number | null
  primary_value_raw?: number | null
  external_reference: number | null
  external_reference_raw?: number | null
  independent_value: number | null
  independent_value_raw?: number | null
  gross_numerator?: number | null
  numerator?: number | null
  denominator?: number | null
  deduction?: number | null
  row_count?: number | null
  observed_sub_grains?: string[]
  diff_vs_reference: number | null
  diff_vs_reference_raw?: number | null
  diff_vs_independent: number | null
  diff_vs_independent_raw?: number | null
  within_tolerance: boolean | null
  status: 'verified' | 'observation_only' | 'failed' | 'missing_data' | 'zero_denominator' | 'blocked'
  failure_reasons: string[]
}

export interface DiagnosisCheckSheet {
  status: 'verified' | 'observation_only' | 'blocked_failed' | 'insufficient_data'
  verification_basis: string
  trust_level: string
  independently_verified: boolean
  observation_only: boolean
  observation_boundary_note?: string | null
  attribution_allowed: boolean
  reconcile_spec_source?: string
  metric_key: string
  metric_name: string
  scope: Record<string, unknown>
  scope_label: string
  unit: string
  delta_unit: string
  rounding: { mode: string; decimals: number; label: string }
  tolerance: number
  tolerance_label: string
  external_reference_provided: boolean
  external_reference_source: string
  comparability_verdict: string
  period_delta: {
    base_period: string
    target_period: string
    base_value: number | null
    target_value: number | null
    delta: number | null
    delta_raw?: number | null
    delta_unit: string
    direction: 'down' | 'up' | 'flat' | 'unknown'
  }
  periods: CheckSheetPeriodRow[]
  failure_reasons: Array<{
    code: string
    period?: string | null
    category: string
    message: string
    next_action: string
  }>
  warnings: Array<{
    code: string
    period?: string | null
    category: string
    message: string
  }>
  perspectives_separation_note: string
}

export interface BatchCheckSheetRow {
  diagnosis_run_id: string
  scope: Record<string, unknown>
  scope_label: string
  base_period: string
  target_period: string
  base_value: number | null
  target_value: number | null
  delta: number | null
  unit: string
  status: string
  verdict: string
  trust_level: string
  check_sheet: DiagnosisCheckSheet
  failure_reasons: Array<{ code: string; message: string; next_action?: string }>
  link: string
}

export interface BatchCheckSheetResult {
  ok: boolean
  metric_key: string
  metric_name: string
  unit: string
  mode: 'check' | 'diagnose'
  tolerance: number
  requested_objects?: number
  requested_period_pairs?: number
  requested_cells?: number
  completed_cells?: number
  unprocessed_cells?: number
  duplicate_scopes_removed?: number
  truncated?: boolean
  warnings?: string[]
  summary: {
    requested?: number
    completed?: number
    total: number
    verified: number
    observation_only: number
    blocked_failed: number
    insufficient_data: number
    failed?: number
    unprocessed?: number
  }
  rows: BatchCheckSheetRow[]
  restricted: boolean
}

export interface StandaloneWeeklyCheck {
  run_id: string
  metric_key: string
  metric_name: string
  scope_label: string
  base_period: string
  target_period: string
  base_value: number | null
  target_value: number | null
  delta: number | null
  unit: string
  status: string
  verdict: string
  trust_level: string
  check_sheet_status: string
  observation_only: boolean
  top_contributor: string
  concentrated_object: string
  event_clues_count: number
  event_clues_summary: string[]
  failure_reasons: string[]
  created_at: string | null
  link: string
}

export interface DiagnosisReport {
  report_revision?: number
  evidence_status?: string
  supersession?: { current: boolean; reason: string }
  verified_claims?: VerifiedClaim[]
  cases_enabled?: boolean
  field_review?: {
    metric_recovered: boolean | null
    confirmed_reason?: { reason: string; actor: string; recorded_at: string; evidence_refs: string[] }
  } | null
  ok: boolean
  mode: string
  status: string
  verdict: string
  diagnosis_run_id: string
  attribution_run_id: string
  manifest_hash: string
  tier: string
  metric_key: string
  metric_name: string
  metric_version: number
  definition_hash: string
  trust_level: string
  independently_verified: boolean
  scope: Record<string, unknown>
  scope_label: string
  base_period: string
  target_period: string
  base_value: number | null
  target_value: number | null
  delta: number | null
  unit: string
  time_grain: string
  timezone: string
  comparison_kind: string
  l0_baseline_status: string
  check_sheet?: DiagnosisCheckSheet | null
  reconciliation: Record<string, unknown> | null
  attribution_tree: Record<string, unknown> | null
  factor_decomposition: {
    performed: boolean
    status: string
    closure_verified: boolean
    residual?: number | null
    note?: string
    applicable_scope?: Record<string, unknown> | null
    factors: Array<{
      metric_key: string
      metric_name: string
      role: string
      base_value: number
      target_value: number
      contribution: number
      contribution_display: number
      contribution_unit?: string
      share: number
    }>
    offset_items?: Array<Record<string, unknown>>
  }
  dimension_breakdowns: Array<{
    dimension_key: string
    dimension_label: string
    status: string
    closure_verified: boolean
    contribution_unit?: string
    note?: string
    top_items: Array<{
      slice: string
      base_value: number | null
      target_value: number | null
      contribution: number
      contribution_display: number
      share: number | null
      rate_effect?: number | null
      mix_effect?: number | null
    }>
    unallocated_deduction?: {
      base_deduction: number
      target_deduction: number
      contribution_display: number
      contribution_unit: string
      allocated_to_slices: false
      note: string
    } | null
    others?: {
      slice: string
      count: number
      contribution: number
      contribution_display: number
    } | null
  }>
  investigation: {
    investigation_mode?: string
    planner_mode?: string
    ai_runtime?: Record<string, unknown>
    ai_usage?: Record<string, unknown>
    stop_reason: string
    evidence_sufficient: boolean
    explained_share: number
    unexplained_residual: number | null
    unexplained_notes: string[]
    queries_used: number
    prerequisite_queries_used?: number
    total_source_requests?: number
    query_snapshot_count?: number
    stopped_stage?: string
    source_requests_by_stage?: Record<string, number>
    llm_calls_by_stage?: Record<string, number>
    depth_used: number
    llm_calls_used: number
    elapsed_seconds: number
    duplicate_queries_prevented: number
    unauthorized_proposals_blocked: number
    budget: Record<string, unknown>
    supporting_evidence: Array<Record<string, unknown>>
    counter_examples: Array<Record<string, unknown>>
    steps: Array<Record<string, unknown>>
  } | null
  conclusions: {
    verified_facts: Array<Record<string, unknown>>
    quantified_contributions: Array<Record<string, unknown>>
    evidenced_associations: Array<Record<string, unknown>>
    pending_verification: Array<Record<string, unknown>>
  }
  fact_card: Record<string, unknown>
  narrative_mode: string
  narrative_guard_violations: Array<{ code: string; message: string }>
  ai_narrative_structured?: Record<string, unknown> | null
  ai_runtime?: Record<string, unknown>
  ai_usage?: Record<string, unknown>
  governed_markdown?: string
  summary_markdown: string
  evidence_refs: string[]
  historical_review_references?: Array<{
    incident_id: string
    scope_label: string
    period_range: string
    action: string
    root_cause_note: string
    improvement_action: string
    reason: string
    actor: string
    created_at: string | null
    evidence_refs: string[]
    advisory_only: boolean
  }>
  reevaluation_audit?: Record<string, unknown> | null
  restricted?: boolean
}

export interface MonitoringBriefing {
  generated_at: string
  data_updated_at: string | null
  has_demo_data: boolean
  summary_counts: FollowupCounts & {
    total_watches: number
    active_watches: number
    shadow_watches: number
    checked_metrics: number
    normal_count: number
    anomaly_count: number
    quality_issue_count: number
    recovered_count: number
  }
  top_incidents: MonitoringIncident[]
  key_trends: Array<{
    watch_id: string
    watch_name: string
    metric_key: string
    state: string
    unit: string
    latest_period: string
    latest_value: number | null
    latest_expected: number | null
    latest_delta: number | null
    latest_gate_status: string
    latest_trust_level: string
    points: Array<{
      period: string
      value: number | null
      expected: number | null
      gate_status: string
    }>
  }>
  recovery_progress: Array<{
    incident_id: string
    watch_id: string
    watch_name: string
    metric_key: string
    scope_label: string
    first_period: string
    latest_period: string
    peak_delta: number | null
    recovered_at: string | null
    resolution_state: string
    summary_title: string
  }>
  quality_alerts: Array<{
    scope_label: string
    observation_id: string
    watch_id: string
    watch_name: string
    metric_key: string
    period: string
    gate_status: string
    quality_status: string
    trust_level: string
    reason: string
  }>
  ai_summary: string
}

export interface NLWatchParseResult {
  ok: boolean
  auto_activated: boolean
  notifications_enabled: boolean
  parser_source: string
  name: string
  description: string
  metric_key: string
  matched_metric: SemanticMetricSummary | null
  draft_config: Record<string, unknown>
  ambiguities: Array<{
    field: string
    question: string
    options?: Array<{ label: string; value: string }>
    default_applied?: unknown
  }>
  safety_notice: string
}

export interface FollowUpAnswer {
  ok: boolean
  question: string
  answer_markdown: string
  answer_mode: string
  evidence_origin: 'frozen_evidence' | 'frozen_and_live_exploration'
  live_exploration_executed: boolean
  live_exploration_offered: boolean
  inherited_context: Record<string, unknown>
  frozen_evidence: Array<Record<string, unknown>>
  live_exploration: Array<Record<string, unknown>>
  evidence_refs: string[]
}

export interface ReviewRecord {
  event_id: string
  incident_id: string
  incident_title: string
  incident_state: string
  resolution_state: string
  metric_recovered: boolean
  watch_id: string
  watch_name: string
  metric_key: string
  scope_label: string
  action: string
  from_state: string
  to_state: string
  actor: string
  reason: string
  root_cause_note: string
  data_issue_flag: boolean
  improvement_action: string
  evidence_refs: string[]
  created_at: string | null
}

export interface WeeklyReport {
  summary_counts: FollowupCounts
  generated_at: string
  window_days: number
  period_from: string
  period_to: string
  overall_changes: Array<Record<string, unknown>>
  core_anomalies: Array<Record<string, unknown> & { incident_timing?: IncidentTiming | null }>
  standalone_checks?: StandaloneWeeklyCheck[]
  top_impact_factors: Array<{ factor: string; incident_count: number }>
  recurring_issues: Array<Record<string, unknown>>
  recovered_incidents: Array<Record<string, unknown>>
  unresolved_items: Array<Record<string, unknown>>
  data_quality_issues: Array<Record<string, unknown>>
  improvement_tracking: Array<Record<string, unknown>>
  next_period_focus: string[]
  markdown: string
}

function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') sp.set(k, String(v))
  }
  const s = sp.toString()
  return s ? `?${s}` : ''
}

export interface WatchDraftFromCheckResult {
  from_check_run_id: string
  name: string
  description: string
  metric_key: string
  metric_name: string
  unit: string
  source_check: {
    run_id: string
    base_period: string
    target_period: string
    base_value: number | null
    target_value: number | null
    delta: number | null
    scope_label: string
    trust_level?: string | null
  }
  draft_config: Record<string, unknown>
  target_preview?: {
    mode: string
    split_dims?: string[]
    object_count: number
    sample_labels: string[]
    estimated_checks_per_run: number
    truncated?: boolean
  } | null
  validation?: WatchValidationResult & { budget_preview?: Record<string, unknown> }
  next_check_at_preview?: string | null
  auto_activated: boolean
  notifications_enabled: boolean
}

export interface WatchDraftPreviewResult extends WatchValidationResult {
  resolved_scope?: Record<string, unknown>
  scope_label?: string
  monitoring_target?: MonitoringTargetConfig
  target_preview?: {
    mode: string
    split_dims?: string[]
    object_count: number
    sample_labels: string[]
    estimated_checks_per_run: number
    snapshot_objects?: Array<Record<string, string>>
    snapshot_labels?: string[]
    roster_missing?: boolean
    object_snapshot_version?: number
    pending_new_objects?: Array<{ scope: Record<string, string>; scope_label: string }>
    truncated?: boolean
  }
  budget_preview?: Record<string, unknown>
  next_check_at_preview?: string | null
}

export interface RuntimeFinding {
  stage: 'watch' | 'schedule' | 'source' | 'quality' | 'diagnosis' | 'evidence' | 'model' | 'coverage'
  status: 'observed' | 'attention' | 'unknown' | 'inactive'
  reason: string
  count: number
}

type SnapshotCounts = Record<string, number>

export interface MonitoringRuntimeSnapshot {
  format: 'agentlab.monitoring.v1'
  generated_at_utc: string
  window_days: number
  runtime: {
    scheduler_configured: boolean
    backend_fingerprint: string
    schema_fingerprint: string
    application_db: 'sqlite' | 'postgresql' | 'other'
  }
  current: {
    watches: SnapshotCounts
    overdue_by_5m: number
    watch_errors: SnapshotCounts
    incidents: SnapshotCounts
    candidate_checks: SnapshotCounts
    open_questions: number
  }
  observations: {
    count: number
    truncated: boolean
    gate: SnapshotCounts
    diagnosis: SnapshotCounts
    trigger: SnapshotCounts
    retried: number
    errors: SnapshotCounts
  }
  recent_reports: Array<{ status: 'unreadable' | 'size_limit' } | {
    status: 'completed' | 'failed' | 'blocked_by_data_quality' | 'other'
    independently_verified: boolean
    factor: string
    factor_closed: boolean
    event_count: number
    incomplete_trace_count: number
    incomplete_event_evidence_count?: number
    planner: 'deterministic' | 'ai_assisted' | 'autonomous' | 'other'
    reevaluated: boolean
    real_model: boolean
  }>
  reports_truncated: boolean
  diagnostics?: {
    rules_version: 1
    scope: 'instance'
    window: 'utc_closed'
    login_enabled: boolean
    history: { prior_blocks: number; linked_success: number; conflicts: number }
    report_signals: SnapshotCounts
    findings: RuntimeFinding[]
  }
}

export const monitoringApi = {
  runtimeSnapshot: (days: number, signal?: AbortSignal) =>
    request<MonitoringRuntimeSnapshot>(`/monitoring/runtime-snapshot?days=${days}`, { signal, cache: 'no-store', timeoutMs: 30_000 }),
  // Briefing & Demo (note: http.ts `get`/`post`/`patch` automatically prepends `/api`)
  getBriefing: () => get<MonitoringBriefing>('/monitoring/briefing'),
  initDemo: () => post<Record<string, unknown>>('/monitoring/demo/init'),
  resetDemo: () => post<Record<string, unknown>>('/monitoring/demo/reset'),

  // Metrics picker (RBAC-filtered & business-safe for restricted role="user" principals too!)
  listEnabledMetrics: () =>
    get<{ items: SemanticMetricSummary[]; total: number; restricted?: boolean }>('/monitoring/metrics'),

  // Watches
  listWatches: (params?: { metric_key?: string; state?: string; limit?: number; cursor?: string }) =>
    get<{ items: MonitoringWatch[]; has_more: boolean; next_cursor?: string | null }>(`/monitoring/watches${qs(params ?? {})}`),
  getWatch: (watchId: string, options?: RequestOptions) =>
    get<MonitoringWatch>(`/monitoring/watches/${encodeURIComponent(watchId)}`, options),
  getMetricContext: (metricKey: string, search?: string) =>
    get<MetricMonitoringContext>(
      `/monitoring/metrics/${encodeURIComponent(metricKey)}/context${qs({ search })}`,
    ),
  getWatchContext: (watchId: string, search?: string, options?: RequestOptions) =>
    get<MetricMonitoringContext>(
      `/monitoring/watches/${encodeURIComponent(watchId)}/context${qs({ search })}`, options,
    ),
  parseNLWatch: (prompt: string, preferred_metric_key?: string, definition_ref?: string) =>
    post<NLWatchParseResult>('/monitoring/watches/parse-nl', { prompt, preferred_metric_key, definition_ref }),
  suggestWatchChanges: (watch: MonitoringWatch, prompt: string, definition_ref?: string) =>
    post<WatchAdvice>(`/monitoring/watches/${encodeURIComponent(watch.id)}/suggest`,
      { prompt, expected_revision: watch.revision, definition_ref }),
  getWatchDraftFromCheck: (runId: string) =>
    get<WatchDraftFromCheckResult>(`/monitoring/checks/${encodeURIComponent(runId)}/watch-draft`),
  getWatchDraftFromQuestion: (turnId: string) =>
    get<WatchQuestionDraft>(`/monitoring/questions/${encodeURIComponent(turnId)}/watch-draft`),
  previewWatchDraft: (config: Record<string, unknown>, fromCheckRunId?: string) =>
    post<WatchDraftPreviewResult>('/monitoring/watches/preview-draft', { config, from_check_run_id: fromCheckRunId }),
  createWatch: (body: {
    name: string
    metric_key: string
    description?: string
    draft_config?: Record<string, unknown>
    from_check_run_id?: string
  }) => post<MonitoringWatch>('/monitoring/watches', body),
  patchWatch: (
    watchId: string,
    body: { expected_revision: number; name?: string; description?: string; draft_config?: Record<string, unknown> },
  ) => patch<MonitoringWatch>(`/monitoring/watches/${encodeURIComponent(watchId)}`, body),
  validateWatch: (watchId: string, config?: Record<string, unknown>) =>
    post<WatchDraftPreviewResult>(`/monitoring/watches/${encodeURIComponent(watchId)}/validate`, { config }),
  listWatchVersions: (watchId: string, options?: RequestOptions) =>
    get<{ watch_id: string; items: MonitoringWatchVersion[] }>(
      `/monitoring/watches/${encodeURIComponent(watchId)}/versions`, options,
    ),
  createWatchVersion: (
    watchId: string,
    body: { expected_revision: number; config?: Record<string, unknown> | null; note?: string },
  ) => post<MonitoringWatchVersion & { watch_revision: number }>(`/monitoring/watches/${encodeURIComponent(watchId)}/versions`, body),
  rollbackWatchVersion: (
    watchId: string,
    body: { expected_revision: number; target_version: number; reason?: string },
  ) => post<MonitoringWatchVersion & { watch_revision: number }>(`/monitoring/watches/${encodeURIComponent(watchId)}/rollback`, body),
  previewActivation: (watchId: string, version: number) =>
    get<ActivationReview>(`/monitoring/watches/${encodeURIComponent(watchId)}/activation?version=${version}`),
  transitionWatchState: (
    watchId: string,
    body: { expected_revision: number; state: MonitoringWatch['state']; version?: number; reason?: string; activation_receipt?: string },
  ) => post<MonitoringWatch>(`/monitoring/watches/${encodeURIComponent(watchId)}/state`, body),
  runWatchCheck: (watchId: string, body?: { target_period?: string | null; run_diagnosis_inline?: boolean }) =>
    post<Record<string, unknown>>(`/monitoring/watches/${encodeURIComponent(watchId)}/check`, body ?? {}),
  replayWatch: (
    watchId: string,
    body: {
      version?: number | null
      compare_version?: number | null
      expected_active_version?: number
      start_period: string
      end_period: string
      run_reconciliation?: boolean
      fast_preview?: boolean
      override_rule?: Record<string, unknown>
      override_baseline?: Record<string, unknown>
      override_target?: Record<string, unknown>
    },
  ) => post<WatchReplayResult>(`/monitoring/watches/${encodeURIComponent(watchId)}/replay`, body),
  listWatchObservations: (watchId: string, params?: { include_superseded?: boolean; gate_status?: string; limit?: number }, options?: RequestOptions) =>
    get<{ items: MonitoringObservation[]; has_more: boolean }>(
      `/monitoring/watches/${encodeURIComponent(watchId)}/observations${qs(params ?? {})}`, options,
    ),
  getWatchHealth: (watchId: string, options?: RequestOptions) =>
    get<WatchHealth>(`/monitoring/watches/${encodeURIComponent(watchId)}/health`, options),

  // Incidents & Reviews
  listIncidents: (params?: {
    watch_id?: string
    state?: string
    metric_key?: string
    severity?: string
    resolution_state?: string
    metric_recovered?: boolean
    scope_query?: string
    date_from?: string
    date_to?: string
    cursor?: string
    limit?: number
  }) => get<{ items: MonitoringIncident[]; has_more: boolean; next_cursor: string | null }>(`/monitoring/incidents${qs(params ?? {})}`),
  getIncident: (incidentId: string) =>
    get<MonitoringIncident>(`/monitoring/incidents/${encodeURIComponent(incidentId)}`),
  applyIncidentAction: (
    incidentId: string,
    body: {
      expected_revision: number
      action: 'ack' | 'confirm' | 'reject' | 'resolve' | 'reopen' | 'close'
      reason?: string
      evidence_refs?: string[]
      root_cause_note?: string
      data_issue_flag?: boolean
      improvement_action?: string
    },
  ) => post<MonitoringIncident>(`/monitoring/incidents/${encodeURIComponent(incidentId)}/actions`, body),
  askIncidentFollowUp: (incidentId: string, question: string, allow_live_exploration = false) =>
    post<FollowUpAnswer>(`/monitoring/incidents/${encodeURIComponent(incidentId)}/ask`, {
      question,
      allow_live_exploration,
    }),

  // Checks & Reports
  createSyncCheck: (body: {
    metric_key: string
    scope?: Record<string, unknown>
    base_period: string
    target_period: string
    mode?: 'check' | 'diagnose'
    force_drill?: boolean
    tolerance_pp?: number
    expected_values?: Record<string, number>
    expected_source?: string
    as_of_date?: string
    calendar_tags?: Record<string, string>
    require_verified_trust?: boolean
    investigation_mode?: 'deterministic' | 'ai_assisted' | 'autonomous'
  }) => post<DiagnosisReport>('/monitoring/checks?background=false', body),
  runBatchCheckSheet: (body: {
    metric_key: string
    base_scope?: Record<string, unknown>
    scopes?: Array<Record<string, unknown>>
    monitoring_target?: Record<string, unknown>
    period_pairs: Array<{ base_period: string; target_period: string }>
    expected_entries?: Array<{ scope?: Record<string, unknown>; period: string; expected_value: number; source?: string }>
    expected_source?: string
    mode?: 'check' | 'diagnose'
    tolerance_pp?: number
    as_of_date?: string
    calendar_tags?: Record<string, string>
    require_verified_trust?: boolean
  }) => post<BatchCheckSheetResult>('/monitoring/checks/batch', body),
  getClaim: (runId: string, id: string, revision: number, signal: AbortSignal) =>
    get<ClaimTrace>(`/monitoring/checks/${encodeURIComponent(runId)}/claims/${encodeURIComponent(id)}?revision=${revision}`, { signal }),
  getCheckReport: (runId: string) => get<DiagnosisReport>(`/monitoring/checks/${encodeURIComponent(runId)}`),
  auditAffectedReports: (params?: { metric_key?: string; limit?: number }) =>
    get<{ ok: boolean; scanned_count: number; affected_count: number; items: Array<Record<string, unknown>>; audit_notice: string }>(
      `/monitoring/reports/affected-audit${qs(params ?? {})}`,
    ),
  reevaluateCheckReport: (runId: string, body?: { reason?: string; use_current_policy?: boolean }) =>
    post<DiagnosisReport>(`/monitoring/checks/${encodeURIComponent(runId)}/reevaluate`, body ?? {}),
  askCheckFollowUp: (runId: string, question: string, allow_live_exploration = false) =>
    post<FollowUpAnswer>(`/monitoring/checks/${encodeURIComponent(runId)}/ask`, {
      question,
      allow_live_exploration,
    }),

  // Reviews & Weekly Report
  listReviews: (params?: { action?: string; metric_key?: string; data_issue_only?: boolean; limit?: number }) =>
    get<{ items: ReviewRecord[]; total: number }>(`/monitoring/reviews${qs(params ?? {})}`),
  getWeeklyReport: (params?: { days?: number; metric_key?: string }) =>
    get<WeeklyReport>(`/monitoring/reports/weekly${qs(params ?? {})}`),
  downloadWeeklyMarkdown: async (params?: { days?: number; metric_key?: string }): Promise<string> => {
    const res = await fetch(
      `/api/monitoring/reports/weekly${qs({ ...(params ?? {}), format: 'markdown' })}`,
      { headers: { ...actorHeader() }, credentials: 'same-origin' },
    )
    if (!res.ok) throw new Error(`导出周报失败 (${res.status})`)
    return res.text()
  },
  _del: del,
}
