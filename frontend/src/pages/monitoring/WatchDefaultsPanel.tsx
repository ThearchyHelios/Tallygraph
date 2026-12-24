import { useEffect, useRef, useState } from 'react'
import { getWatchDefaults, type Defaults, type WatchDefaults } from '../../api/monitoringMaintenance'
import { summary } from './watchPreferences'
import type { WatchFormState } from './watchForm'

function settingsOf(form: WatchFormState): Defaults {
  return {
    cron: form.cron || undefined, timezone: form.timezone,
    max_queries: form.max_queries || undefined, max_seconds: form.max_seconds || undefined,
    max_llm_calls: form.max_llm_calls === '' ? undefined : form.max_llm_calls,
  }
}

export function WatchDefaultsPanel({form, update}: {
  form: WatchFormState
  update: (next: WatchFormState) => void
}) {
  const [preview, setPreview] = useState<WatchDefaults | null>(null)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const current = useRef<WatchFormState | null>(form)
  useEffect(() => {
    current.current = form
    setPreview(null)
    setBusy(false)
    return () => { current.current = null }
  }, [form])

  const before = settingsOf(form)
  const defaults = preview?.settings ?? {}
  // A ceiling on model usage never grants permission to switch on model use.
  const keepDisabled = (form.investigation_mode === 'deterministic' || form.max_llm_calls === 0) &&
    !!defaults.max_llm_calls
  const after = {...before, ...defaults}
  if (keepDisabled) after.max_llm_calls = before.max_llm_calls
  const differs = (Object.keys(after) as (keyof Defaults)[]).some(k => before[k] !== after[k])

  async function check(apply: boolean) {
    setBusy(true)
    setStatus('')
    try {
      const latest = await getWatchDefaults()
      if (current.current !== form) return
      if (!apply || latest.revision !== preview?.revision) {
        setPreview(latest)
        if (apply) setStatus('组织默认值已更新，请重新核对差异。表单尚未改动。')
        return
      }
      const next = {...form}
      if (defaults.cron != null) {
        next.cron = defaults.cron
        next.frequency = undefined
      }
      if (defaults.timezone != null) {
        next.timezone = defaults.timezone
        next.timezoneChosen = true
      }
      if (defaults.max_queries != null) next.max_queries = defaults.max_queries
      if (defaults.max_seconds != null) next.max_seconds = defaults.max_seconds
      if (defaults.max_llm_calls != null && !keepDisabled) {
        next.max_llm_calls = defaults.max_llm_calls
        if (!defaults.max_llm_calls) next.investigation_mode = 'deterministic'
      }
      update(next)
      setStatus('已将默认值填入当前表单，尚未保存。仍可手动调整。')
    } catch {
      if (current.current === form) setStatus('暂时无法核对组织设置，表单未改动。请重试或手动调整。')
    } finally {
      if (current.current === form) setBusy(false)
    }
  }

  return <div className="sm:col-span-2 space-y-2">
    <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void check(false)}>
      预览组织默认值
    </button>
    {status && <p role="status" className="text-dim">{status}</p>}
    {preview && <div className="space-y-2 rounded-lg border p-3">
      <p>{!Object.keys(defaults).length ? '组织还没有设置默认值。'
        : differs ? summary(after, before) : '当前表单已符合适用的组织默认值。'}</p>
      {keepDisabled && <p>当前已停用 AI 调查，采用组织默认值也不会开启。</p>}
      {defaults.max_llm_calls === 0 && <p>采用该设置后，仅按规则核算，不调用 AI 进行异常调查。</p>}
      {differs && <>
        <p className="text-dim">只调整以上项目。监控范围、统计周期、异常规则与通知保持不变。</p>
        <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void check(true)}>
          确认填入组织默认值
        </button>
      </>}
    </div>}
  </div>
}
