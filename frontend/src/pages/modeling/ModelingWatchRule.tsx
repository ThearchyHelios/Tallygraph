import { changeUnit, comparisonThreshold } from '../monitoring/metricRules'

const directions = { down: '下降', up: '上升', both: '双向' }

type DraftRule = {
  direction: keyof typeof directions
  changeUnit: 'pp' | 'pct' | 'abs'
  threshold: string
  consecutive: string
  recovery: string
  periods: string
}

export function initialRule(unit: string): DraftRule {
  return {
    direction: 'down', changeUnit: changeUnit({}, unit), threshold: '3', consecutive: '2',
    recovery: '1', periods: '2',
  }
}

function numeric(text: string) {
  const normal = text.normalize('NFKC').trim()
  return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(normal) ? Number(normal) : Number.NaN
}

export function draftRule(form: DraftRule, unit: string, grain: string) {
  const threshold = numeric(form.threshold)
  const recovery = numeric(form.recovery)
  const consecutive = numeric(form.consecutive)
  const periods = numeric(form.periods)
  const baseline = {kind: grain === 'day' ? 'same_weekday_prev_week' : 'previous_period'}
  const rule = {direction: form.direction, change_unit: form.changeUnit}
  const comparison = comparisonThreshold({rule, baseline}, unit, threshold)
  const error = !Number.isFinite(threshold) || threshold <= 0 ? '变化阈值应大于零'
    : !Number.isFinite(recovery) || recovery < 0 ? '恢复阈值应为零或正数'
    : [consecutive, periods].some(n => !Number.isInteger(n) || n < 1 || n > 30)
      ? '连续异常和恢复期数请填写 1 至 30 的整数'
      : ''
  return {
    baseline, label: comparison.label, error,
    rule: {...rule, ...comparison.rule, consecutive, recover_periods: periods, ['recover_' + form.changeUnit]: recovery},
  }
}

export function ModelingWatchRule({value, onChange, unit, label, grain}: {
  value: DraftRule
  onChange: (next: DraftRule) => void
  unit: string
  label: string
  grain: string
}) {
  const percent = unit.includes('%')
  const number = (key: 'threshold' | 'consecutive' | 'recovery' | 'periods', title: string) => (
    <label className="flex flex-col gap-1">
      <span className="text-2xs text-dim">{title}</span>
      <input className="field" inputMode={key === 'consecutive' || key === 'periods' ? 'numeric' : 'decimal'}
        value={value[key]} onChange={event => onChange({...value, [key]: event.target.value})} />
    </label>
  )
  return (
    <fieldset className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
      <legend className="mb-2 font-medium">
        {grain === 'day' ? '与上周同日比较' : grain === 'week' ? '与上周比较' : '与上月比较'}
      </legend>
      <label className="flex flex-col gap-1">
        <span className="text-2xs text-dim">监控方向</span>
        <select aria-label="监控方向" className="field" value={value.direction}
          onChange={event => onChange({...value, direction: event.target.value as DraftRule['direction']})}>
          {Object.entries(directions).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
        </select>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-2xs text-dim">变化单位</span>
        <select aria-label="变化单位" className="field" value={value.changeUnit}
          onChange={event => onChange({...value, changeUnit: event.target.value as DraftRule['changeUnit']})}>
          {percent ? <option value="pp">百分点</option> : <option value="abs">实际增减量（{unit || '指标单位'}）</option>}
          <option value="pct">相对变化（%）</option>
        </select>
      </label>
      {number('threshold', directions[value.direction] + '阈值（' + label + '）')}
      {number('consecutive', '连续异常期数')}
      {number('recovery', '恢复阈值')}
      {number('periods', '恢复期数')}
      <p className="col-span-full text-dim">恢复阈值也按{label}计算。{value.direction === 'both' && '上升和下降使用同一阈值。'}
        {percent && '例如从 50% 升到 55%，上升了 5 个百分点，相对变化为 10%。'}</p>
    </fieldset>
  )
}
