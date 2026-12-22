import { useEffect, useState } from 'react'
import { ApiError, get } from '../../api/http'

type Basis = {
  fingerprint: string
  metric_key: string
  metric_version: number
  report_revision: number
  target_period: string
  scope: Record<string, unknown>
  numerator: number
  denominator: number
  display: string
}
type Workspace = { enabled: boolean; baseline?: Basis; gaps: string[] }

export function MonitoringScenarioPanel({ runId }: { runId: string }) {
  const [data, setData] = useState<Workspace>()
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setData(undefined)
    setError('')
    get<Workspace>(`/monitoring/checks/${encodeURIComponent(runId)}/scenarios`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result) })
      .catch(err => {
        if (controller.signal.aborted) return
        if (err instanceof ApiError && [401, 403, 404].includes(err.status)) return
        setError('无法读取推演依据，请检查来源是否可用。')
      })
    return () => controller.abort()
  }, [runId, reload])
  if (error) return <p role="alert">{error} <button className="btn btn-sm" onClick={() => setReload(x => x + 1)}>重试</button></p>
  if (!data?.enabled) return null
  const card = data.baseline
  return (
    <details className="rounded-xl border bg-panel p-4 text-sm" data-testid="monitoring-scenarios">
      <summary className="cursor-pointer font-semibold">情景对比</summary>
      {!card ? <p className="mt-3 text-dim">{data.gaps.join(' ')}</p> : (
        <div className="mt-3 space-y-2">
          <p>{card.metric_key} v{card.metric_version} · 报告修订 {card.report_revision} · {card.target_period}</p>
          <p className="text-dim">{Object.entries(card.scope).map(([k,v]) => k + ' ' + String(v)).join(' · ') || '全部授权对象'}</p>
          <p className="tabular-nums">零干预复算　{card.numerator} ÷ {card.denominator} × 100 = <strong>{card.display}%</strong></p>
          <p className="text-xs text-dim">分母固定，仅作条件试算。原检查不变，尚未证明可以挽回的数量。</p>
        </div>
      )}
    </details>
  )
}
