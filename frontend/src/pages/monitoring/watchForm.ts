import type { MonitoringTargetConfig, MonitoringWatch, SemanticMetricSummary } from '../../api/monitoring'
import { freqProblem, type Freq } from '../../lib/freq'
import { changeUnit, scheduleFor } from './metricRules'

type Config = Record<string, unknown>
type NumericInput = number | ''
export type WatchRosterChoice = {
  objects: Array<Record<string, string>>
  version: number
  added: number
  removed: number
}

export type WatchFormState = {
  name: string
  description: string
  metric_key: string
  grain: string
  timezone: string
  timezoneChosen?: boolean
  notifications: unknown[]
  pendingRemoval?: number[]
  scope: Config
  explicitAllScope: boolean
  scopeError: string | null
  monitoringTarget: MonitoringTargetConfig
  roster?: WatchRosterChoice
  cron: string
  frequency?: Freq
  on_data_update: boolean
  baseline_kind: string
  direction: 'down' | 'up' | 'both'
  change_unit: 'pp' | 'pct' | 'abs'
  op: string
  threshold: NumericInput
  upper: NumericInput
  consecutive: NumericInput
  recover_threshold: NumericInput
  recover_periods: NumericInput
  event_window_lag_periods: string
  require_verified_trust: boolean
  investigation_mode: 'deterministic' | 'ai_assisted' | 'autonomous'
  max_queries: NumericInput
  max_source_requests: NumericInput
  max_depth: NumericInput
  max_hops: NumericInput
  max_seconds: NumericInput
  max_llm_calls: NumericInput
  original?: {config: Config; form: WatchFormState}
}

const defaultTarget: MonitoringTargetConfig = {
  mode: 'overall', split_by: [], include_parent_dims: true, new_object_policy: 'auto_include_authorized',
}

export function defaultsFor(metric?: SemanticMetricSummary): WatchFormState {
  const grain = metric?.default_time_grain || 'day'
  return {
    name: '', description: '', metric_key: metric?.key || '', grain, timezone: 'Asia/Shanghai',
    notifications: [], scope: {}, explicitAllScope: false, scopeError: null, monitoringTarget: defaultTarget,
    cron: scheduleFor(grain), on_data_update: false,
    baseline_kind: ['week', 'month'].includes(grain) ? 'previous_period' : 'same_weekday_prev_week',
    direction: 'down', change_unit: changeUnit({}, metric?.unit), op: 'lt', threshold: 3, upper: 3,
    consecutive: 2, recover_threshold: 1, recover_periods: 2, event_window_lag_periods: '',
    require_verified_trust: false, investigation_mode: 'ai_assisted', max_queries: 12,
    max_source_requests: '', max_depth: 2, max_hops: 1, max_seconds: 60, max_llm_calls: 3,
  }
}

const budgetFields = ['investigation_mode', 'max_queries', 'max_source_requests', 'max_depth', 'max_hops', 'max_seconds', 'max_llm_calls'] as const
const record = (v: unknown): Config => v && typeof v === 'object' && !Array.isArray(v) ? v as Config : {}
type Source = Pick<MonitoringWatch, 'name' | 'description' | 'metric_key' | 'draft_config' | 'latest_version_detail'>

export function watchForm(source: Source, unit = '', editing = false): WatchFormState {
  const config = Object.keys(source.draft_config).length ? source.draft_config : record(source.latest_version_detail)
  const rule = record(config.rule), base = record(config.baseline), budget = record(config.budget)
  const schedule = record(config.schedule), scope = record(config.scope)
  const kind = String(base.kind ?? 'same_weekday_median')
  const fixed = kind === 'fixed_threshold'
  const direction = (rule.direction ?? 'down') as WatchFormState['direction']
  const op = String(rule.op ?? (direction === 'down' ? 'lt' : 'gt'))
  const change = changeUnit(rule, unit)
  const threshold = fixed
    ? (['between', 'outside'].includes(op) ? rule.lower : rule.threshold ?? rule.value)
    : rule[(direction === 'up' ? 'rise_' : 'drop_') + change] ?? rule.threshold_delta
  const recovery = fixed ? rule.recover_value : rule['recover_' + change] ?? rule.recover_abs
  const monitoringTarget = {...(config.monitoring_target ?? rule.monitoring_target ?? defaultTarget) as MonitoringTargetConfig}
  if (!editing) {
    // Suggestions and handoffs cannot confirm recipients or individual objects for the user.
    delete monitoringTarget.object_snapshot
    delete monitoringTarget.object_snapshot_version
  }
  const form: WatchFormState = {
    name: source.name, description: source.description, metric_key: source.metric_key,
    grain: String(config.grain ?? 'day'), timezone: String(config.timezone ?? 'Asia/Shanghai'),
    notifications: editing && Array.isArray(config.notifications) ? config.notifications : [],
    scope, explicitAllScope: editing && !Object.keys(scope).length && config.explicit_all_scope !== false, scopeError: null,
    monitoringTarget,
    cron: String(schedule.cron ?? ''), on_data_update: Boolean(schedule.on_data_update),
    baseline_kind: kind, direction, change_unit: change, op,
    threshold: threshold == null ? '' : Number(threshold),
    upper: Number((fixed ? rule.upper : rule['rise_' + change]) ?? threshold ?? 3),
    consecutive: Number(rule.consecutive ?? 1), recover_periods: Number(rule.recover_periods ?? 2),
    recover_threshold: recovery == null ? '' : Number(recovery),
    event_window_lag_periods: String(rule.event_window_lag_periods ?? ''),
    require_verified_trust: Boolean(config.require_verified_trust),
    investigation_mode: (budget.investigation_mode ?? config.investigation_mode ??
      (budget.max_llm_calls === 0 ? 'deterministic' : 'ai_assisted')) as WatchFormState['investigation_mode'],
    max_queries: Number(budget.max_queries ?? 12),
    max_source_requests: budget.max_source_requests == null ? '' : Number(budget.max_source_requests),
    max_depth: Number(budget.max_depth ?? 2), max_hops: Number(budget.max_hops ?? 1),
    max_seconds: Number(budget.max_seconds ?? 60), max_llm_calls: Number(budget.max_llm_calls ?? 3),
  }
  return {...form, original: {config, form}}
}

export const isRange = (f: WatchFormState) => f.baseline_kind === 'fixed_threshold' && ['between', 'outside'].includes(f.op)
export const hasSecondThreshold = (f: WatchFormState) => isRange(f) ||
  (f.baseline_kind !== 'fixed_threshold' && f.direction === 'both' && f.change_unit !== 'abs')

function changed(f: WatchFormState, ...keys: (keyof WatchFormState)[]) {
  return !f.original || keys.some(key => f.original!.form[key] !== f[key])
}

function comparisonChanged(f: WatchFormState) {
  return changed(f, 'change_unit', 'direction', 'op') ||
    (f.baseline_kind === 'fixed_threshold') !== (f.original?.form.baseline_kind === 'fixed_threshold')
}

function revisedRule(f: WatchFormState, previous: Config) {
  // Preserve legacy ranges, separate rise/drop amounts, calendar policy and robust scores
  // when changing only the schedule, investigation limits or one numeric input.
  const rule = {...previous}
  const replace = comparisonChanged(f)
  if (replace) {
    for (const k of ['op', 'value', 'threshold', 'lower', 'upper', 'recover_value', 'threshold_delta',
      'drop_pp', 'rise_pp', 'recover_pp', 'drop_pct', 'rise_pct', 'recover_pct', 'recover_abs',
      'z_threshold', 'require_both_delta_and_z']) delete rule[k]
    rule.direction = f.direction
    rule.change_unit = f.change_unit
    rule.op = f.op
    if (f.baseline_kind !== 'fixed_threshold') delete rule.op
  }
  for (const k of ['consecutive', 'recover_periods'] as const) {
    if (replace || changed(f, k)) rule[k] = f[k]
  }
  if (changed(f, 'event_window_lag_periods')) rule.event_window_lag_periods = f.event_window_lag_periods === '' ? null : Number(f.event_window_lag_periods)
  const primary = replace || changed(f, 'threshold')
  const secondary = replace || changed(f, 'upper')
  const recovery = replace || changed(f, 'recover_threshold')
  if (f.baseline_kind === 'fixed_threshold') {
    if (isRange(f)) {
      if (primary) rule.lower = f.threshold
      if (secondary) rule.upper = f.upper
    } else {
      if (primary) {
        if (rule.value != null && rule.threshold == null) rule.value = f.threshold
        else rule.threshold = f.threshold
      }
      if (recovery && f.recover_threshold !== '') rule.recover_value = f.recover_threshold
    }
  } else {
    if (primary) {
      if (f.change_unit === 'abs') rule.threshold_delta = f.threshold
      else rule[(f.direction === 'up' ? 'rise_' : 'drop_') + f.change_unit] = f.threshold
    }
    if (hasSecondThreshold(f) && secondary) rule['rise_' + f.change_unit] = f.upper
    if (recovery && f.recover_threshold !== '') rule['recover_' + f.change_unit] = f.recover_threshold
  }
  return rule
}

// Only send editable sections. Hidden authorization, source and verification data
// stay on the server. Each editable section starts from its own saved contents.
export function buildDraftConfigFromForm(f: WatchFormState): Config {
  const saved = f.original?.config ?? {}
  const budget = {...record(saved.budget)}
  const schedule = {...record(saved.schedule)}
  for (const k of budgetFields) {
    if (changed(f, k)) budget[k] = f[k] === '' ? null : f[k]
  }
  if (f.investigation_mode === 'deterministic' && changed(f, 'investigation_mode', 'max_llm_calls')) budget.max_llm_calls = 0
  if (changed(f, 'cron')) schedule.cron = f.cron.trim()
  if (changed(f, 'on_data_update')) schedule.on_data_update = f.on_data_update
  const baseline = changed(f, 'baseline_kind') ? {kind: f.baseline_kind} as Config : {...record(saved.baseline)}
  if (changed(f, 'baseline_kind')) {
    if (f.baseline_kind === 'same_weekday_median') Object.assign(baseline, {lookback_weeks: 8, min_points: 4})
    if (f.baseline_kind === 'rolling_baseline') Object.assign(baseline, {lookback_periods: 14, min_points: 7})
  }
  const target = {...f.monitoringTarget}
  // Empty legacy lists mean no choice was recorded. Only send an explicitly confirmed roster.
  if (!target.object_snapshot?.length || changed(f, 'scope', 'monitoringTarget')) {
    delete target.object_snapshot
    delete target.object_snapshot_version
  }
  if (usesRoster(f) && f.roster) {
    target.object_snapshot = f.roster.objects
    target.object_snapshot_version = f.roster.version
  }
  return {
    metric_key: f.metric_key, grain: f.grain, timezone: f.timezone, scope: f.scope,
    explicit_all_scope: f.explicitAllScope, monitoring_target: target, baseline,
    rule: revisedRule(f, record(saved.rule)), budget, schedule,
    notifications: f.notifications, require_verified_trust: f.require_verified_trust,
  }
}

export function usesRoster(f: WatchFormState) {
  return f.monitoringTarget.mode !== 'overall' && f.monitoringTarget.new_object_policy === 'require_approval' &&
    f.monitoringTarget.split_by.some(key => !(key in f.scope))
}

export function watchFormError(f: WatchFormState, inheritedScope = false): string {
  if (!f.metric_key) return '请选择要跟踪的指标。'
  if (f.pendingRemoval) return '请先确认或取消移除提醒渠道。'
  if (f.scopeError) return f.scopeError
  if (!inheritedScope && !Object.keys(f.scope).length && !f.explicitAllScope) return '请选择业务对象，或点击「设为全量范围」。'
  if (f.monitoringTarget.mode !== 'overall' && !f.monitoringTarget.split_by.length) return '请选择要逐个检查的对象类型。'
  if (!['day', 'week', 'month'].includes(f.grain)) return '请选择支持按日、周或月跟踪的指标。'
  if (f.frequency) {
    const problem = freqProblem(f.frequency)
    if (problem) return problem
  }
  if (f.cron && !f.cron.trim()) return '请填写有效的检查时间。'
  const fixed = f.baseline_kind === 'fixed_threshold'
  const toleratesEmpty = !comparisonChanged(f) && f.original?.form.threshold === '' && record(f.original.config.rule).z_threshold != null
  if (!(toleratesEmpty && f.threshold === '') && (!Number.isFinite(f.threshold) || (!fixed && Number(f.threshold) <= 0))) {
    return fixed ? '请填写有效的固定阈值。' : '异常变化幅度必须大于零。'
  }
  if (hasSecondThreshold(f) && (!Number.isFinite(f.upper) || (!fixed && Number(f.upper) <= 0))) return '请填写有效的上限或上升阈值。'
  if (isRange(f) && Number(f.upper) < Number(f.threshold)) return '上限不能小于下限。'
  if (!isRange(f) && !(f.original?.form.recover_threshold === '' && f.recover_threshold === '') &&
      (!Number.isFinite(f.recover_threshold) || (!fixed && Number(f.recover_threshold) < 0))) return '请填写有效的恢复阈值。'
  for (const [label, value, min, max] of [
    ['连续期数', f.consecutive, 1, 30], ['持续恢复期数', f.recover_periods, 1, 30],
    ['归因查询上限', f.max_queries, 1], ['最大调查深度', f.max_depth, 0],
    ['最多跨对象层数', f.max_hops, 0, 3], ['模型调用上限', f.max_llm_calls, 0],
    ['诊断总请求上限', f.max_source_requests === '' ? 0 : f.max_source_requests, 0],
  ] as const) {
    if (!Number.isSafeInteger(value) || Number(value) < min || (max != null && Number(value) > max)) {
      return label + '需填写' + (max == null ? '不小于 ' + min : min + ' 至 ' + max) + ' 的整数。'
    }
  }
  if (!Number.isFinite(f.max_seconds) || Number(f.max_seconds) < 5 || Number(f.max_seconds) > 300) return '诊断时限应为 5 至 300 秒。'
  return ''
}
