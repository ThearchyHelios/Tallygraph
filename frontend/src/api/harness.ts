/**
 * Full Harness 运行时与企业决策智能接口（/api/harness/…），挂在 api.harness 上。
 *
 * 供第一方 Web 界面同构复用 http.ts 的署名头（X-AgentLab-Request / X-Actor）、401 登录跳转、
 * 在线状态广播（onConnectivity）、内部指令字段剥离与中文报错翻译。外部项目继续使用 @agentlab/sdk。
 */
import { dispositionName } from './bundle'
import { ApiError, BASE, NETWORK_MESSAGE, actorHeader, del, failure, get, parseBody, post, report } from './http'

export interface HarnessModeItem {
  name: string
  label: string
  description: string
}

export interface HarnessPermissionPending {
  id: string
  session_id: string
  turn_id: string
  category: string
  tool_name: string
  summary: string
  status: string
  decision?: string | null
  note?: string | null
  created_at?: string | null
  decided_at?: string | null
}

export interface HarnessSessionItem {
  id: string
  title?: string
  mode?: string
  status?: string
  owner?: string | null
  turns_count?: number
  evidence_count?: number
  created_at?: string
  updated_at?: string
}

export interface HarnessStatus {
  version: string
  workspace_root: string
  config_path: string | null
  modes: HarnessModeItem[]
  pending_permissions: HarnessPermissionPending[]
  sessions_count: number
  tools_count?: number
  webhooks_count?: number
  decision_methods_count?: number
  active_reservations_count?: number
  active_decision_jobs_count?: number
  protocols?: Record<string, string>
}

export type DecisionJobKind = 'evaluate' | 'replay' | 'trigger_fire'
export type DecisionJobStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

export interface HarnessDecisionJob {
  job_id: string
  kind: DecisionJobKind
  title: string
  status: DecisionJobStatus
  owner?: string | null
  stage: number
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  decision_id?: string | null
  method_id?: string | null
  decision_domain?: string
  stream_session_id?: string
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at?: string
}

export interface HarnessDecisionFactField {
  key: string
  label: string
  type: 'number' | 'integer' | 'string' | string
  unit?: string
  required?: boolean
  default?: unknown
  min?: number
  max?: number
  step?: number
  hint?: string
  source_hint?: string
}

export interface HarnessDecisionPolicyField {
  key: string
  label: string
  type: 'percent' | 'number' | 'integer' | string
  unit?: string
  default?: unknown
  min?: number
  max?: number
  step?: number
  hint?: string
}

export type DecisionStatus = 'RECOMMENDED' | 'NEEDS_INPUT' | 'REFUSED'
export type AutonomyLevel = 'L1' | 'L2' | 'L3' | 'L4'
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

export type DecisionExecutionState =
  | 'read_only_l1'
  | 'awaiting_approval'
  | 'approved_and_executed'
  | 'auto_executed_l3'
  | 'escalated_to_l2'
  | 'blocked_stale'
  | 'blocked_contention'
  | 'shadow_recorded'
  | 'refused_l4_hotpath'
  | 'rejected'
  | 'rolled_back'
  | 'execution_failed'
  | 'execution_unknown'

export interface HarnessDecisionActionStep {
  capability: string
  args: Record<string, unknown>
  idempotency_hint?: string | null
  rollback_capability?: string | null
  description?: string
}

export interface HarnessDecisionResourceClaim {
  resource_key: string
  quantity: number
  unit?: string
  available_capacity?: number | null
  description?: string
}

export interface HarnessDecisionOption {
  option_id: string
  summary: string
  is_baseline: boolean
  feasible: boolean
  constraint_violations: string[]
  projected_metrics: Record<string, number>
  metric_deltas_vs_baseline: Record<string, number>
  weighted_score?: number | null
  pareto_rank?: number | null
  strategy_tag?: string | null
  trade_offs: string[]
  action_params: Record<string, unknown>
  action_plan: HarnessDecisionActionStep[]
  resource_claims: HarnessDecisionResourceClaim[]
}

export interface HarnessDecisionAssumption {
  key: string
  label?: string
  value: unknown
  editable?: boolean
  range?: [number, number] | number[] | null
  causal_grade?: CausalGrade
  note?: string
}

export interface HarnessDecisionEvidenceRef {
  claim: string
  source: string
  snapshot_time: string
  formula_or_query?: string
  artifact_alias?: string | null
  artifact_sha256?: string | null
  causal_grade?: CausalGrade
}

export interface HarnessDecisionMissingInput {
  field: string
  reason: string
  acquisition_hint?: string
  required?: boolean
  owner_role?: string | null
}

export interface HarnessDecisionContentionWarning {
  resource_key: string
  requested_qty: number
  reserved_qty: number
  available_capacity?: number | null
  remaining_after_reservations?: number | null
  competing_decision_ids: string[]
  severity: 'warning' | 'blocking'
  message: string
}

export interface HarnessCounterfactualFix {
  option_id: string
  variable: string
  label?: string
  current_value: number
  required_value: number
  delta: number
  delta_pct?: number | null
  constraint_repaired: string
  summary: string
}

export interface HarnessSafetyMargin {
  option_id: string
  variable: string
  label?: string
  baseline_value: number
  breach_threshold?: number | null
  max_drift?: number | null
  max_drift_pct?: number | null
  binding_constraint?: string
  summary?: string
}

export interface HarnessSimulationHistogram {
  metric: string
  edges: number[]
  counts: number[]
  total: number
  p05: number
  p50: number
  p95: number
  mean: number
}

export interface HarnessSimulationSummary {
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
  tail_risk_by_option?: Record<string, Record<string, { mean: number; std: number; p05: number; p95: number; var95: number; cvar95: number }>>
  histograms_by_option?: Record<string, HarnessSimulationHistogram>
  safety_margins?: HarnessSafetyMargin[]
  minimal_fixes?: HarnessCounterfactualFix[]
  tornado_sensitivity?: Array<{
    variable: string
    label?: string
    option_id?: string
    metric?: string
    low_value?: number
    high_value?: number
    low_input?: number
    high_input?: number
    low_metric?: number
    high_metric?: number
    low_output?: number
    high_output?: number
    impact_span?: number
    swing?: number
  }>
}

export interface HarnessDecisionStageTrace {
  stage: number
  name: string
  gate: string
  status: 'passed' | 'blocked' | 'skipped'
  detail?: string
  elapsed_ms?: number
}

export interface HarnessDecisionUiMetric {
  key: string
  label: string
  unit?: string
  format?: 'percent' | 'currency_cny' | 'days' | 'number' | string
  direction?: 'maximize' | 'minimize'
}

export interface HarnessDecisionFraming {
  status: 'ready' | 'needs_framing'
  gate?: string
  intent_category?: 'explicit_tradeoff' | 'open_action_goal' | 'pure_bi_lookup' | 'observability_only' | 'ambiguous' | string
  judged_by?: 'llm' | 'rule_fallback' | 'blueprint' | string
  judge_model?: string
  refined_problem?: string
  reason: string
  observability_warnings: string[]
  suggested_framings: Array<{
    label: string
    problem: string
    blueprint_key?: string
  }>
}

export interface HarnessDecisionEconomicAuditFinding {
  option_id: string
  code: 'negative_roi_dominated' | 'excessive_shadow_price' | string
  severity: 'blocking' | 'warning' | string
  spend_cny?: number
  net_value_cny?: number
  baseline_net_value_cny?: number
  implied_cost_per_unit_cny?: number
  reference_unit_value_cny?: number | null
  message: string
}

export interface HarnessDecisionEconomicAudit {
  passed: boolean
  allow_negative_roi_subsidy: boolean
  dominated_option_ids: string[]
  findings: HarnessDecisionEconomicAuditFinding[]
  summary: string
}

export interface HarnessDecisionBlueprint {
  blueprint_id: string
  key?: string
  name: string
  industry: string
  description: string
  version: string
  status: string
  builtin?: boolean
  decision_domain: string
  method_id: string
  approver_role: string
  default_autonomy?: AutonomyLevel
  bound_metrics?: string[]
  bound_entities?: string[]
  fact_definitions?: Array<Record<string, unknown>>
  policy_definitions?: Array<Record<string, unknown>>
  options_spec?: Array<Record<string, unknown>>
  metric_formulas?: Record<string, string>
  ui_metrics_spec?: HarnessDecisionUiMetric[]
  objectives?: Array<{ name: string; direction: string; weight: number }>
  hard_constraints?: string[]
  stress_distributions?: Array<Record<string, unknown>>
  source_decision_id?: string | null
  created_by?: string
  created_at?: string
}

export interface HarnessDecisionTurnContext {
  turn_id: string
  conversation_id: string
  question: string
  answer_excerpt: string
  query_count: number
  datasources: string[]
  tables: string[]
  queries: Array<{
    alias: string
    source: string
    sql: string
    columns: string[]
    row_count: number
    sample_rows: Array<Record<string, unknown>>
    numeric_stats: Record<string, { mean: number; median: number; sum: number; latest: number; cv: number; count: number }>
  }>
  numeric_highlights: Array<{
    query: string
    source: string
    column: string
    latest: number
    mean: number
    sum: number
    count: number
    cv: number
  }>
  matched_metrics: Array<{
    key: string
    name: string
    unit?: string
    source_id: string
    table_name?: string
    decision_role?: 'outcome_kpi' | 'control_lever' | 'observability'
    decision_role_label?: string
    actionable?: boolean
    dimension?: string
  }>
  attribution_summaries: Array<{
    metric_key: string
    metric_name: string
    verdict: string
    base_period?: unknown
    base_value?: unknown
    target_period?: unknown
    target_value?: unknown
  }>
  framing_preview?: HarnessDecisionFraming | null
  suggestions: {
    datasource: string
    table: string
    metric_keys: string[]
    entity_keys: string[]
    problem_hint: string
  }
}

export interface HarnessDecisionEditableFact {
  key: string
  label: string
  value: number
  unit?: string
  is_percent?: boolean
  source?: string
  is_assumption?: boolean
  hint?: string
}

export interface HarnessDecisionEditablePolicy {
  key: string
  label: string
  value: number
  unit?: string
  is_percent?: boolean
  hint?: string
}

export interface HarnessDecisionEditableOption {
  option_id: string
  summary: string
  is_baseline: boolean
  params: Record<string, number>
  trade_offs: string[]
}

export interface HarnessDecisionDraftResult {
  status?: 'drafted' | 'needs_framing'
  mode: string
  framing?: HarnessDecisionFraming | null
  archetype?: string
  archetype_label?: string
  modeling_source?: 'governed_blueprint' | 'llm_semantic_plus_deterministic_ast' | 'data_statistical_model' | 'template_fallback' | string
  model_name?: string | null
  llm_status?: string
  blueprint_id?: string | null
  grounding_status?: 'verified_data' | 'mixed_assumptions' | 'hypothetical_only' | string
  needs_fact_confirmation?: boolean
  approver_role?: string
  decision_request?: Record<string, unknown>
  editable_facts?: HarnessDecisionEditableFact[]
  editable_policy?: HarnessDecisionEditablePolicy[]
  editable_options?: HarnessDecisionEditableOption[]
  discovered_metrics: Array<{
    key: string
    name: string
    unit?: string
    decision_role?: 'outcome_kpi' | 'control_lever' | 'observability'
    decision_role_label?: string
    actionable?: boolean
    dimension?: string
    stats?: Record<string, number>
  }>
  discovered_entities: Array<{ key: string; label: string; constraint_count: number; action_count: number }>
  data_profile: Record<string, unknown>
  suggested_blueprints?: Array<{
    blueprint_id: string
    key?: string
    name: string
    industry?: string
    description?: string
  }>
  turn_context?: HarnessDecisionTurnContext | null
  notes: string[]
}

export interface HarnessDecisionUiSchema {
  category?: string
  primary_metrics?: HarnessDecisionUiMetric[]
  default_modes_by_role?: Record<string, 'workbench' | 'approval' | 'audit'>
  visual_plugin?: string
  grounding_status?: 'verified_data' | 'mixed_assumptions' | 'hypothetical_only' | string
  unverified_fact_keys?: string[]
}

export interface HarnessDecisionOutput {
  decision_id: string
  request_id: string
  decision_domain: string
  session_id?: string | null
  run_id?: string | null
  manifest_hash?: string | null
  status: DecisionStatus
  autonomy_level: AutonomyLevel
  governance_tier?: 'sandbox' | 'governed'
  economic_audit?: HarnessDecisionEconomicAudit | null
  dimensional_checks?: Array<{ expr: string; severity: string; message: string }>
  method_used?: {
    method_id: string
    version?: string
    execution_engine?: string
    policy_version?: string
  } | null
  recommended_option_id?: string | null
  baseline_option_id?: string | null
  options: HarnessDecisionOption[]
  assumptions: HarnessDecisionAssumption[]
  sensitivity_matrix?: Record<string, unknown> | null
  simulation_summary?: HarnessSimulationSummary | null
  evidence_refs: HarnessDecisionEvidenceRef[]
  missing_inputs: HarnessDecisionMissingInput[]
  refusal_reason?: string | null
  contention_warnings: HarnessDecisionContentionWarning[]
  hitl_required: boolean
  required_approver_role: string
  rollback_or_followup: string
  as_of_timestamp: string
  valid_until: string
  fact_fingerprint: string
  shadow_mode: boolean
  preflight_checks: Array<{ item: number; code: string; passed: boolean; message: string }>
  stage_trace: HarnessDecisionStageTrace[]
  ui_schema: HarnessDecisionUiSchema
  created_at: string
}

export interface HarnessDecisionMethod {
  method_id: string
  version: string
  decision_domain: string
  title: string
  description: string
  execution_engine: string
  policy_version: string
  default_autonomy: AutonomyLevel
  required_approver_role: string
  required_facts: string[]
  default_policy?: Record<string, unknown>
  default_assumptions?: Record<string, unknown>
  default_hard_constraints?: string[]
  l3_guardrails?: string[]
  fact_schema?: HarnessDecisionFactField[]
  policy_schema?: HarnessDecisionPolicyField[]
  tunable_params?: Array<Record<string, unknown>>
  stress_distributions?: Array<Record<string, unknown>>
  supports_forward_simulation?: boolean
  supports_vectorized_mc?: boolean
  ui_schema?: HarnessDecisionUiSchema
  golden_cases?: Array<{ case_id?: string; facts: Record<string, unknown> }>
}

export interface HarnessStaleDiffReport {
  expired: boolean
  facts_drifted: boolean
  evaluated_at: string
  valid_until: string
  checked_at: string
  original_fingerprint: string
  live_fingerprint: string
  option_id: string
  original_feasible: boolean
  live_feasible: boolean
  live_constraint_violations: string[]
  metric_diffs: Record<string, { evaluated?: number; live?: number; before?: number; after?: number; delta?: number }>
  summary: string
}

export interface HarnessDecisionExecutionResult {
  decision_id: string
  option_id?: string | null
  state: DecisionExecutionState
  autonomy_level: AutonomyLevel
  shadow_mode: boolean
  override_applied: boolean
  override_reason_code?: OverrideReasonCode | null
  override_note?: string
  task_id?: string | null
  action_receipts: Array<Record<string, unknown>>
  stale_diff?: HarnessStaleDiffReport | null
  contention_warnings: HarnessDecisionContentionWarning[]
  guardrail_violations: string[]
  idempotency_key?: string | null
  message: string
  executed_at: string
}

export interface HarnessDecisionLogRecord {
  decision_id: string
  request_id: string
  decision_domain: string
  method_id?: string | null
  trigger_event?: string
  status: DecisionStatus
  autonomy_level: AutonomyLevel
  governance_tier?: 'sandbox' | 'governed'
  economic_audit?: HarnessDecisionEconomicAudit | null
  dimensional_checks?: Array<{ expr: string; severity: string; message: string }>
  recommended_option_id?: string | null
  selected_option_id?: string | null
  execution_state?: string | null
  shadow_mode?: boolean
  owner?: string | null
  created_at: string
  updated_at?: string
  outcome_due_at?: string | null
  assigned_task_id?: string | null
  request?: Record<string, unknown>
  facts_snapshot?: Record<string, unknown>
  policy_snapshot?: Record<string, unknown>
  assumptions_snapshot?: Record<string, unknown>
  output?: HarnessDecisionOutput
  execution?: HarnessDecisionExecutionResult | null
  outcome?: Record<string, unknown> | null
  drift_report?: {
    decision_id: string
    option_id: string
    projected_metrics: Record<string, number>
    actual_metrics: Record<string, number>
    metric_drifts: Record<
      string,
      {
        projected?: number
        actual?: number
        absolute_drift?: number
        relative_drift?: number | null
        abs_diff?: number
        rel_diff?: number | null
      }
    >
    max_abs_relative_drift: number
    drifted: boolean
    drift_threshold: number
    observed_at: string
  } | null
}

export interface HarnessCalibrationProposal {
  proposal_id: string
  method_id: string
  category: 'override_pattern' | 'metric_drift' | 'assumption_bias'
  severity: 'info' | 'warning' | 'high'
  title: string
  evidence_count: number
  summary: string
  suggested_change: Record<string, unknown>
  requires_human_approval: boolean
}

export interface HarnessPolicyReplayReport {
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

export interface HarnessDecisionReservation {
  id: string
  decision_id: string
  option_id: string
  resource_key: string
  quantity: number
  unit?: string
  status: string
  owner?: string | null
  created_at: string
  expires_at: string
}

export interface HarnessDecisionTrigger {
  id: string
  name: string
  event_type: string
  condition: string
  decision_domain: string
  method_id?: string | null
  autonomy_level?: AutonomyLevel | null
  cooldown_seconds: number
  shadow: boolean
  enabled: boolean
  description?: string
  owner?: string | null
  last_fired_at?: string | null
  fire_count: number
  created_at: string
}

export interface HarnessDecisionStreamEvent {
  event: string
  data: Record<string, unknown>
}

export interface HarnessWebhookItem {
  id: string
  url: string
  events: string[]
  enabled: boolean
  allow_private: boolean
  has_secret: boolean
  description?: string
  created_at?: string
}

export interface HarnessWebhookDelivery {
  id: string
  webhook_id: string
  event_type: string
  session_id?: string
  url?: string
  ok: boolean
  status_code?: number | null
  attempts?: number
  latency_ms?: number
  error?: string | null
  created_at?: string | null
}

export interface HarnessRunVerifyResult {
  ok: boolean | null
  run_id: string
  artifacts_total?: number
  artifacts_corrupted?: string[]
  manifest?: Record<string, unknown>
}

export function streamEvaluateDecision(
  body: Record<string, unknown>,
  onEvent: (ev: HarnessDecisionStreamEvent) => void,
  onEnd: (end: { result?: HarnessDecisionOutput; error?: string; aborted?: boolean }) => void,
): () => void {
  const controller = new AbortController()
  const path = '/harness/decisions'
  let finalResult: HarnessDecisionOutput | undefined
  let streamError: string | undefined
  let currentEvent = 'message'
  let dataLines: string[] = []

  const flush = () => {
    if (dataLines.length === 0) return
    const raw = dataLines.join('\n').trim()
    dataLines = []
    if (!raw) return
    try {
      const parsed = parseBody(raw) as Record<string, unknown> | null
      if (parsed && typeof parsed === 'object') {
        if (currentEvent === 'decision.result') {
          finalResult = parsed as unknown as HarnessDecisionOutput
        } else if (currentEvent === 'decision.failed') {
          streamError = String(parsed.error || '决策评估失败')
        }
        onEvent({ event: currentEvent, data: parsed })
      }
    } catch {
      /* 忽略无法解析的流片段 */
    }
    currentEvent = 'message'
  }

  void (async () => {
    try {
      const res = await fetch(BASE + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream', ...actorHeader() },
        body: JSON.stringify({ ...body, stream: true }),
        signal: controller.signal,
      })
      if (!res.ok || !res.body) {
        const err = failure(res.status, res.statusText, await res.text().catch(() => ''), path)
        onEnd({ error: err.kind === 'network' ? NETWORK_MESSAGE : err.message })
        return
      }
      report(true)
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let idx: number
        while ((idx = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, idx).replace(/\r$/, '')
          buffer = buffer.slice(idx + 1)
          if (line === '') {
            flush()
          } else if (line.startsWith('event:')) {
            currentEvent = line.slice(6).trim() || 'message'
          } else if (line.startsWith('data:')) {
            dataLines.push(line.slice(5).trimStart())
          }
        }
      }
      buffer += decoder.decode()
      if (buffer.trim()) {
        for (const line of buffer.split('\n')) {
          const clean = line.replace(/\r$/, '')
          if (clean.startsWith('event:')) currentEvent = clean.slice(6).trim() || 'message'
          else if (clean.startsWith('data:')) dataLines.push(clean.slice(5).trimStart())
        }
      }
      flush()
      onEnd({ result: finalResult, error: streamError })
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
        onEnd({ aborted: true })
        return
      }
      onEnd({ error: NETWORK_MESSAGE })
    }
  })()

  return () => controller.abort()
}

export function streamDecisionJobEvents(
  jobId: string,
  afterSeq: number,
  onEvent: (ev: HarnessDecisionStreamEvent) => void,
  onEnd: (end: { job?: HarnessDecisionJob; error?: string; aborted?: boolean }) => void,
): () => void {
  const controller = new AbortController()
  const path = `/harness/decision-jobs/${encodeURIComponent(jobId)}/events?after_seq=${Math.max(0, Math.floor(afterSeq))}`
  let latestJob: HarnessDecisionJob | undefined
  let streamError: string | undefined
  let currentEvent = 'message'
  let dataLines: string[] = []

  const flush = () => {
    if (dataLines.length === 0) return
    const raw = dataLines.join('\n').trim()
    dataLines = []
    if (!raw) return
    try {
      const parsed = parseBody(raw) as Record<string, unknown> | null
      if (parsed && typeof parsed === 'object') {
        const innerData = (parsed.data && typeof parsed.data === 'object' ? parsed.data : parsed) as Record<string, unknown>
        if (innerData.job && typeof innerData.job === 'object') {
          latestJob = innerData.job as unknown as HarnessDecisionJob
        }
        if (currentEvent === 'decision.job.failed' && typeof innerData.error === 'string') {
          streamError = innerData.error
        }
        onEvent({ event: currentEvent, data: parsed })
      }
    } catch {
      /* 忽略非 JSON 心跳或片段 */
    }
    currentEvent = 'message'
  }

  void (async () => {
    try {
      const res = await fetch(BASE + path, {
        method: 'GET',
        headers: { Accept: 'text/event-stream', ...actorHeader() },
        signal: controller.signal,
      })
      if (!res.ok || !res.body) {
        const err = failure(res.status, res.statusText, await res.text().catch(() => ''), path)
        onEnd({ error: err.kind === 'network' ? NETWORK_MESSAGE : err.message })
        return
      }
      report(true)
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let idx: number
        while ((idx = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, idx).replace(/\r$/, '')
          buffer = buffer.slice(idx + 1)
          if (line === '') flush()
          else if (line.startsWith('event:')) currentEvent = line.slice(6).trim() || 'message'
          else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
        }
      }
      buffer += decoder.decode()
      if (buffer.trim()) {
        for (const line of buffer.split('\n')) {
          const clean = line.replace(/\r$/, '')
          if (clean.startsWith('event:')) currentEvent = clean.slice(6).trim() || 'message'
          else if (clean.startsWith('data:')) dataLines.push(clean.slice(5).trimStart())
        }
      }
      flush()
      onEnd({ job: latestJob, error: streamError })
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
        onEnd({ aborted: true })
        return
      }
      onEnd({ error: NETWORK_MESSAGE })
    }
  })()

  return () => controller.abort()
}

export const harness = {
  status: () => get<HarnessStatus>('/harness/status'),
  initWorkspace: () => post<Record<string, unknown>>('/harness/workspace/init', {}),
  syncWorkspace: () =>
    post<{
      synced_datasources?: string[]
      imported_metrics?: number
      synced_catalog_tables?: number
      synced_entities?: number
      synced_workflows?: string[]
    }>('/harness/workspace/sync', {}),
  exportWorkspace: () =>
    post<{
      caliber_files?: string[]
      catalog_files?: string[]
      workflow_files?: string[]
    }>('/harness/workspace/export', {}),
  listSessions: (limit = 50) =>
    get<{ count?: number; sessions: HarnessSessionItem[] }>(`/harness/sessions?limit=${limit}`),
  deleteSession: (sessionId: string) => del(`/harness/sessions/${encodeURIComponent(sessionId)}`),
  listPermissions: (opts?: string | { sessionId?: string; status?: 'pending' | 'all'; limit?: number }) => {
    const qs = new URLSearchParams()
    if (typeof opts === 'string') {
      if (opts) qs.set('session_id', opts)
    } else if (opts) {
      if (opts.sessionId) qs.set('session_id', opts.sessionId)
      if (opts.status) qs.set('status', opts.status)
      if (opts.limit) qs.set('limit', String(opts.limit))
    }
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ count: number; permissions: HarnessPermissionPending[] }>(`/harness/permissions${suffix}`)
  },
  replyPermission: (sessionId: string, requestId: string, decision: 'once' | 'always' | 'reject', note = '') =>
    post<{ id: string; status: string }>(
      `/harness/sessions/${encodeURIComponent(sessionId)}/permissions/${encodeURIComponent(requestId)}`,
      { decision, note },
    ),
  listWebhooks: () => get<{ count: number; webhooks: HarnessWebhookItem[] }>('/harness/webhooks'),
  registerWebhook: (body: {
    url: string
    events?: string[]
    secret?: string
    allow_private?: boolean
    description?: string
  }) => post<HarnessWebhookItem>('/harness/webhooks', body),
  deleteWebhook: (id: string) => del(`/harness/webhooks/${encodeURIComponent(id)}`),
  listWebhookDeliveries: (webhookId: string, limit = 50) =>
    get<{ webhook_id: string; count: number; deliveries: HarnessWebhookDelivery[] }>(
      `/harness/webhooks/${encodeURIComponent(webhookId)}/deliveries?limit=${limit}`,
    ),
  verifyRun: (runId: string) => get<HarnessRunVerifyResult>(`/harness/runs/${encodeURIComponent(runId)}/verify`),
  runBundleUrl: (runId: string) => `${BASE}/harness/runs/${encodeURIComponent(runId)}/bundle.html`,
  downloadRunProof: async (runId: string): Promise<{ blob: Blob; name: string | null }> => {
    const path = `/harness/runs/${encodeURIComponent(runId)}/proof.json`
    let res: Response
    try {
      res = await fetch(BASE + path, { headers: actorHeader() })
    } catch (e: any) {
      const err = new ApiError(0, NETWORK_MESSAGE, { kind: 'network', raw: `${e?.name ?? 'Error'}: ${e?.message ?? e}` })
      report(false, err)
      throw err
    }
    if (!res.ok) throw failure(res.status, res.statusText, await res.text().catch(() => ''), path)
    report(true)
    return { blob: await res.blob(), name: dispositionName(res.headers.get('Content-Disposition')) }
  },
  listDecisionMethods: (domain?: string) =>
    get<{ count: number; methods: HarnessDecisionMethod[] }>(
      domain ? `/harness/decision-methods?domain=${encodeURIComponent(domain)}` : '/harness/decision-methods',
    ),
  verifyDecisionMethodGolden: (methodId: string) =>
    post<{
      method_id: string
      total: number
      passed: number
      all_passed: boolean
      cases: Array<Record<string, unknown>>
    }>(`/harness/decision-methods/${encodeURIComponent(methodId)}/verify-golden`, {}),
  listDecisionPolicies: (methodId?: string) =>
    get<{
      count: number
      policies: Array<{
        policy_version: string
        method_id: string
        policy_overrides: Record<string, unknown>
        assumptions_override?: Record<string, unknown>
        published_by: string
        published_at: string
        note?: string
        source_replay_id?: string | null
        active: boolean
      }>
    }>(methodId ? `/harness/decision-policies?method_id=${encodeURIComponent(methodId)}` : '/harness/decision-policies'),
  publishDecisionPolicy: (body: {
    method_id: string
    policy_overrides: Record<string, unknown>
    assumptions_override?: Record<string, unknown>
    note?: string
    source_replay_id?: string | null
  }) => post<Record<string, unknown>>('/harness/decision-policies', body),
  rollbackDecisionPolicy: (methodId: string, policyVersion: string) =>
    post<Record<string, unknown>>(`/harness/decision-policies/${encodeURIComponent(methodId)}/rollback`, {
      policy_version: policyVersion,
    }),
  reviewCalibrationProposal: (proposalId: string, body: { status: 'accepted' | 'dismissed'; note?: string }) =>
    post<Record<string, unknown>>(`/harness/decision-logs/calibration/${encodeURIComponent(proposalId)}/review`, body),
  evaluateDecision: (body: Record<string, unknown>) =>
    post<HarnessDecisionOutput>('/harness/decisions', { ...body, stream: false }),
  listDecisionBlueprints: (opts?: { status?: string; industry?: string }) => {
    const qs = new URLSearchParams()
    if (opts?.status) qs.set('status', opts.status)
    if (opts?.industry) qs.set('industry', opts.industry)
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ count: number; blueprints: HarnessDecisionBlueprint[] }>(`/harness/decision-blueprints${suffix}`)
  },
  createDecisionBlueprint: (body: Record<string, unknown>) =>
    post<HarnessDecisionBlueprint>('/harness/decision-blueprints', body),
  deleteDecisionBlueprint: (blueprintId: string) =>
    del(`/harness/decision-blueprints/${encodeURIComponent(blueprintId)}`),
  solidifyDecisionBlueprint: (
    decisionId: string,
    body: { name?: string; industry?: string; description?: string } = {},
  ) =>
    post<{ ok: boolean; blueprint: HarnessDecisionBlueprint }>(
      `/harness/decisions/${encodeURIComponent(decisionId)}/solidify-blueprint`,
      body,
    ),
  draftDecision: (body: {
    mode?: 'problem' | 'data' | 'turn'
    problem?: string
    datasource?: string
    table?: string
    metric_keys?: string[]
    entity_keys?: string[]
    turn_id?: string
    mc_trials?: number
    use_llm?: boolean
    blueprint_id?: string
    force_draft?: boolean
  }) => post<HarnessDecisionDraftResult>('/harness/decisions/draft', body),
  getDecisionGroundingCatalog: (turnId?: string) =>
    get<{
      metrics: Array<{
        key: string
        name: string
        unit?: string
        description?: string
        source_id: string
        uri: string
        decision_role?: 'outcome_kpi' | 'control_lever' | 'observability'
        decision_role_label?: string
        actionable?: boolean
        dimension?: string
      }>
      entities: Array<{ key: string; label: string; description?: string; constraint_count: number; action_count: number; uri: string }>
      datasources: Array<{
        id: string
        name: string
        kind: string
        description?: string
        tables: Array<{ name: string; has_catalog: boolean; columns: string[] }>
      }>
      caliber_workflows: Array<{ workflow_id: string; name: string; published_version: number; uri: string }>
      blueprints?: HarnessDecisionBlueprint[]
      turn_context?: HarnessDecisionTurnContext | null
    }>(turnId ? `/harness/decisions/grounding-catalog?turn_id=${encodeURIComponent(turnId)}` : '/harness/decisions/grounding-catalog'),
  groundDecisionFacts: (body: { context_refs?: string[]; fact_bindings?: Record<string, string> }) =>
    post<{
      facts: Record<string, unknown>
      fact_timestamps: Record<string, string>
      evidence_refs: HarnessDecisionEvidenceRef[]
      ontology_hard_constraints: string[]
      ontology_action_bindings?: Array<{
        entity_key: string
        entity_label?: string
        capability: string
        rollback_capability?: string | null
        approval_role?: string | null
        description?: string
      }>
      ontology_freshness_ttl?: number | null
      catalog_diagnostics?: Array<{ ref: string; datasource: string; severity: string; code: string; message: string }>
      unresolved_refs: Array<{ ref: string; reason: string }>
      grounded_count: number
    }>('/harness/decisions/ground-facts', body),
  streamEvaluateDecision,
  getDecision: (decisionId: string) =>
    get<HarnessDecisionLogRecord>(`/harness/decisions/${encodeURIComponent(decisionId)}`),
  simulateDecision: (decisionId: string, body: Record<string, unknown>) =>
    post<HarnessDecisionOutput>(`/harness/decisions/${encodeURIComponent(decisionId)}/simulate`, body),
  executeDecision: (decisionId: string, body: Record<string, unknown>) =>
    post<HarnessDecisionExecutionResult>(`/harness/decisions/${encodeURIComponent(decisionId)}/execute`, body),
  rollbackDecision: (decisionId: string, body: { reason?: string; environment?: 'simulated' | 'test' | 'prod' }) =>
    post<{
      decision_id: string
      option_id?: string | null
      state: 'rolled_back' | 'rollback_partial' | 'rollback_failed'
      rollback_receipts: Array<Record<string, unknown>>
      message: string
      rolled_back_at: string
    }>(`/harness/decisions/${encodeURIComponent(decisionId)}/rollback`, body),
  replayDecisionPolicy: (body: Record<string, unknown>) =>
    post<HarnessPolicyReplayReport>('/harness/decisions/replay', body),
  listDecisionLogs: (limit = 50) =>
    get<{ count: number; logs: HarnessDecisionLogRecord[] }>(`/harness/decision-logs?limit=${limit}`),
  recordDecisionOutcome: (decisionId: string, body: Record<string, unknown>, driftThreshold = 0.1) =>
    post<Record<string, unknown>>(
      `/harness/decision-logs/${encodeURIComponent(decisionId)}/outcome?drift_threshold=${driftThreshold}`,
      body,
    ),
  getDecisionCalibration: (methodId?: string) =>
    get<{
      count?: number
      total_decisions?: number
      total_executed?: number
      total_overridden?: number
      override_rate?: number
      total_drifted?: number
      proposals: HarnessCalibrationProposal[]
      override_breakdown?: Record<string, number>
      drift_cases?: number
      analyzed_decisions?: number
    }>(
      methodId
        ? `/harness/decision-logs/calibration?method_id=${encodeURIComponent(methodId)}`
        : '/harness/decision-logs/calibration',
    ),
  listDecisionReservations: (activeOnly = true) =>
    get<{ count: number; reservations: HarnessDecisionReservation[] }>(
      `/harness/decision-reservations?active_only=${activeOnly}`,
    ),
  listDecisionTriggers: () =>
    get<{ count: number; triggers: HarnessDecisionTrigger[] }>('/harness/decision-triggers'),
  registerDecisionTrigger: (spec: Record<string, unknown>) =>
    post<HarnessDecisionTrigger>('/harness/decision-triggers', spec),
  deleteDecisionTrigger: (triggerId: string) =>
    del(`/harness/decision-triggers/${encodeURIComponent(triggerId)}`),
  fireDecisionEvent: (eventType: string, payload: Record<string, unknown>) =>
    post<{
      event_type: string
      matched_count: number
      triggered?: Array<{
        trigger_id: string
        trigger_name: string
        decision_id?: string
        status?: string
        recommended_option_id?: string | null
        shadow?: boolean
      }>
      skipped?: Array<{
        trigger_id: string
        trigger_name: string
        reason?: string
      }>
      evaluated?: Array<{
        trigger_id: string
        trigger_name: string
        decision_id?: string
        status?: string
        skipped?: boolean
        reason?: string
      }>
    }>('/harness/decision-triggers/fire', { event_type: eventType, payload }),
  createDecisionJob: (body: {
    kind: DecisionJobKind
    request?: Record<string, unknown>
    replay?: Record<string, unknown>
    event_type?: string
    payload?: Record<string, unknown>
  }) => post<HarnessDecisionJob>('/harness/decision-jobs', body),
  listDecisionJobs: (opts: { activeOnly?: boolean; kind?: DecisionJobKind; limit?: number } = {}) => {
    const qs = new URLSearchParams()
    if (opts.activeOnly) qs.set('active_only', 'true')
    if (opts.kind) qs.set('kind', opts.kind)
    if (opts.limit) qs.set('limit', String(opts.limit))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ count: number; active_count: number; jobs: HarnessDecisionJob[] }>(`/harness/decision-jobs${suffix}`)
  },
  getDecisionJob: (jobId: string) => get<HarnessDecisionJob>(`/harness/decision-jobs/${encodeURIComponent(jobId)}`),
  cancelDecisionJob: (jobId: string) =>
    post<HarnessDecisionJob>(`/harness/decision-jobs/${encodeURIComponent(jobId)}/cancel`, {}),
  streamDecisionJobEvents,
}
