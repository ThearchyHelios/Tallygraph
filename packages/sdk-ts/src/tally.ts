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

export interface TallyResult extends Json {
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
