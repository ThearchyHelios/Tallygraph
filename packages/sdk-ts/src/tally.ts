/** The server selects the implementation and supplies the evidence. Dates use [start, end). */
export type TallyPeriod = { start: string; end: string }
export type TallyOperation = 'C01' | 'C02' | 'C03' | 'C04' | 'C05' | 'C06' | 'C07' | 'C08' | 'C09' | 'C10'
export type TallyReference =
  | { kind: 'actual'; period: TallyPeriod; previous?: false }
  | { kind: 'actual'; previous: true }
  | { kind: 'target' | 'statistical' | 'forecast' | 'scenario'; approved_id: string }

export interface TallyOptions {
  groups?: string[]
  operations?: TallyOperation[]
  preferred?: TallyOperation[]
  players?: 'direct' | 'underlying'
  method?: 'auto' | 'integral' | 'shapley' | 'lmdi'
  search?: { depth?: number; limit?: number; support?: number; max_candidates?: number; direction?: 'both' | 'up' | 'down' }
}

export interface TallyRequest extends TallyOptions {
  release_id: string
  period: TallyPeriod
  reference?: TallyReference | null
  source_ids?: string[]
  filters?: { dimension: string; members: string[]; op?: 'in' | 'exclude'; wording?: string }[]
  as_of?: string | null
  implementation?: string | null
  question?: string
  row_budget?: number
  query_budget?: number
  timeout_s?: number
}

type Json = Record<string, unknown>
export type TallyPredicateV2 =
  | { op: 'leaf'; leaf: {
      term_id: string
      op: 'eq' | 'ne' | 'gt' | 'ge' | 'lt' | 'le' | 'in' | 'not_in' | 'is_null' | 'present'
      values?: (string | number | boolean)[]
    } }
  | { op: 'all' | 'any'; children: TallyPredicateV2[] }
  | { op: 'not'; children: [TallyPredicateV2] }

export interface TallyDisplaySpec {
  filters?: TallyRequest['filters']
  order_by?: 'value_desc' | 'value_asc' | 'contribution_abs_desc' | 'member_asc'
  limit?: number | null
  include_hidden_summary?: boolean
}

export type TallyAssuranceLevel = 'L1' | 'L2' | 'L3'
export interface TallyRequestV2 {
  release_id: string
  purpose?: 'explore' | 'workflow' | 'monitor' | 'report' | 'investigation' | 'restate'
  period: TallyPeriod
  reference_period?: TallyPeriod | null
  groups?: string[]
  scope_filters?: TallyPredicateV2 | null
  display?: TallyDisplaySpec | null
  as_of?: string | null
  requested_assurance?: TallyAssuranceLevel
  query_budget?: number
  timeout_s?: number
}

export type TallyBiTemporalMode = 'ordered_data_first' | 'ordered_rule_first' | 'symmetric'
export interface TallyBiTemporalRequest {
  original_release_id: string
  current_release_id: string
  period: TallyPeriod
  as_of_before: string
  as_of_after: string
  mode?: TallyBiTemporalMode
  groups?: string[]
  scope_filters?: TallyPredicateV2 | null
  key?: string
}

/** Exact decimals or fractions, in the unit returned by the attribution method. */
export type TallyBiTemporalAttributionResult = {
  method: `bitemporal.${TallyBiTemporalMode}/1`
  period: TallyPeriod
  as_of_before: string
  as_of_after: string
  unit: string
  coordinates: Json
  uncertain_items: string[]
} & ({
  status: 'verified'
  original_reported: string
  current_restated: string
  total_delta: string
  data_revision_delta: string
  qualification_and_rule_delta: string
} | {
  status: 'insufficient_evidence'
  original_reported: string | null
  current_restated: string | null
  total_delta: null
  data_revision_delta: null
  qualification_and_rule_delta: null
})

export interface TallyMetricDag {
  parent_release_id: string
  dependency_digest: string
  topological_releases: string[]
  nodes: {
    release_id: string
    name: string
    version: number
    minimum_publish_level: TallyAssuranceLevel
    has_local_facts: boolean
    references: Record<string, string>
  }[]
}

/** Public business coordinates. Physical source pins stay in the host's sealed record. */
export interface TallyCommonWatermarkClosure {
  parent_release_id: string
  parent_fingerprint: string
  period: TallyPeriod
  as_of: string | null
  calendar: {
    zone: string; cutoff: string; closed_through: string | null; require_closed: boolean
    shifts: Record<string, string>; exceptions: Record<string, string>
  }
  dependencies: {
    release_id: string
    object_id: string
    version: number
    release_fingerprint: string
    graph_fingerprint: string
    referenced_nodes: string[]
    unit: string
    achieved_level: TallyAssuranceLevel
    latest_closed_watermark: string | null
    parent_total: string
  }[]
  parent_has_local_facts?: boolean
  parent_local_watermark?: string | null
  parent_local_achieved_level?: TallyAssuranceLevel | null
  common_watermark: string | null
  minimum_achieved_level: TallyAssuranceLevel
  incomplete_watermarks: string[]
}

export interface TallyAnalysisGoal {
  goal: 'read' | 'compare' | 'locate_drivers' | 'formula_decompose' | 'multi_dim_discover' | 'restate'
  comparing?: boolean
  groups?: string[]
  preferred_methods?: string[]
  allow_auto_axis?: boolean
  max_plan_nodes?: number
  max_query_cost?: number
}

export interface TallyObservationReuse {
  observation_id: string
  release_fingerprint: string
  side: 'target' | 'reference'
  period: TallyPeriod
  as_of: string | null
  groups: string[]
  actor_domain: string
  source_pins_digest: string
}

export interface TallyAnalysisPlanV3 {
  edition: 'tae.graph/3.0.0'
  plan_id: string
  release_fingerprint: string
  actor_domain: string
  source_pins_digest: string
  goal: Required<TallyAnalysisGoal>
  period: TallyPeriod
  reference_period: TallyPeriod | null
  as_of: string | null
  selected_steps: {
    step_id: string
    operation: TallyOperation
    method_id: string
    required: boolean
    sides: ('target' | 'reference')[]
    groups: string[]
    estimated_cost: number
    reused_observations: TallyObservationReuse[]
    required_proofs: string[]
  }[]
  rejected_methods: { method_id: string; operation: TallyOperation; code: string; reason: string }[]
  pruned_dominated: string[]
  unexplored_branches: string[]
  explored_nodes: number
  explored_cost: number
  complete: boolean
}

export interface TallyAxisDiscoveryResult {
  criterion: string
  required_facts: string[]
  selected_axis: string | null
  common_axes: {
    term_id: string
    label: string
    origin: 'direct_fact' | 'static_relation' | 'temporal_relation'
    identity_signature: string
    temporal_mode: 'static' | 'scd2_interval' | 'as_of'
    temporal_anchor: 'fact_day' | 'period_end' | 'as_of_date'
    fact_coverage: string[]
    eligible: boolean
  }[]
  rejected_axes: { term_id: string; reason: string; code: string }[]
}

export interface TallyMultiDimSearchResult {
  method: 'joint.bounded_abs/2'
  search_scope: 'global'
  additive: false
  groups: string[]
  unit: string
  total_cells: number
  certified_cells?: { members: string[]; support: [number, number]; net: string }[]
  candidates: {
    candidate_id: string
    predicate: Record<string, string>
    labels: string[]
    cells: number[]
    support: [number, number]
    global_net: string
    abs_upper_bound: string
    cancellation_ratio: string
    rank: number
    reserved_for_cancellation: boolean
    local: Json | null
  }[]
  searched_axes: string[][]
  unvisited_axes: string[][]
  marginal_cancellation_reserved: number
  visited: number
  unsupported: number
  eligible: number
  cutoff_ties: number
  complete: boolean
  scope_disclosure: string
  coverage: { basis: 'global'; covered: number[]; union: string; uncovered: string; unit: string } | null
}

export interface TallyPlanAnalysisRequest {
  request: TallyRequestV2
  goal: TallyAnalysisGoal
  reuse_record_ids?: string[]
}

export interface TallyAnalysisPreview extends TallyPlanV2 {
  edition: 'tae.graph/3.0.0'
  groups: string[]
  analysis_plan: TallyAnalysisPlanV3
  axis_discovery: TallyAxisDiscoveryResult
}

export interface TallyDiscoveryRequest extends Omit<TallyPlanAnalysisRequest, 'goal'> {
  key: string
  plan_id?: string | null
  goal?: TallyAnalysisGoal & { goal: 'multi_dim_discover'; comparing: true }
  search?: TallyOptions['search']
  cancellation_budget?: number
}

export interface TallyDiscoveryResult extends TallyResultV2 {
  analysis_plan: TallyAnalysisPlanV3
  axis_discovery: TallyAxisDiscoveryResult
  search: TallyMultiDimSearchResult
  committed_result_digest: string
}

export interface TallyPlanV2 {
  edition?: 'tae.graph/3.0.0'
  groups?: string[]
  dag?: TallyMetricDag
  analysis_plan?: TallyAnalysisPlanV3
  axis_discovery?: TallyAxisDiscoveryResult
  plan_id: string
  trust_label: string
  assurance: { target_level: TallyAssuranceLevel; requested_level: TallyAssuranceLevel; allow_empty_days: boolean }
  engine: 'sql_pushdown' | 'hybrid_streaming' | 'python_exact_ref' | 'composite' | 'graph'
  source_pins: Record<string, string>
  dimensions: Record<string, string>
  rendered_definition: string
  rendered_population: string
}

export interface TallyAssuranceReceipt {
  achieved_level: TallyAssuranceLevel
  requested_level: TallyAssuranceLevel
  trust_label: string
  allow_empty_days: boolean
  verified_empty_days: string[]
  missing_days: string[]
  missing_keys_count: number
  extra_keys_count: number
  duplicate_keys_count: number
  control_digest: string | null
  numeric_mode: 'strict_exact' | 'bounded_decimal'
  claim_limits: string[]
  fact_proofs?: Record<string, {
    fact_id: string
    achieved_level: TallyAssuranceLevel
    raw_row_count: number
    verified_empty_days: string[]
    missing_days: string[]
    control_digest: string | null
    join_proofs: {
      edge_id: string
      role: string
      temporal_mode: 'static' | 'scd2_interval' | 'as_of'
      temporal_anchor: 'fact_day' | 'period_end' | 'as_of_date'
      joined_rows: number
      unmatched_rows: number
      overlap_violations: number
    }[]
  }>
}

export interface TallyClaimV2 {
  id: string
  kind: TallyOperation
  scope: string
  basis: string[]
  payload: Json & { assurance: Partial<Record<'target' | 'reference', TallyAssuranceReceipt>> }
  status: 'verified'
  limit: string
}

export interface TallyResultV2 {
  dag?: TallyMetricDag
  watermark_closure?: TallyCommonWatermarkClosure
  reference_watermark_closure?: TallyCommonWatermarkClosure
  reused_child_aliases?: Record<string, string>
  analysis_plan?: TallyAnalysisPlanV3
  axis_discovery?: TallyAxisDiscoveryResult
  search?: TallyMultiDimSearchResult
  committed_result_digest?: string
  id: string
  record_id: string
  kind: 'analysis_v2'
  release_id: string
  action_id: string
  fingerprint: string
  plan_id: string
  trust_label: string
  engine: TallyPlanV2['engine']
  assurance: TallyAssuranceReceipt
  aggregate_rows: number
  parent_total: string
  parent_operands: Record<string, string>
  analysis: Omit<NonNullable<TallyResult['analysis']>, 'claims' | 'checks'> & {
    checks: {
      operation: TallyOperation
      state: 'satisfied' | 'unknown' | 'violated'
      code: string
      message: string
      claim_limit?: string
      limit?: string
    }[]
    edition: string
    plan?: TallyAnalysisPlanV3
    axis_discovery?: TallyAxisDiscoveryResult
    status: 'complete' | 'partial'
    claims: TallyClaimV2[]
    options: TallyOptions & { display?: TallyDisplaySpec }
    needs: Json[]
    receipts: Partial<Record<TallyOperation, Json>>
  }
  claims: TallyClaimV2[]
  displayed_rows: (Json & { members: string[]; net?: string; value?: string | null })[]
  hidden_net: string | Json | null
  notices: Json[]
}

export interface TallyExecutionVerificationV2 {
  id: string
  verified: boolean
  scope: 'sealed_execution_results'
  trust_label: string
  edition: string
  checks: string[]
  notices: Json[]
}

export interface TallyBiTemporalVerificationV2 {
  id: string
  verified: boolean
  scope: 'bitemporal'
  edition: TallyBiTemporalAttributionResult['method']
  checks: ('identity' | 'source_pins' | 'fact_proofs' | 'as_of' | 'attribution' | 'original_record')[]
}

export type TallyVerificationV2 = TallyExecutionVerificationV2 | TallyBiTemporalVerificationV2

export interface TallyPlan extends Json {
  plan_id: string
  request: TallyRequest
  status: 'ready' | 'partial' | 'blocked'
  choices: Json[]
  selected: string | null
}

export type TallyInvestigation = ({ anchor: string } | { release_id: string; scope_id: string }) & {
  hypothesis: string
  subject: string
  start: string
  end: string
  known_at: string
  previous?: string
  row_budget?: number
  query_budget?: number
  timeout_s?: number
}

export type TallyRosterBinding = {
  mode: 'L3_roster_snapshot' | 'L2_batch_control' | 'L1_explore_only'
  source_id: string | null
  table: string | null
  snapshot_id: string | null
  content_digest: string
  row_count: number
  independent_attested: boolean
  allow_empty_days: boolean
}
export type TallyRosterSelection = { table: string; day: string; keys: string[]; date_kind?: 'business_date' | 'local_time' | 'instant' }
export type TallyBatchSelection = { table: string; day: string; count: string }
export type TallyPacketRequest = {
  revision: number
  variant_index: number
  period: TallyPeriod
  as_of?: string | null
  roster?: TallyRosterSelection
  batch?: TallyBatchSelection
  fact_controls?: Record<string, TallyRosterSelection | TallyBatchSelection>
  effective_view_proofs?: Record<string, string>
  allow_empty_days?: boolean
  glossary_overrides?: Record<string, string>
}
export type TallyExceptionDisposition = {
  item_id: string
  action: 'apply' | 'exclude' | 'defer'
  note?: string
}
export interface TallyReviewPacket {
  packet_id: string
  actor_id: string
  study_id: string
  head_revision: number
  selected_variant_index: number
  period: TallyPeriod
  option_digest: string
  authority_digest: string
  evidence_digest: string
  rendered_definition: string
  rendered_population: string
  achieved_assurance: 'L1' | 'L2' | 'L3'
  recommended_roster: TallyRosterBinding | null
  as_of?: string | null
  fact_controls?: Record<string, TallyRosterBinding>
  semantic_projection?: Record<'proposal_digest' | 'facts_digest' | 'relations_digest' | 'rule_layers_digest' | 'controls_digest' | 'combined_digest', string>
  rule_conflicts?: {
    left_layer_id: string
    right_layer_id: string
    target_scope: string
    proof_status: 'counterexample_proved' | 'mdd_unknown_fail_closed'
    relation: 'different' | 'wider' | 'narrower' | 'unknown'
    overlap_window: TallyPeriod | null
    typed_witness: Json | null
    witness_description: string
    overlapping_domain_digest: string
  }[]
  contrasts: {
    contrast_id: string
    summary: string
    affected_row_count: number
    variant_values: Record<string, string>
    sample_witnesses: Json[]
  }[]
  exceptions: {
    item_id: string
    source_span: string
    summary: string
    kind: 'conflict' | 'unmapped_constraint' | 'reextract_diff' | 'domain_anomaly'
    default_suggestion: TallyExceptionDisposition['action']
  }[]
}
export interface TallyRegistrationCommandV2 {
  packet_id: string
  study_id: string
  expected_head_revision: number
  option_digest: string
  variant_index: number
  period: TallyPeriod
  roster_binding: TallyRosterBinding
  fact_controls?: Record<string, TallyRosterBinding>
  assurance_level: 'L2' | 'L3'
  exception_dispositions: TallyExceptionDisposition[]
  glossary_overrides?: Record<string, string>
  confirm_semantics: true
  confirm_authority: true
}

export interface TallyResult extends Json {
  trust_label?: string
  id: string
  kind: 'observation' | 'analysis' | 'investigation' | 'version' | 'report'
  fingerprint: string
  tier?: 'formal' | 'degraded' | 'withheld'
  observations: Record<string, Json>
  analysis?: {
    comparison: ({ value: string; unit: string; label: string; base: string; current: string } & Json) | null
    missing: TallyOperation[]
    views: Partial<Record<TallyOperation, Json>>
    checks: Json[]
    claims: Json[]
  }
  notices: Json[]
}

function segment(id: string) {
  if (!id || id === '.' || id === '..' || id.includes('/')) throw new Error('Expected a single TallyGraph identifier')
  return encodeURIComponent(id)
}

export function createTallyClient(requestJson: <T>(path: string, init?: RequestInit) => Promise<T>) {
  const root = '/api/tally'
  const post = <T>(path: string, data: unknown) =>
    requestJson<T>(root + path, { method: 'POST', body: JSON.stringify(data) })
  const record = (id: string) => '/records/' + segment(id)
  return {
    buildReviewPacket: (study: string, body: TallyPacketRequest) =>
      post<TallyReviewPacket>('/learning/' + segment(study) + '/review-packet', body),
    registerV2: (body: TallyRegistrationCommandV2) =>
      post<Json>('/learning/' + segment(body.study_id) + '/register-v2', body),
    trial: (study: string, revision: number, requestId: string, options: { period?: TallyPeriod; as_of?: string | null } = {}) =>
      post<Json>('/learning/' + segment(study) + '/trial', { ...options, revision, request_id: requestId }),
    catalog: (history = false) => requestJson<{ releases: (Json & { release_id: string; name: string })[] }>(
      root + '/catalog?history=' + history),
    release: (id: string) => requestJson<Json>(root + '/releases/' + segment(id)),
    resolve: (text: string, options: { release_id?: string; source_ids?: string[] } = {}) =>
      post<Json & { request?: Partial<TallyRequest>; status: 'clarify' | 'review' }>('/resolve', { text, ...options }),
    plan: (request: TallyRequest) => post<TallyPlan>('/plan', request),
    planV2: (request: TallyRequestV2) => post<TallyPlanV2>('/v2/plan', request),
    planAnalysis: (body: TallyPlanAnalysisRequest) => post<TallyAnalysisPreview>('/v2/plan-analysis', body),
    discover: (body: TallyDiscoveryRequest) => post<TallyDiscoveryResult>('/v2/discover', body),
    executeV2: (request: TallyRequestV2, planId: string | null, key: string,
      options?: Omit<TallyPlanAnalysisRequest, 'request'> & Pick<TallyDiscoveryRequest, 'search' | 'cancellation_budget'>) =>
      post<TallyResultV2>('/v2/execute', { ...options, request, plan_id: planId, key }),
    restateBitemporal: (request: TallyBiTemporalRequest) =>
      post<TallyBiTemporalAttributionResult>('/v2/restate', request),
    restateRecordBitemporal: (id: string, request: {
      release_id: string; as_of_before?: string; as_of_after: string; mode?: TallyBiTemporalMode; key?: string
    }) => post<TallyBiTemporalAttributionResult>(record(id) + '/restate', request),
    verifyV2: (id: string) => post<TallyVerificationV2>('/v2' + record(id) + '/verify', {}),
    execute: (request: TallyRequest, planId: string, key: string, allowPartial = false) =>
      post<TallyResult>('/execute', { request, plan_id: planId, key, allow_partial: allowPartial }),
    read: (id: string) => requestJson<TallyResult>(root + record(id)),
    verify: (id: string) => post<Json & { verified: boolean; scope: string }>(record(id) + '/verify', {}),
    overlap: (id: string, ids: string[]) => post<Json & { union: string; intersection: string }>(
      record(id) + '/overlap', { ids }),
    reanalyze: (request: { anchor: string; options: TallyOptions; reference_id?: string; approved?: TallyReference; single?: boolean }, key: string) =>
      post<TallyResult>('/reanalyze', { request, key }),
    planSupplement: (id: string, options: TallyOptions) => post<TallyPlan>(record(id) + '/supplement/plan', options),
    supplement: (id: string, options: TallyOptions, planId: string, key: string) =>
      post<TallyResult>(record(id) + '/supplement', { options, plan_id: planId, key }),
    leads: (id: string) => requestJson<Json & { candidates: Json[]; skipped: Json[] }>(root + record(id) + '/investigations'),
    planInvestigation: (request: TallyInvestigation) => post<Json & { plan_id: string }>('/investigations/plan', request),
    investigate: (request: TallyInvestigation, planId: string, key: string) =>
      post<TallyResult>('/investigations', { request, plan_id: planId, key }),
    versions: (request: { old: string; new: string; mode: 'restate' | 'ordered' | 'symmetric' }, key: string) =>
      post<TallyResult>('/versions', { request, key }),
  }
}
