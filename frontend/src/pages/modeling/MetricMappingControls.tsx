import type { MetricGrain, MetricKind, RatioPolicy } from '../../api/modeling'

type Calculation = {
  title: string
  value: string
  second?: string
  unit?: string
  note: string
}

export const calculations: Record<MetricKind, Calculation> = {
  ratio: {
    title: '比率', value: '分子列', second: '分母列', unit: '%',
    note: '在所选范围分别汇总分子和分母，再相除。请按业务口径确认是否允许超出 0% 至 100%。',
  },
  sum: { title: '求和', value: '数值列', note: '累加统计期内的数值。金额等度量请确认单位一致。' },
  count: { title: '计数', value: '计数列', note: '逐行统计此列的非空记录数。' },
  distinct_count: {
    title: '去重计数', value: '唯一标识列',
    note: '在整个统计期和对象范围内去重。相同标识只计一次。',
  },
  average: { title: '平均值', value: '数值列', note: '根据统计期内的明细计算平均值。' },
  weighted_average: {
    title: '加权平均', value: '数值列', second: '权重列',
    note: '汇总每条数值与权重的乘积，再除以权重之和。',
  },
  last: {
    title: '期末快照', value: '余额或快照值列',
    note: '对每个对象取统计期内最后一天的快照，再跨对象求和。请绑定完整的对象维度，同一对象同一天只能有一条快照。',
  },
  growth: {
    title: '增长率', value: '本期值列', second: '对照期值列', unit: '%',
    note: '两列金额或数量需按同一范围对齐。先分别汇总，再计算增长率。对照期总量必须大于零。',
  },
}

export interface MetricMapping {
  kind: MetricKind
  grain: MetricGrain
  unit: string
  policy: RatioPolicy
}

export function readMapping(roles: Record<string, unknown>): MetricMapping {
  const kind = String(roles.metric_kind ?? '')
  return {
    kind: Object.hasOwn(calculations, kind) ? kind as MetricKind : 'ratio',
    grain: roles.metric_grain === 'week' || roles.metric_grain === 'month' ? roles.metric_grain : 'day',
    unit: String(roles.metric_unit ?? ''),
    policy: roles.ratio_policy === 'share' ? 'share' : 'unbounded',
  }
}

export function MetricMappingControls({ value, onChange }: {
  value: MetricMapping
  onChange: (next: MetricMapping) => void
}) {
  const definition = calculations[value.kind]
  return (
    <fieldset className="rounded-lg border bg-elev/30 p-3">
      <legend className="px-1 text-xs font-medium">指标计算方式</legend>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <label className="flex flex-col gap-1">
          <span>统计方法</span>
          <select data-testid="map-kind" className="field" value={value.kind}
            onChange={e => {
              const kind = e.target.value as MetricKind
              onChange({ ...value, kind, unit: kind === 'count' || kind === 'distinct_count' ? '个' : '' })
            }}>
            {Object.entries(calculations).map(([key, config]) => (
              <option key={key} value={key}>{config.title}</option>
            ))}
          </select>
        </label>
        {value.kind === 'ratio' && (
          <label className="flex flex-col gap-1">
            <span>比率的业务范围</span>
            <select data-testid="map-ratio-policy" className="field" value={value.policy}
              onChange={e => onChange({ ...value, policy: e.target.value as RatioPolicy })}>
              <option value="unbounded">允许超出 0% 至 100%</option>
              <option value="share">占比限定在 0% 至 100%</option>
            </select>
          </label>
        )}
        <label className="flex flex-col gap-1">
          <span>统计周期</span>
          <select data-testid="map-grain" className="field" value={value.grain}
            onChange={e => onChange({ ...value, grain: e.target.value as MetricGrain })}>
            <option value="day">按日</option>
            <option value="week">按周</option>
            <option value="month">按月</option>
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span>指标单位</span>
          <input data-testid="map-unit" className="field" value={definition.unit ?? value.unit} maxLength={32}
            disabled={!!definition.unit} required={!definition.unit} placeholder="如 元、分钟"
            onChange={e => onChange({ ...value, unit: e.target.value })} />
        </label>
      </div>
      <p className="mt-2 text-2xs text-dim">{definition.note}</p>
    </fieldset>
  )
}
