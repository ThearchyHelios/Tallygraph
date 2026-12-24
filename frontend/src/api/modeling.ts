import { get, patch, post, put, request } from './http'
import type { DataSource } from '../types'
import type { MonitoringTargetConfig, MonitoringWatch } from './monitoring'

export interface ModelingProgressStep {
  key: string
  label: string
  status: string
  detail: string
  error?: string
}

export interface ModelingSourceDoc {
  id: string
  workspace_id: string
  doc_role: 'business_spec' | 'reference_answer' | 'data_dictionary' | 'supplement'
  doc_group_key: string
  version_label: string
  title: string
  filename: string
  content_hash: string
  attachment_id: string | null
  kb_document_id: string | null
  table_count: number
  excerpt: string
  source_meta: Record<string, unknown>
  parse_status: string
  created_by: string
  created_at: string | null
}

export interface ModelingProvenance {
  doc_id?: string
  doc_title: string
  version_label: string
  location: string
  excerpt: string
}

export interface ModelingVerificationComparison {
  period: string
  grain?: string
  scope: Record<string, unknown>
  scope_label?: string
  live_value: number | null
  candidate_value: number | null
  reference_value: number | null
  reference_source: string
  doc_title?: string
  sheet?: string
  row_number?: number
  location?: string
  diff_vs_reference: number | null
  diff_vs_live: number | null
  tolerance: number
  status: 'verified' | 'failed' | 'unverified' | 'conflict' | 'missing_data' | 'not_applicable'
  message?: string
}

export interface ModelingAiAudit {
  status: 'llm_validated' | 'llm_failed_fallback' | 'offline_deterministic'
  called: boolean
  is_real_llm: boolean
  provider: string
  model: string
  usage?: Record<string, unknown>
  latency_ms?: number
  fallback_reason?: string | null
  validated_counts?: { terms: number; mappings: number; conflicts: number }
  rejected_counts?: { sql_or_forbidden: number; invalid_schema_mappings: number; unverified_quotes: number }
}

export interface ModelingEdgeCheck {
  code: string
  label: string
  status: 'passed' | 'warning' | 'failed' | 'not_applicable'
  detail: string
}

export interface ModelingCandidate {
  id: string
  workspace_id: string
  kind:
    | 'metric'
    | 'entity'
    | 'factor_link'
    | 'upstream_driver'
    | 'entity_relation'
    | 'event_binding'
    | 'business_rule'
    | 'unknown_code'
  candidate_key: string
  label: string
  status: 'proposed' | 'conflict' | 'confirmed' | 'verified' | 'rejected' | 'deferred' | 'delegated_to_tech' | 'published'
  verification_status: 'unverified' | 'verified' | 'verified_restricted' | 'failed' | 'not_applicable'
  epistemic_type: 'math_identity' | 'statistical_association' | 'field_confirmed_cause' | 'business_rule' | 'data_mapping'
  applicable_scope: Record<string, unknown>
  payload: Record<string, unknown>
  has_local_overrides: boolean
  local_override_fields: string[]
  provenance: ModelingProvenance[]
  verification_report: {
    status?: string
    verified_at?: string
    tolerance?: number
    scope?: Record<string, unknown>
    periods?: string[]
    has_independent_reference?: boolean
    self_verification_forbidden_note?: string
    input_hash?: string
    coverage?: {
      required_count: number
      verified_count: number
      failed_count: number
      conflict_count: number
      missing_count: number
      unverified_count: number
      coverage_pct: number
    }
    comparisons?: ModelingVerificationComparison[]
    drilldown?: { dimensions: string[]; rows: Array<Record<string, unknown>> }
    edge_checks?: ModelingEdgeCheck[]
    error?: string | null
    applicable_scope?: Record<string, unknown>
  }
  target_ref: string
  draft_changes?: Array<{field: string; label: string; previous?: unknown; draft: unknown}> | null
  pending_revision?: {
    review_ref: string
    title: string
    version: string
    fields: ModelingV2DiffResult['diff_items'][number]['fields']
    impact?: { watches: number; plans: number; metrics: number }
  } | null
  blocks_formal_alert: boolean
  decision_reason: string
  decided_by: string | null
  decided_at: string | null
  revision: number
}

export interface ModelingQuestionOption {
  key: string
  label: string
  business_effect: string
  sample_value?: string
}

export interface ModelingQuestion {
  id: string
  workspace_id: string
  question_key: string
  category: string
  priority: 'high' | 'medium' | 'low'
  assigned_role: 'business_owner' | 'domain_owner' | 'tech_builder'
  title: string
  business_context: string
  recommended_option: string
  options: ModelingQuestionOption[]
  provenance: ModelingProvenance[]
  sample_comparison: Record<string, unknown>
  impact_summary: Record<string, unknown>
  blocks_candidate_keys: string[]
  status: 'open' | 'answered' | 'deferred' | 'delegated' | 'rejected' | 'withdrawn'
  selected_option: string | null
  custom_answer: string
  answer_reason: string
  answered_by: string | null
  answered_at: string | null
  can_withdraw: boolean
  audit_log: Array<Record<string, unknown>>
  revision: number
}

export interface ModelingRelationshipGraph {
  nodes: Array<{
    id: string
    kind: string
    candidate_key: string
    label: string
    status: string
    verification_status: string
    epistemic_type: string
    applicable_scope: Record<string, unknown>
    provenance_count: number
  }>
  edges: Array<{
    id: string
    source: string
    target: string
    relation_label: string
    epistemic_type: string
    status: string
    verification_status: string
    applicable_scope?: Record<string, unknown>
    candidate_key: string
  }>
}

export interface ModelingPublishSnapshot {
  id: string
  snapshot_version: number
  action: 'publish' | 'rollback'
  status: string
  selected_candidate_keys: string[]
  applied_summary: Record<string, unknown>
  rolled_back_from_version: number | null
  reason: string
  actor: string
  created_at: string | null
}

export interface ModelingWorkspaceSummary {
  id: string
  name: string
  description: string
  domain_label: string
  status: string
  source_ids: string[]
  owner: string
  revision: number
  active_snapshot_version: number
  progress_steps: ModelingProgressStep[]
  last_analysis_summary: Record<string, unknown>
  last_error: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ModelingOnboardingStep {
  key: 'data_source' | 'documents' | 'analyze' | 'confirm' | 'reconcile' | 'publish'
  label: string
  status: 'done' | 'current' | 'blocked' | 'pending'
  summary: string
}

export interface ModelingOnboardingBlocker {
  step_key: string
  code: string
  title: string
  reason: string
  fix_action: string
  target_tab: 'import' | 'questions' | 'graph' | 'verify' | 'maintenance'
  can_retry: boolean
}

interface DomainPackMetadata {
  id: string
  title: string
  version: number
  calendars?: Record<string, string>
  guidance?: DomainGuidance
}

interface DomainGuidance {
  dimension_label?: string
  subgrain_label?: string
  spec_example?: string
  revision_example?: string
  investigation_hints?: string[]
  validation_hints?: string[]
}

export type MetricKind = 'ratio' | 'sum' | 'count' | 'distinct_count' | 'average' | 'weighted_average' | 'last' | 'growth'
export type MetricGrain = 'day' | 'week' | 'month'
export type RatioPolicy = 'share' | 'unbounded'

export interface ModelingBusinessSettings {
  domain_pack?: string | DomainPackMetadata
  timezone: string
  stored_timezone: string
  timestamp_kind: 'auto' | 'explicit_offset' | 'naive_with_stored_tz' | 'date_only' | 'require_offset_or_stored_tz'
  business_day_cutoff_hour: number
  calendar_ref: string
  shift_mode: 'none' | 'single_shift' | 'two_shift' | 'three_shift' | 'continuous_24h' | 'custom'
  non_working_days: string[]
  non_working_dates?: string[]
  event_window_lag_periods: number | null
}

export interface ModelingDocumentChangeImpact {
  changed_at: string
  changed_doc_title: string
  changed_doc_role: string
  has_existing_model: boolean
  affected_candidates: Array<{
    candidate_key: string
    label: string
    kind: string
    verification_status: string
    needs_reverify: boolean
  }>
  affected_live_metrics: string[]
  affected_watches: Array<{
    watch_id: string
    name: string
    metric_key: string
    state: string
    protection_note: string
  }>
  historical_results: {
    observations_count: number
    incidents_count: number
    sealed_reports_note: string
  }
  next_steps: string[]
}

export interface ModelingOnboardingState {
  is_rehearsal: boolean
  workspace_kind: 'formal' | 'rehearsal'
  current_step_key: string
  steps: ModelingOnboardingStep[]
  blockers: ModelingOnboardingBlocker[]
  config_advisories?: Array<{
    code: string
    level: 'info' | 'warning' | 'error'
    title: string
    message: string
  }>
  domain_options?: { packs: DomainPackMetadata[]; calendars: Record<string, string>; guidance?: DomainGuidance }
  selected_pack?: DomainPackMetadata | null
  business_settings: ModelingBusinessSettings
  draft_checkpoint: {
    last_active_tab?: string
    draft_note?: string
    saved_at?: string
    saved_by?: string
  }
  last_document_change_impact?: ModelingDocumentChangeImpact | null
  source_change_invalidation?: {
    changed_at: string
    old_source_ids: string[]
    new_source_ids: string[]
    reason: string
  } | null
  linked_sources: Array<{
    id: string
    name: string
    kind: string
    origin: string
    enabled: boolean
    readonly: boolean
    table_count: number
    ready: boolean
    schema_stale: boolean
    schema_synced_at: string | null
    last_checked_at: string | null
    last_check_ok: boolean | null
    last_error: string | null
  }>
  available_schema_tables: Record<string, string[]>
}

export interface ModelingSamplePack {
  pack_id: string
  title: string
  industry: string
  is_synthetic: boolean
  renamed_schema: boolean
  summary: string
  files: Array<{
    file_key: string
    filename: string
    role: string
    label: string
    download_url: string
  }>
}

export type ModelingSourceOption = Pick<DataSource, 'id' | 'name' | 'kind' | 'enabled' | 'table_count' | 'origin' | 'introspect_job'>

export interface DataSourcePreflightResult {
  ok: boolean
  kind: string
  error_category: string
  summary: string
  next_action: string
  elapsed_ms: number
  checks: Array<{
    key: string
    label: string
    status: 'passed' | 'failed' | 'warning' | 'skipped'
    message: string
    fix_hint: string
  }>
  table_count: number
  sample_tables: string[]
  available_schemas: string[]
  url: string
}

export interface ModelingWorkspaceDetail extends ModelingWorkspaceSummary {
  target_candidate?: string
  caller_role: 'business_user' | 'domain_owner' | 'builder'
  can_publish: boolean
  can_view_technical: boolean
  onboarding_state?: ModelingOnboardingState
  documents: ModelingSourceDoc[]
  candidates: ModelingCandidate[]
  questions: ModelingQuestion[]
  open_question_count: number
  snapshots: ModelingPublishSnapshot[]
  relationship_graph: ModelingRelationshipGraph
}

export interface ModelingImpactPreview {
  change_policy?: { kinds: string[]; title: string; consequence: string; actions: string[]; recalculates: boolean }
  ok: boolean
  workspace_id: string
  workspace_revision: number
  can_publish: boolean
  selected_count: number
  selected_candidates: Array<{
    candidate_key: string
    kind: string
    label: string
    status: string
    verification_status: string
  }>
  blockers: Array<{ code: string; candidate_key: string; message: string; question_id?: string }>
  warnings?: string[]
  ownership_mode?: string
  source_binding_digest?: string
  planned_targets?: {
    metrics?: Record<string, { base_key: string; target_key: string; action: string }>
    entities?: Record<string, { base_key: string; target_key: string; action: string }>
  }
  affected_metrics: string[]
  affected_watches: Array<{
    watch_id: string
    name: string
    metric_key: string
    state: string
    active_version: number | null
    revision: number
    drift_risk: boolean
    protection_note: string
  }>
  affected_incidents_count: number
  affected_surfaces: string[]
  can_publish_primary_without_factors?: boolean
  suggested_candidate_keys_without_failed_factors?: string[]
}

export interface ModelingV2DiffResult {
  ok: boolean
  document: ModelingSourceDoc
  version_label: string
  live_unchanged_notice: string
  diff_items: Array<{
    candidate_key: string
    review_ref: string | null
    label: string
    target_ref: string
    conflict_count: number
    update_count: number
    fields: Array<{
      field: string
      label: string
      state: 'update' | 'conflict' | 'new' | 'missing' | 'manual' | 'unchanged'
      baseline_b: unknown
      local_l: unknown
      revised_r: unknown
      is_local_override_protected: boolean
      auto_acceptable: boolean
    }>
  }>
  impact_analysis: {
    affected_metrics: string[]
    affected_factors: Array<{ candidate_key: string; label: string }>
    affected_watches: Array<{
      watch_id: string
      name: string
      metric_key: string
      state: string
      active_version: number | null
      still_running_old_approved_definition: boolean
    }>
    affected_dashboards_and_reports: string[]
    reverified_only_affected: string[]
  }
}

export interface ModelingMaintenanceScanResult {
  ok: boolean
  workspace_id: string
  new_objects: Array<{ candidate_key: string; entity_key: string; entity_label: string; code: string }>
  unknown_codes: Array<{ candidate_key: string; entity_key: string; code: string; count: number; suggested_category: string }>
  suppressed_rejected_keys: string[]
}

export type MetricTarget = { metric: string; version: string }

function metricQuery(target?: MetricTarget) {
  return target ? '?' + new URLSearchParams(target).toString() : ''
}

export const modelingApi = {
  listWorkspaces: () =>
    get<{
      items: ModelingWorkspaceSummary[]
      caller_role: 'business_user' | 'domain_owner' | 'builder'
      can_publish: boolean
      can_view_technical: boolean
    }>('/modeling/workspaces'),
  createWorkspace: (body: { name: string; description?: string; save_description_as_spec?: boolean; domain_label?: string; source_ids: string[] }) =>
    post<ModelingWorkspaceSummary>('/modeling/workspaces', body),
  getWorkspace: (id: string, target?: MetricTarget) => get<ModelingWorkspaceDetail>(`/modeling/workspaces/${encodeURIComponent(id)}${metricQuery(target)}`),
  patchWorkspace: (
    wsId: string,
    body: {
      source_ids?: string[]
      business_settings?: Partial<ModelingBusinessSettings>
      draft_checkpoint?: { last_active_tab?: string; draft_note?: string }
    },
  ) => patch<ModelingWorkspaceDetail>(`/modeling/workspaces/${encodeURIComponent(wsId)}`, body),
  listSamples: () =>
    get<{ packs: ModelingSamplePack[]; isolation_note: string }>('/modeling/samples'),
  addDocument: (
    wsId: string,
    body: {
      title: string
      doc_role: ModelingSourceDoc['doc_role']
      version_label?: string
      doc_group_key?: string
      raw_text?: string
      filename?: string
      kb_document_id?: string
      structured_tables?: Array<Record<string, unknown>>
    },
  ) =>
    post<{ ok: boolean; deduplicated: boolean; document: ModelingSourceDoc; change_impact?: ModelingDocumentChangeImpact }>(
      `/modeling/workspaces/${encodeURIComponent(wsId)}/documents`,
      body,
    ),
  uploadDocument: async (
    wsId: string,
    file: File,
    opts: { title?: string; doc_role?: ModelingSourceDoc['doc_role']; version_label?: string; doc_group_key?: string } = {},
  ): Promise<{ ok: boolean; deduplicated: boolean; document: ModelingSourceDoc; change_impact?: ModelingDocumentChangeImpact }> => {
    const fd = new FormData()
    fd.append('file', file)
    if (opts.title) fd.append('title', opts.title)
    fd.append('doc_role', opts.doc_role ?? 'business_spec')
    fd.append('version_label', opts.version_label ?? 'v1')
    if (opts.doc_group_key) fd.append('doc_group_key', opts.doc_group_key)
    return request(`/modeling/workspaces/${encodeURIComponent(wsId)}/documents/upload`, {
      method: 'POST',
      body: fd,
    })
  },
  analyzeWorkspace: (wsId: string) =>
    post<ModelingWorkspaceDetail>(`/modeling/workspaces/${encodeURIComponent(wsId)}/analyze`, {}),
  saveFieldMappings: (
    wsId: string,
    body: {
      metric_kind?: MetricKind
      metric_unit?: string
      metric_grain?: MetricGrain
      ratio_policy?: RatioPolicy
      fact_table_name?: string
      start_ts_column?: string
      end_ts_column?: string
      denominator_day_column?: string
      calendar_table?: string
      calendar_date_column?: string
      calendar_period_column?: string
      calendar_scope_columns?: Record<string, string>
      date_column?: string
      numerator_column?: string
      denominator_column?: string
      intermediate_column?: string
      parent_object_column?: string
      object_column?: string
      subgrain_column?: string
      dimension_columns?: string[]
      event_table_name?: string
      event_entity_column?: string
      event_timestamp_column?: string
      event_type_column?: string
      event_parent_columns?: Record<string, string>
      denominator_is_capacity_ceiling?: boolean
      reanalyze?: boolean
    },
  ) => put<ModelingWorkspaceDetail>(`/modeling/workspaces/${encodeURIComponent(wsId)}/field-mappings`, body),
  verifyWorkspace: (
    wsId: string,
    body?: { candidate_keys?: string[]; sample_periods?: string[]; scope?: Record<string, unknown>; tolerance_pp?: number },
    target?: MetricTarget,
  ) => post<Record<string, unknown>>(`/modeling/workspaces/${encodeURIComponent(wsId)}/verify${metricQuery(target)}`, body ?? {}),
  resolveQuestion: (
    wsId: string,
    questionId: string,
    body: {
      expected_revision: number
      action: 'answer' | 'defer' | 'delegate' | 'reject' | 'withdraw'
      selected_option?: string | null
      custom_answer?: string
      reason?: string
    },
  ) =>
    post<{
      ok: boolean
      question: ModelingQuestion
      delegated_to_tech: boolean
      delegated_note: string | null
      reverified_candidates: string[]
      verification_notice?: string | null
    }>(`/modeling/workspaces/${encodeURIComponent(wsId)}/questions/${encodeURIComponent(questionId)}/resolve`, body),
  patchCandidate: (
    wsId: string,
    candidateId: string,
    body: {
      expected_revision: number
      label?: string
      business_summary?: string
      unit?: string
      status?: 'proposed' | 'confirmed' | 'rejected' | 'deferred'
      decision_reason?: string
      technical?: Record<string, unknown>
    },
  ) => patch<ModelingCandidate>(`/modeling/workspaces/${encodeURIComponent(wsId)}/candidates/${encodeURIComponent(candidateId)}`, body),
  previewImpact: (
    wsId: string,
    selected_candidate_keys?: string[],
    opts?: {
      ownership_mode?: 'isolate_workspace' | 'share_or_upgrade'
      explicit_shared_target_keys?: string[]
      isolate_legacy_conflicts?: boolean
    },
    target?: MetricTarget,
  ) =>
    post<ModelingImpactPreview>(`/modeling/workspaces/${encodeURIComponent(wsId)}/impact-preview${metricQuery(target)}`, {
      selected_candidate_keys,
      ...opts,
    }),
  publishWorkspace: (
    wsId: string,
    body: {
      expected_revision: number
      selected_candidate_keys: string[]
      request_id: string
      watch_migration_mode?: 'keep_old_pinned' | 'versioned_coexist' | 'migrate_selected'
      selected_watch_ids?: string[]
      versioned_metric_suffix?: string
      ownership_mode?: 'isolate_workspace' | 'share_or_upgrade'
      explicit_shared_target_keys?: string[]
      isolate_legacy_conflicts?: boolean
      reason?: string
    },
    target?: MetricTarget,
  ) => post<Record<string, unknown>>(`/modeling/workspaces/${encodeURIComponent(wsId)}/publish${metricQuery(target)}`, body),
  rollbackSnapshot: (
    wsId: string,
    body: { expected_revision: number; target_snapshot_version: number; request_id?: string; reason?: string },
  ) => post<Record<string, unknown>>(`/modeling/workspaces/${encodeURIComponent(wsId)}/rollback`, body),
  createWatchDraft: (
    wsId: string,
    body: {
      candidate_key: string
      name: string
      scope: Record<string, unknown>
      explicit_all_scope: boolean
      monitoring_target: MonitoringTargetConfig
      rule?: Record<string, unknown>
      baseline?: Record<string, unknown>
      schedule?: Record<string, unknown>
    },
    target?: MetricTarget,
  ) => post<{ ok: boolean; watch: MonitoringWatch; auto_activated: boolean; notifications_enabled: boolean }>(`/modeling/workspaces/${encodeURIComponent(wsId)}/watch-draft${metricQuery(target)}`, body),
  reimportV2: (
    wsId: string,
    body: {
      title: string
      version_label?: string
      doc_group_key?: string
      raw_text: string
      candidate_key?: string
      proposed_field_overrides?: Record<string, unknown>
    },
    target?: MetricTarget,
  ) => post<ModelingV2DiffResult>(`/modeling/workspaces/${encodeURIComponent(wsId)}/reimport-v2${metricQuery(target)}`, body),
  applyV2Diff: (
    wsId: string,
    body: { candidate_key: string; accept_fields: string[]; reject_fields: string[]; review_ref: string },
    target?: MetricTarget,
  ) => post<Record<string, unknown>>(`/modeling/workspaces/${encodeURIComponent(wsId)}/v2-diff/apply${metricQuery(target)}`, body),
  scanMaintenance: (wsId: string, known_event_codes: string[] = []) =>
    post<ModelingMaintenanceScanResult>(`/modeling/workspaces/${encodeURIComponent(wsId)}/maintenance/scan`, {
      known_event_codes,
    }),
  seedDemoWorkspaces: () =>
    post<{ ok: boolean; teep_workspace_id: string; sla_workspace_id: string; message: string }>('/modeling/demo/seed', {}),
  listDatasources: () =>
    get<ModelingSourceOption[]>('/datasources'),
  preflightDatasourceDraft: (body: {
    name?: string
    kind: string
    host?: string
    port?: number
    database?: string
    username?: string
    password?: string
    options?: Record<string, unknown>
    readonly?: boolean
  }) => post<DataSourcePreflightResult>('/datasources/preflight', body),
  preflightDatasourceSaved: (sourceId: string) =>
    post<DataSourcePreflightResult>(`/datasources/${encodeURIComponent(sourceId)}/preflight`, {}),
  createDatasource: (body: {
    name: string
    kind: string
    host?: string
    port?: number
    database?: string
    username?: string
    password?: string
    options?: Record<string, unknown>
    readonly?: boolean
    description?: string
  }) => post<{ id: string; name: string; kind: string }>('/datasources', body),
  uploadTableDatasource: async (
    file: File,
    opts: { name: string; description?: string; mixed?: 'reject' | 'nullify' },
  ): Promise<{ source: { id: string; name: string; kind: string; table_count?: number }; tables: Array<{ name: string; rows: number }>; warnings: string[] }> => {
    const fd = new FormData()
    fd.append('file', file)
    fd.append('name', opts.name)
    fd.append('description', opts.description || '')
    fd.append('mixed', opts.mixed || 'reject')
    return request('/datasources/upload', { method: 'POST', body: fd })
  },
}
