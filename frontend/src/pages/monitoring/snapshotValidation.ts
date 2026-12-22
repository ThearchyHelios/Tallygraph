import type { MonitoringRuntimeSnapshot, RuntimeFinding } from '../../api/monitoring'
import advice from './snapshotAdvice.json'

export const snapshotStages: Record<RuntimeFinding['stage'], string> = {
  watch: '跟踪任务', schedule: '调度', source: '数据来源', quality: '质量核验',
  diagnosis: '诊断', evidence: '取证', model: '模型', coverage: '样本范围',
}
export const snapshotStatus: Record<RuntimeFinding['status'], string> = {
  attention: '需检查', unknown: '证据不足', inactive: '未启用或未运行', observed: '有记录',
}

// The full response, including dictionary keys, goes into the local file.
// Reject unknown data before constructing either the preview or download.
type Check = (value: unknown) => boolean
type Schema = Record<string, Check>
const record = (x: unknown): x is Record<string, unknown> => !!x && typeof x === 'object' && !Array.isArray(x)
const fields = (required: Schema, optional: Schema = {}): Check => {
  const allowed = { ...required, ...optional }
  return x => record(x) && Object.keys(required).every(k => Object.hasOwn(x, k))
    && Object.entries(x).every(([k, v]) => Object.hasOwn(allowed, k) && allowed[k](v))
}
const choices = (values: string[]): Check => x => typeof x === 'string' && values.includes(x)
const codes = (names: string) => choices(names.split(' '))
const flag: Check = x => typeof x === 'boolean'
const integer = (limit: number): Check => x => typeof x === 'number' && Number.isSafeInteger(x) && x >= 0 && x <= limit
const count = integer(1e12)
const counts = (key: Check): Check => x => record(x) && Object.entries(x).every(([k, v]) => key(k) && count(v))
const errors = counts(codes('none timeout access connection definition other'))
const fingerprint: Check = x => typeof x === 'string' && /^[a-f0-9]{12}$/.test(x)
const utc: Check = x => {
  if (typeof x !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(x)) return false
  const date = new Date(x)
  return Number.isFinite(date.getTime()) && date.getUTCFullYear() > 0 && date.toISOString().slice(0, 19) === x.slice(0, 19)
}

const unreadable = fields({ status: codes('unreadable size_limit') })
const summary = fields({
  status: codes('completed failed blocked_by_data_quality other'), independently_verified: flag,
  factor: codes('closed missing_factor_values factor_scope_unverified factor_scope_ambiguous_parent factor_scope_restricted factor_rollup_restricted no_factor_links not_applicable unclosed other'),
  factor_closed: flag, event_count: count, incomplete_trace_count: count, planner: codes('deterministic autonomous ai_assisted other'),
  reevaluated: flag, real_model: flag,
}, { incomplete_event_evidence_count: count })

const reasons = Object.keys(advice)
const finding = fields({
  stage: choices(Object.keys(snapshotStages)), status: choices(Object.keys(snapshotStatus)),
  reason: choices(reasons), count: integer(1e14),
})
const diagnostics = fields({
  rules_version: x => x === 1, scope: x => x === 'instance', window: x => x === 'utc_closed', login_enabled: flag,
  history: fields({ prior_blocks: count, linked_success: count, conflicts: count }),
  report_signals: counts(choices(reasons)),
  findings: x => Array.isArray(x) && x.length > 0 && x.length <= reasons.length && x.every(finding),
})

const validShape = fields({
  format: x => x === 'agentlab.monitoring.v1', generated_at_utc: utc, window_days: integer(30),
  runtime: fields({
    backend_fingerprint: fingerprint, schema_fingerprint: fingerprint, scheduler_configured: flag,
    application_db: codes('sqlite postgresql other'),
  }),
  current: fields({
    watches: counts(codes('draft shadow active paused archived other')), watch_errors: errors,
    incidents: counts(codes('detected ongoing escalated pending_review confirmed rejected recovered reopened closed retracted other')),
    candidate_checks: counts(codes('verified verified_restricted failed unverified blocked pending other')),
    open_questions: count, overdue_by_5m: count,
  }),
  observations: fields({
    count: integer(1000), truncated: flag, retried: count, errors,
    gate: counts(codes('normal warning breached recovered insufficient_history data_quality_blocked missing_data delayed_data permission_revoked source_unavailable other')),
    diagnosis: counts(codes('not_needed pending claimed running completed failed retryable skipped_budget skipped_quality other')),
    trigger: counts(codes('scheduled manual event data_event gap_backfill cascade_reeval other')),
  }),
  reports_truncated: flag,
  recent_reports: x => Array.isArray(x) && x.length <= 20 && x.every(row => unreadable(row) || summary(row)),
}, { diagnostics })

const total = (map: Record<string, number>) => Object.values(map).reduce((sum, n) => sum + n, 0)
export function validSnapshot(data: MonitoringRuntimeSnapshot, days: number): boolean {
  if (!validShape(data) || data.window_days !== days || days < 1) return false
  const { observations: obs, recent_reports: reports, diagnostics: ext } = data
  if (obs.retried > obs.count || total(obs.errors) > obs.count
    || [obs.gate, obs.diagnosis, obs.trigger].some(map => total(map) !== obs.count)) return false
  if (reports.some(r => 'event_count' in r && r.incomplete_trace_count > r.event_count)) return false
  if (!ext) return true // Legacy v1 carries no diagnostic evidence.
  return ext.history.linked_success <= ext.history.prior_blocks
    && Object.values(ext.report_signals).every(n => n <= reports.length)
    && new Set(ext.findings.map(f => f.reason)).size === ext.findings.length
}
