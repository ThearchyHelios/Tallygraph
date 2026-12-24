import { get, post } from './http'

export type DefinitionRelation = {
  ref: string
  kind: 'factor' | 'upstream_driver'
  role?: string
  lag_periods?: number
}

export type DefinitionSummary = {
  relations?: DefinitionRelation[]
  group_ref?: string
  ref: string
  kind: 'published' | 'metric'
  origin?: 'independent' | 'modeling' | 'workflow'
  release_level?: 'published' | 'governed' | 'unknown' | null
  name: string
  caption: string
  aliases: string[]
  unit: string
  edition: string
  revision_number?: number
  pending?: boolean
}

export type BusinessDefinition = DefinitionSummary & {
  can_publish_guidance?: boolean
  can_monitor?: boolean
  can_plan?: boolean
  related?: {
    watches: {id: string; name: string; state: string; active_edition: number | null; draft: boolean}[]
    plans: {id: string; name: string; active_version: number | null}[]
    metrics: {name: string; ref: string; edition: number; caption: string}[]
  }
  impact?: Preview['impact']
  management?: {metric_id: string} | {workspace_id: string; metric_key: string} | {workflow_id: string}
  original_definition?: string
  original_owner?: string
  inclusions?: string
  exclusions?: string
  example?: string
  counterexample?: string
  definition: string
  calculation: string
  subject: string
  inclusion: string
  date_basis: string
  calendar: string
  grain: string
  source: string
  owner: string
  dimensions: string[]
  notes: string[]
}

export const businessDefinitions = {
  answer: (turnId: string, runId: string) => get<{ items: BusinessDefinition[] }>(
    '/chat/turns/' + encodeURIComponent(turnId) + '/answer-definitions?run_id=' + encodeURIComponent(runId)),
  choices: (turn: string) => get<{ items: (BusinessDefinition & {option: string})[] }>(
    '/chat/turns/' + encodeURIComponent(turn) + '/definitions'),
  index: (datasource_ids: string[]) => post<{ items: DefinitionSummary[] }>('/chat/definitions', { datasource_ids }),
  describe: (datasource_ids: string[], refs: string[]) =>
    post<{ items: BusinessDefinition[] }>('/chat/definitions', { datasource_ids, refs }),
}

export const guidance = {
  definition: '业务用途', owner: '业务负责人', inclusions: '适用场景', exclusions: '不适用场景',
  example: '正例', counterexample: '反例',
}
export type Edits = Record<string, string>
export type Changes = Record<string, {before: string; after: string}>
export const ruleFields: Edits = { population: '统计范围', aggregation: '汇总方式' }
export type Options = Record<string, {value: string; label: string; current: boolean}[]>
export type Trial = {date_from?: string; date_to?: string; expected_value: string}
type LedgerResult = Trial & {previous_value: string | number; new_value: string | number}
export type TrialResult = LedgerResult & {samples?: LedgerResult[]}
export type Suggestion = {
  suggestion_id: string; changes: Edits; reasons: Edits; citations: Edits; questions: string[]
  audit: {model_name: string; is_real_llm: boolean}
}
export type Attribution = {
  suggestion_id: string; model_name: string
  fields: Record<string, {citation: string; reason: string; revised: boolean}>
}
export type ChangePolicy = {
  kinds: string[]
  title: string
  consequence: string
  actions: string[]
  recalculates: boolean
}
export type WatchTrial = {
  start: string; end: string; version: number; simulation: true
  subjects: number; comparable: number; excluded: number; added: string[]; removed: string[]
}
export type Decision = {
  answer_origin?: AnswerOrigin
  watch_trial?: WatchTrial
  change_policy?: ChangePolicy
  ai?: Attribution
  trial?: TrialResult
  id: string; action: 'publish' | 'withdraw' | 'submit' | 'reject'
  at: string; actor: string | null; verified: boolean; mine: boolean; stale?: boolean; blocked?: string; can_restore?: boolean; number?: number; edition?: string
  reason: string; delta?: Changes; proposal_id?: string; restore_id?: string
}
export type Maintenance = {
  dated: boolean; options: Options
  current: BusinessDefinition; can_publish: boolean; pending: Decision[]; history: Decision[]; restore_id: string
}
export type Preview = {
  answer_origin?: AnswerOrigin
  watch_trial?: WatchTrial
  related?: BusinessDefinition['related']
  change_policy: ChangePolicy
  ai?: Attribution
  trial?: TrialResult
  receipt: string; delta: Changes; reason: string
  impact: {scope: string; watches?: number; plans?: number; metrics?: number; pinned?: number;
    answers?: number; exports?: number; schedules?: number; apps?: number; truncated?: boolean}
}
export type AnswerOrigin = {edition: number; revision_number: number}
export type DefinitionAnswer = {turn_id: string; run_id: string}
export type Draft = {
  answer?: DefinitionAnswer
  simulate_watch_id?: string
  message?: string; suggestion_id?: string; adopted?: string[]
  trial?: Trial; samples?: Trial[]; changes?: Edits; reason?: string; proposal_id?: string; restore_id?: string; receipt?: string
}
export function maintain<T>(ref: string, datasource_ids: string[], action: string, draft: Draft = {}) {
  return post<T>('/chat/definitions/maintenance', {ref, datasource_ids, action, ...draft})
}
