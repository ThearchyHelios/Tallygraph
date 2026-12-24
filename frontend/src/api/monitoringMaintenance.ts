import { get, post } from './http'

const base = '/monitoring/maintenance'
export type Defaults = {
  cron?: string
  timezone?: string
  max_seconds?: number
  max_queries?: number
  max_llm_calls?: number
}
export type WatchDefaults = { revision: number; settings: Defaults; updated_by?: string }
type Target = {id: string; revision: number}
export type Health = Target & {
  name: string; owner: string; state: string; active_version: number | null; latest_version: number
  healthy: boolean; definition_drifted: boolean; followup_count: number; quality_blocked_count: number
  draft: Defaults; notifications: number; last_checked_at: string | null; schedule_coverage: {state: string}
}
export type Overview = {
  items: Health[]
  next_cursor: string | null
  receipts: {id: string; at: string; count: number; available: boolean}[]
}
type Edit = { targets: Target[]; settings: Defaults; defaults_revision?: number } | { undo: string }
export type Preview = {
  confirm: string
  items: (Target & {
    name: string; changed: boolean; before: Defaults; after: Defaults; scope: string
    checks: number; active_version: number | null; notifications: number; kept_model_budget?: boolean
  })[]
}
export const getWatchDefaults = () => get<WatchDefaults>(base + '/defaults')
export const saveWatchDefaults = (revision: number, settings: Defaults) =>
  post<WatchDefaults>(base + '/defaults', {revision, settings})
export function overview(q: string, issues: boolean, cursor?: string | null, signal?: AbortSignal) {
  const params = new URLSearchParams()
  if (cursor) params.set('cursor', cursor)
  if (q.trim()) params.set('q', q.trim())
  if (issues) params.set('issues', '1')
  return get<Overview>(base + '/overview?' + params, {signal})
}
export const previewDrafts = (input: Edit) => post<Preview>(base + '/drafts', input)
export const saveDrafts = (input: Edit, confirm: string) =>
  post<{saved: number}>(base + '/drafts', {...input, confirm})
