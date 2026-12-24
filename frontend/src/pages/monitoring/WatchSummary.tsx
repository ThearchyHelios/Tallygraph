import type { MonitoringWatch, SemanticMetricSummary } from '../../api/monitoring'
import { scheduleText } from './WatchSchedule'
import { isRange, usesRoster, watchForm, type WatchFormState } from './watchForm'

export const baselines = [
  {value: 'same_weekday_prev_week', label: '上周同一天'},
  {value: 'same_weekday_median', label: '过去几周同一天的中位数'},
  {value: 'period_over_period', label: '前一个统计周期'},
  {value: 'rolling_median_mad', label: '近期中位数（历史规则）'},
  {value: 'rolling_baseline', label: '近期中位数'},
  {value: 'yoy_same_period', label: '去年同期'},
  {value: 'fixed_threshold', label: '固定数值'},
]
const operators: Record<string,string> = {
  lt: '低于', lte: '低于或等于', gt: '高于', gte: '高于或等于', outside: '位于区间外', between: '位于区间内',
}
const units = (f: WatchFormState, unit: string) => f.baseline_kind === 'fixed_threshold' || f.change_unit === 'abs'
  ? unit : f.change_unit === 'pp' ? ' 个百分点' : '%'

export function conditionText(f: WatchFormState, unit: string) {
  const suffix = units(f, unit)
  const amount = f.threshold + suffix
  const raw = f.original?.config.rule as Record<string, unknown> | undefined
  if (f.baseline_kind === 'fixed_threshold') {
    if (isRange(f)) return f.threshold + ' 至 ' + f.upper + unit + (f.op === 'outside' ? ' 以外（不含边界）' : ' 以内（含边界）')
    return operators[f.op] + ' ' + amount
  }
  const first = f.direction === 'up' ? '上升' : '下降'
  const other = f.direction === 'both' ? ' 或上升至少 ' + (f.change_unit === 'abs' ? f.threshold : f.upper) + suffix : ''
  const delta = f.threshold === '' ? '' : first + '至少 ' + amount + other
  if (raw?.z_threshold == null || !f.baseline_kind.startsWith('rolling_')) return delta
  const connector = raw.require_both_delta_and_z ? ' 且 ' : ' 或 '
  return (delta ? delta + connector : '') + '波动评分达到 ' + raw.z_threshold
}

export function baselineText(f: WatchFormState) {
  const raw = f.original?.config.baseline as Record<string, unknown> | undefined
  if (['previous_period', 'period_over_period'].includes(f.baseline_kind)) {
    return Number(raw?.lag_periods ?? 1) === 1 ? '前一个统计周期' : '前 ' + raw?.lag_periods + ' 期'
  }
  if (f.baseline_kind === 'same_weekday_median') return '前 ' + (raw?.lookback_weeks ?? 8) + ' 周同一天的中位数'
  if (f.baseline_kind.startsWith('rolling_')) return '前 ' + (raw?.lookback_periods ?? 14) + ' 期的中位数'
  return baselines.find(b => b.value === f.baseline_kind)?.label ?? '已保存的比较规则'
}

export function WatchSummary({watch, metric, advanced}: {
  watch: MonitoringWatch; metric?: SemanticMetricSummary; advanced: boolean
}) {
  const version = watch.active_version_detail ?? watch.latest_version_detail
  const f = watchForm(version ? {...watch, draft_config: {...version}} : watch, metric?.unit, true)
  const unit = metric?.unit ?? ''
  const period = f.grain === 'month' ? '月' : f.grain === 'week' ? '周' : '日'
  const dimension = (key: string) => metric?.dimensions?.find(d => d.key === key)?.label || key
  const labels = Array.isArray(watch.draft_config.question_labels) ? watch.draft_config.question_labels : []
  const describe = ([key, value]: [string, unknown]) => {
    const item = labels.find(row => row?.dimension === key && row.value === value)
    return typeof item?.name === 'string' ? item.name : dimension(key) + ' ' + String(value)
  }
  const scope = Object.entries(f.scope).map(describe).join('、')
  const mode = f.monitoringTarget.mode
  const across = mode === 'overall' ? '整体检查' : (mode === 'both' ? '整体并逐个检查' : '逐个检查') + f.monitoringTarget.split_by.map(dimension).join('、')
  const roster = usesRoster(f) ? '（仅限名单内对象）' : ''
  const active = watch.state === 'active'
  const channels = version?.notifications?.length ?? 0
  const recoverOps: Record<string, string> = {lt: '达到或高于', lte: '高于', gt: '回落至或低于', gte: '低于'}
  const shift = f.direction === 'both' ? '偏差' : f.direction === 'down' ? '降幅' : '涨幅'
  const recovery = isRange(f) || f.recover_threshold === '' ? '不再触发' :
    f.baseline_kind === 'fixed_threshold' ? recoverOps[f.op] + ' ' + f.recover_threshold + unit :
    shift + '回到 ' + f.recover_threshold + units(f, unit) + ' 以内'
  const sections = [
    ['跟踪范围', (scope || (usesRoster(f) && mode === 'per_object' ? '已确认名单' : '全部已授权对象')) + ' · ' + across + roster],
    ['检查安排', scheduleText(f.cron) + (f.cron ? '（' + f.timezone + '）' : '') + (f.on_data_update ? '，数据更新时也检查' : '')],
    ['比较依据', '按' + period + '统计 · ' + baselineText(f)],
    ['发现异常', '连续 ' + f.consecutive + ' 期' + conditionText(f, unit)],
    ['指标恢复', '连续 ' + f.recover_periods + ' 期' + recovery],
    ['外部提醒', !active ? '当前状态不发送外部提醒' : channels ? '已配置 ' + channels + ' 个渠道，实际送达需另行核实' : '未配置渠道，请从待处理查看异常'],
    ['结果核实', f.require_verified_trust ? '要求独立复算通过' : '可记录未经独立复算的读数'],
  ]
  return <section className="rounded-lg border bg-elev/40 p-3.5 text-xs" data-testid="watch-summary">
    <h3 className="font-semibold text-fg">{watch.active_version_detail ? '生效规则' : version ? '已保存，尚未启用' : '草稿'} {version && 'v' + version.version}</h3>
    <dl className="mt-3 space-y-2">
      {sections.map(([name, value]) => <div key={name} className="grid grid-cols-[5rem_minmax(0,1fr)] gap-2">
        <dt className="text-dim">{name}</dt><dd className="break-words">{value}</dd>
      </div>)}
    </dl>
    {usesRoster(f) && (f.monitoringTarget.object_snapshot?.length
      ? <details className="mt-3 border-t pt-2">
          <summary className="cursor-pointer">已确认的跟踪名单 · {f.monitoringTarget.object_snapshot.length} 个对象</summary>
          <ul className="mt-2 max-h-48 space-y-1 overflow-y-auto text-dim">
            {f.monitoringTarget.object_snapshot.map((obj, i) => <li className="break-words" key={i}>
              {Object.entries(obj).map(describe).join(' · ')}
            </li>)}
          </ul>
          <p className="mt-2 text-dim">如需纳入新对象或移除已有对象，请在编辑配置时核对跟踪名单。</p>
        </details>
      : <p className="mt-3 text-warn">尚无已确认的名单，请在编辑配置时核对跟踪对象。</p>)}
    {advanced && <details className="mt-3 border-t pt-2">
      <summary className="cursor-pointer text-dim">查看技术配置</summary>
      <pre className="mt-2 overflow-auto whitespace-pre-wrap break-all text-2xs">{JSON.stringify(
        Object.fromEntries(['baseline', 'rule', 'budget', 'schedule'].map(key => [key, f.original?.config[key]])), null, 2,
      )}</pre>
    </details>}
  </section>
}
