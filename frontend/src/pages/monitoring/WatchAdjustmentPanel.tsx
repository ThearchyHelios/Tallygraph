import { useEffect, useRef, useState } from 'react'
import { Sparkles } from 'lucide-react'
import { monitoringApi, type MonitoringWatch, type WatchAdjustment, type WatchAdvice } from '../../api/monitoring'
import { hasSecondThreshold, isRange, watchFormError, type WatchFormState } from './watchForm'
import { scheduleText } from './WatchSchedule'

function description(change: WatchAdjustment, form: WatchFormState, unit: string) {
  const {field, value} = change
  if (field === 'cron') return '检查时间　' + scheduleText(form.cron) + ' → ' + scheduleText(value)
  const count = field === 'consecutive' || field === 'recover_periods'
  const suffix = count ? ' 期' : form.baseline_kind === 'fixed_threshold' || form.change_unit === 'abs'
    ? unit : form.change_unit === 'pp' ? ' 个百分点' : '%'
  const label = {
    consecutive: '连续异常', recover_periods: '持续恢复', recover_threshold: '恢复阈值',
    threshold: isRange(form) ? '下限' : hasSecondThreshold(form) ? '下降阈值' : '异常阈值',
    upper: isRange(form) ? '上限' : '上升阈值',
  }[field]
  return label + '　' + (form[field] === '' ? '未设置' : form[field] + suffix) + ' → ' + value + suffix
}

function applyChecked(form: WatchFormState, changes: WatchAdjustment[]) {
  const updated = {...form}
  for (const change of changes) {
    if (change.field === 'cron') {
      updated.cron = change.value
      updated.frequency = undefined
    } else if (['consecutive', 'recover_periods', 'threshold', 'upper', 'recover_threshold'].includes(change.field)) {
      updated[change.field] = change.value
    }
  }
  return updated
}

export function WatchAdjustmentPanel({watch, form, unit, requirement, definitionRef, onBusy, onApply}: {
  watch: MonitoringWatch
  form: WatchFormState
  unit: string
  requirement: string
  definitionRef?: string
  onBusy: (busy: boolean) => void
  onApply: (draft: WatchFormState) => void
}) {
  const [prompt, setPrompt] = useState(requirement)
  const [response, setResponse] = useState<{base: WatchFormState; advice: WatchAdvice} | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [status, setStatus] = useState('')
  const active = useRef(true)
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])

  const original = form.original?.form
  // A manual change of unit, comparator or recurrence invalidates the server's interpretation.
  const changed = original && (['direction', 'op', 'change_unit', 'baseline_kind', 'cron', 'frequency'] as const)
    .some(field => original[field] !== form[field])
  const advice = response?.base === form ? response.advice : null
  const options = advice?.changes.filter(c => c.value !== form[c.field]) ?? []
  const checked = options.filter(c => selected.includes(c.field))
  const updated = applyChecked(form, checked)
  const error = checked.length ? watchFormError(updated) : ''

  async function review() {
    setResponse(null)
    setSelected([])
    setStatus('正在核对原话和现有规则…')
    onBusy(true)
    try {
      const result = await monitoringApi.suggestWatchChanges(watch, prompt.trim(), definitionRef)
      if (active.current) {
        setResponse({base: form, advice: result})
        setStatus('')
      }
    } catch (e) {
      if (active.current) setStatus(e instanceof Error ? e.message : '暂时无法获取建议，可继续手动调整。')
    } finally {
      if (active.current) onBusy(false)
    }
  }

  return <section className="flex flex-col gap-2 rounded-lg border bg-elev/50 p-3 text-xs" aria-label="调整已有监控">
    <label className="font-medium" htmlFor="adjust-prompt">想调整哪些规则？</label>
    <textarea id="adjust-prompt" className="field text-xs" rows={2} maxLength={2000}
      value={prompt} onChange={e => { setPrompt(e.target.value); setResponse(null); setStatus('') }}
      placeholder="例如，检查时间改为上午九点半，连续三期异常才提醒。" />
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="text-dim">可调整检查时刻、阈值和连续期数。其他设置请在下方手动调整。</span>
      <button type="button" className="btn btn-sm" disabled={changed || prompt.trim().length < 2 || prompt.length > 2000}
        onClick={() => void review()}><Sparkles size={13} />AI 核对修改建议</button>
    </div>
    {status && <p role="status">{status}</p>}
    {changed && <p className="text-dim">检查时间或比较方式已变更。请手动完成其余调整，或在保存后重新获取建议。</p>}
    {response && !advice && <p>规则已变动，原建议已失效。</p>}
    {advice && (advice.source === 'unavailable' ? <p role="status">暂时无法获取 AI 建议，请手动填写。现有设置已保留。</p> :
      !options.length ? <p role="status">没有可核实的新改动。请写清要调整的项目、数值和单位，或在下方手动调整。</p> :
      <>
        <p>请只勾选需要的改动。未勾选的项目保持原样，应用后仍需检查并保存。</p>
        {advice.unclear && <p className="text-warn">部分要求无法确认。请核对未列出的要求并手动调整。</p>}
        {options.map(change => (
          <label className="flex items-start gap-2 rounded border bg-panel p-2" key={change.field}>
            <input type="checkbox" checked={selected.includes(change.field)}
              onChange={e => setSelected(e.target.checked ? [...selected, change.field] : selected.filter(k => k !== change.field))} />
            <span>{description(change, form, unit)}
              <span className="mt-1 block text-dim">原话「{change.evidence}」</span>
            </span>
          </label>
        ))}
        {error && <p role="alert" className="text-warn">{error}</p>}
        <button type="button" className="btn btn-sm btn-primary self-start" disabled={!checked.length || !!error}
          onClick={() => {
            onApply(updated)
            setResponse(null)
            setStatus('已填入 ' + checked.length + ' 项改动，尚未保存。请核对后再保存并回放。')
          }}>仅将勾选项填入表单</button>
      </>)}
  </section>
}
