import type { ReactNode } from 'react'
import type { MetricMonitoringContext, MonitoringTargetConfig } from '../../api/monitoring'
import { baselineText, conditionText } from './WatchSummary'
import { scheduleText } from './WatchSchedule'
import { buildDraftConfigFromForm, usesRoster, type WatchFormState } from './watchForm'

export function WatchQuestion({number, title, children}: {
  number: number; title: string; children: ReactNode
}) {
  return <section className="min-w-0 sm:col-span-2" data-watch-question={number} aria-label={title}>
    <h3 className="mb-2.5 flex items-center gap-2 text-sm font-semibold">
      <span aria-hidden className="grid size-5 place-items-center rounded-full bg-accent/10 text-xs tnum text-accent">
        {number}
      </span>
      {title}
    </h3>
    <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">{children}</div>
  </section>
}

// Only flag provable shortfalls. Gaps, settlement and per-object coverage need a replay.
function possibleChecks(context: MetricMonitoringContext, form: WatchFormState) {
  const dates = context.date_range
  const count = dates.total_periods
  const days = (Date.parse(dates.max_date ?? '') - Date.parse(dates.min_date ?? '')) / 86400000
  const original = form.original?.form.baseline_kind === form.baseline_kind
    ? form.original.config.baseline as {min_points?: number; lag_periods?: number} | undefined
    : undefined
  switch (form.baseline_kind) {
    case 'same_weekday_prev_week': return days < 7 ? 0 : count - 1
    case 'same_weekday_median': {
      const minimum = original?.min_points ?? 4
      return days < 7 * minimum ? 0 : count - minimum
    }
    case 'rolling_median_mad':
    case 'rolling_baseline': return count - (original?.min_points ?? 7)
    case 'previous_period':
    case 'period_over_period': return count - (original?.lag_periods ?? 1)
    case 'yoy_same_period': return original?.lag_periods ? count - original.lag_periods : days < 364 ? 0 : count - 1
    default: return count
  }
}

export function WatchHistory({form, context, update}: {
  form: WatchFormState
  context: MetricMonitoringContext | null
  update: (form: WatchFormState) => void
}) {
  if (!context || context.metric_key !== form.metric_key || !context.has_data) return null
  const dates = context.date_range
  const checks = possibleChecks(context, form)
  const short = checks < 1
  const alternative = short && dates.total_periods > 1 && !['period_over_period', 'previous_period'].includes(form.baseline_kind)
  return <div className="sm:col-span-2 rounded-md bg-elev/60 px-3 py-2.5 leading-relaxed" data-testid="watch-history">
    <p>指标历史 · {dates.min_date} 至 {dates.max_date} · 读到 {dates.total_periods} 期
      {context.history_status === 'limited' && '（仅展示部分历史）'}
    </p>
    {short && <p className="mt-1 text-warn">
      这段历史不足以按「{baselineText(form)}」比较。可调整比较方式，或等数据补齐后再回放。
      {alternative && <button type="button" className="ml-2 font-medium text-accent underline underline-offset-2"
        onClick={() => update({...form, baseline_kind: 'period_over_period'})}>改与前一期比较</button>}
    </p>}
    {!short && checks < Number(form.consecutive) && <p className="mt-1 text-warn">
      这段历史最多可判断 {checks} 期，还不足以验证连续 {form.consecutive} 期异常。
    </p>}
    <p className="text-dim">这是指标整体的记录。所选对象是否有连续、可比的数据，请用历史回放核对。</p>
  </div>
}

export function WatchReview({form, name, unit, inheritedRange}: {
  form: WatchFormState; name: string; unit: string; inheritedRange?: string
}) {
  const target = form.monitoringTarget.mode === 'overall' ? '看整体'
    : form.monitoringTarget.mode === 'both' ? '看整体并逐个检查' : '逐个检查'
  const when = form.cron ? scheduleText(form.cron) + (form.on_data_update ? '及数据更新时' : '')
    : form.on_data_update ? '数据更新时' : '手动运行时'
  const range = form.scopeError ? '范围待核对' : Object.keys(form.scope).length ? '所选范围' : form.explicitAllScope ? '全部已授权对象' : '范围待确认'
  // Read preserved settings from the outgoing rule, excluding any superseded by the edit.
  const config = buildDraftConfigFromForm(form)
  const current = {...form, original: {config, form}}
  const count = (config.monitoring_target as MonitoringTargetConfig).object_snapshot?.length
  const list = usesRoster(form) ? (count ? '仅逐个检查名单中的 ' + count + ' 个对象' : '逐个检查前需核对名单') : ''
  const compare = form.baseline_kind === 'fixed_threshold' ? '' : '与' + baselineText(current) + '相比，'
  const criterion = conditionText(current, unit)
  const condition = !criterion || form.consecutive === '' ? '待补充异常条件'
    : compare + '连续 ' + form.consecutive + ' 期' + criterion + '时标记异常'
  return <div className="sm:col-span-2 rounded-lg border border-accent/25 bg-accent/5 p-3 leading-relaxed" data-testid="watch-review">
    <b>{name}</b> · {inheritedRange ?? <>{range} · {list
      ? (form.monitoringTarget.mode === 'both' ? '看整体，另' : '') + list : target}</>}
    <p>{when}检查。{condition}。</p>
    <p>{form.notifications.length ? '启用前需核对 ' + form.notifications.length + ' 个外部渠道。' : '仅在系统内查看异常。'}</p>
    <p className="text-dim">保存不会自动启用。请先回放，再决定是否正式启用。</p>
  </div>
}
