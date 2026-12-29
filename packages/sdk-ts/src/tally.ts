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
export type TallyPacketRequest = {
  revision: number
  variant_index: number
  period: TallyPeriod
  roster?: { table: string; day: string; keys: string[]; date_kind?: 'business_date' | 'local_time' | 'instant' }
  batch?: { table: string; day: string; count: string }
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
    trial: (study: string, revision: number, requestId: string) =>
      post<Json>('/learning/' + segment(study) + '/trial', { revision, request_id: requestId }),
    catalog: (history = false) => requestJson<{ releases: (Json & { release_id: string; name: string })[] }>(
      root + '/catalog?history=' + history),
    release: (id: string) => requestJson<Json>(root + '/releases/' + segment(id)),
    resolve: (text: string, options: { release_id?: string; source_ids?: string[] } = {}) =>
      post<Json & { request?: Partial<TallyRequest>; status: 'clarify' | 'review' }>('/resolve', { text, ...options }),
    plan: (request: TallyRequest) => post<TallyPlan>('/plan', request),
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
