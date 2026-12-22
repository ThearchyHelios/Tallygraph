import { request } from './http'

export type CaseSource = {
  incident_id: string
  metric_key: string
  metric_version: number
  period_end: string
  run_id: string
  report_revision: number
  scope: Record<string, string>
}
export type AvailableSource = CaseSource & { title: string; expected_revision: number }
export type CaseReason = { code: string; name: string; evidence: string; counterexample: string; version: number }
export type CaseMaterial = { title: string; text: string; kind: 'standard' | 'report' | 'review' }
export type CaseHint = { code: string; line: number; quote: string; question: string }
export type ReviewDetails = {
  verdict: 'confirmed' | 'additional' | 'rejected' | 'invalid_data' | 'uncertain'
  reason_codes: string[]
  basis: string
  method: string
  impact: string
  conditions: string
  differences: string
  counterexample: string
  valid_until: string
}
export type CaseItem = ReviewDetails & {
  case_id: string
  revision: number
  state: 'draft' | 'in_review' | 'approved' | 'retired' | 'expired'
  case_type: 'method' | 'counterexample' | 'unresolved'
  source: CaseSource
  reviewed_by: string
  reviewed_at: string
  review_ref: string
  reasons: CaseReason[]
  document_ref: (CaseHint & { title: string; metric_impact: string }) | null
}
export type Action = 'submit' | 'approve' | 'reject' | 'revise' | 'retire' | 'restore'
export type Rating = 'helpful' | 'unhelpful' | 'misleading'
export type Decision = { revision: number; actor: string; action: Action | 'review' | 'misleading'; at: string; decision: string; restored_from?: number }
export type ReviewQueue = {
  enabled: boolean
  sources: AvailableSource[]
  items: CaseItem[]
  reasons: CaseReason[]
  actions: Record<string, Action[]>
  history: Record<string, Decision[]>
}
export type Suggestion = {
  case_id: string
  revision: number
  kind: 'historical_method' | 'historical_counterexample'
  method: string
  similarities: string[]
  differences: string[]
  counterexample: string
  conditions: string
  valid_until: string
}

const send = <T>(path: string, payload: unknown, key?: string) => request<T>('/monitoring' + path, {
  method: 'POST', body: JSON.stringify(payload), cache: 'no-store',
  headers: key ? { 'Idempotency-Key': key } : {}, timeoutMs: 20_000,
})

export const caseApi = {
  queue: (signal: AbortSignal) => request<ReviewQueue>('/monitoring/cases', { signal, cache: 'no-store', timeoutMs: 20_000 }),
  hints: (id: string, doc: CaseMaterial) => send<{ items: CaseHint[]; strategy: 'controlled_stub' | 'local_bm25' | 'model_assisted' }>(`/incidents/${id}/case-candidates`, doc),
  recommendations: (run: string, signal: AbortSignal) =>
    request<{ items: Suggestion[] }>(`/monitoring/cases/recommendations/${encodeURIComponent(run)}`, { signal, cache: 'no-store', timeoutMs: 20_000 }),
  decide: (item: CaseItem, action: Action, decision: string, key: string, draft?: { method: string; impact: string }) =>
    send<CaseItem>(`/cases/${item.case_id}/actions`, { expected_revision: item.revision, action, decision, ...draft }, key),
  feedback: (item: Suggestion, run: string, rating: Rating, decision: string, key: string) =>
    send(`/cases/${item.case_id}/feedback`, { expected_revision: item.revision, run_id: run, rating, decision }, key),
  review: (id: string, data: ReviewDetails, key: string) => send<CaseItem>(`/incidents/${id}/cases`, data, key),
}
