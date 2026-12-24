import { get, post, put, request } from './http'

export type NodeKind = 'formula' | 'dimension' | 'hypothesis' | 'investigation'
export type Direction = 'drop' | 'rise'
export type NodeOperation = 'sum' | 'difference' | 'product' | 'ratio'

export interface PlanNode {
  id: string
  parent_id?: string
  kind: NodeKind
  label: string
  description?: string
  metric_key?: string
  operation?: NodeOperation
  operands?: string[]
  dimension?: string
  evidence_key?: string
  evidence_direction?: 'any' | Direction
  condition?: 'always' | Direction
  threshold?: number
  countercheck?: string
  source?: string
}

export interface PlanDocument {
  title: string
  objective: string
  nodes: PlanNode[]
}

export interface PlanMetric {
  edition: number
  key: string
  name: string
  unit: string
  grain: 'day' | 'week' | 'month'
  source_id: string
  dimensions: { key: string; label: string }[]
  description: string
}

export interface PlanCatalog {
  metrics: PlanMetric[]
  watches: { id: string; name: string; metric_key: string; version: number; revision: number }[]
}

export interface AttributionPlan {
  id: string
  metric_key: string
  metric_name: string
  revision: number
  active_version: number | null
  draft: PlanDocument
  versions: { version: number; draft: PlanDocument; reason: string; created_at: string }[]
  bindings: { watch_id: string; watch_version: number; version: number }[]
  runs: PlanRun[]
  feedback: PlanFeedback[]
  active_issues?: string[]
  issues: string[]
  created_at: string
  updated_at: string
}

export interface FeedbackInput {
  run_id: string
  node_id: string
  decision: 'confirmed' | 'rejected' | 'uncertain'
  comment: string
}

export interface PlanFeedback extends FeedbackInput {
  created_at: string
  actor: string
}

export type RunStatus = 'passed' | 'blocked'
export type ResultStatus = 'verified' | 'blocked' | 'pending' | 'skipped'

export interface PlanPair {
  base_period: string
  target_period: string
}

export interface PairResult extends PlanPair {
  status: RunStatus
  base_value: number | null
  target_value: number | null
  unit: string
  issues: string[]
  results: { id: string; label: string; kind: NodeKind; status: ResultStatus; summary: string; details?: string[] }[]
  evidence?: Record<string, {
    name: string; unit: string; base_value: number; target_value: number; version: number; trust_level: string
  }>
}

export interface PlanRun {
  id: string
  version: number | null
  current: boolean
  status: RunStatus
  pairs: PairResult[]
  scope: Record<string, unknown>
  draft: PlanDocument
  watch_id: string
  diagnosis_run_id?: string | null
  created_at: string
}

export interface PlanTurn {
  role: 'user' | 'assistant'
  content: string
}

export interface PlanProposal {
  reply: string
  questions: { question: string; options: string[] }[]
  proposal: PlanDocument | null
  references: string[]
  audit: { is_real_llm: boolean; model_name: string; provider_name: string }
}

export interface PlanRequest {
  definition_ref?: string
  metric_key: string
  draft: PlanDocument
  plan_id?: string
  mode: 'extract' | 'create' | 'revise' | 'feedback'
  message: string
  document: string
  history: PlanTurn[]
}

export interface PlanImpact {
  change_policy?: import('./businessDefinitions').ChangePolicy
  changes: string[]
  issues: string[]
  metrics: string[]
  watches: { name: string; watch_id: string; watch_version: number; version: number }[]
}

export interface ReportPlan {
  id: string
  title: string
  version: number
  run_id: string
  status: RunStatus
}

export const plansPath = '/monitoring/plans'
export const planPath = (id: string) => `${plansPath}/${encodeURIComponent(id)}`
export const plansApi = {
  catalog: () => get<PlanCatalog>(plansPath + '/catalog'),
  list: () => get<{ plans: AttributionPlan[] }>(plansPath),
  detail: (id: string) => get<AttributionPlan>(planPath(id)),
  create: (metric_key: string, draft: PlanDocument, definition_ref?: string) =>
    post<AttributionPlan>(plansPath, { metric_key, draft, definition_ref }),
  save: (id: string, expected_revision: number, draft: PlanDocument, definition_ref?: string) =>
    put<AttributionPlan>(planPath(id), { expected_revision, draft, definition_ref }),
  trial: (plan: AttributionPlan, pairs: PlanPair[], scope: Record<string, unknown>, version?: number) =>
    post<AttributionPlan>(planPath(plan.id) + '/trial', { expected_revision: plan.revision, pairs, scope, version }),
  publish: (plan: AttributionPlan, reason: string) => post<AttributionPlan>(
    planPath(plan.id) + '/publish', { expected_revision: plan.revision, reason }),
  rollback: (plan: AttributionPlan, version: number, reason: string) => post<AttributionPlan>(
    planPath(plan.id) + '/rollback', { expected_revision: plan.revision, version, reason }),
  bind: (plan: AttributionPlan, watch_id: string, watch_version: number, version: number | null) =>
    post<AttributionPlan>(planPath(plan.id) + '/bind', { expected_revision: plan.revision, watch_id, watch_version, version }),
  impact: (plan: AttributionPlan, draft: PlanDocument, definition_ref?: string) => post<PlanImpact>(
    planPath(plan.id) + '/impact', { expected_revision: plan.revision, draft, definition_ref }),
  feedback: (plan: AttributionPlan, input: FeedbackInput) => post<AttributionPlan>(
    planPath(plan.id) + '/feedback', { expected_revision: plan.revision, ...input }),
  byReport: (runId: string) => get<{ plans: ReportPlan[] }>(plansPath + '/by-report/' + encodeURIComponent(runId)),
  assist: (request: PlanRequest) => post<PlanProposal>(plansPath + '/assist', request),
  extract: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<{ text: string }>(plansPath + '/document', { method: 'POST', body: form })
  },
}
