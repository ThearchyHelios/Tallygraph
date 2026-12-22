import { useEffect, useState } from 'react'
import { ChevronDown, ChevronRight } from 'lucide-react'
import { monitoringApi, type ClaimTrace, type DiagnosisReport, type VerifiedClaim } from '../../api/monitoring'

const coverage: Record<string, string> = {
  events_observed: '窗口内有匹配事件，尚不能确认因果',
  events_no_hits: '已查完整窗口，未命中事件',
  events_incomplete: '窗口覆盖不完整，可能漏掉事件',
  events_restricted: '权限不足，无法核对全部事件',
  events_not_run: '本次未查询事件',
  events_unknown: '事件覆盖情况未知',
}
const method: Record<string, string> = {
  period: '按业务期间取值', difference: '本期减基期', additive: '加法分解',
  symmetric_ratio: '对称比率分解', closure: '贡献闭合检查', window: '按事件窗口匹配',
  quality: '质量检查', windows: '事件覆盖检查', ratio: '比率分解', product: '乘积分解',
}
const units: Record<string, string> = { percent: '%', pp: ' 个百分点', number: '', event: '', status: '' }

function Trace({ claim, onLoss }: { claim: VerifiedClaim; onLoss: () => void }) {
  const [data, setData] = useState<ClaimTrace>()
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setFailed(false)
    monitoringApi.getClaim(claim.run_id, claim.claim_id, claim.revision, signal).then(trace => {
      if (signal.aborted) return
      const actual = trace.claim
      if (actual.run_id !== claim.run_id || actual.claim_id !== claim.claim_id ||
          actual.revision !== claim.revision || actual.text !== claim.text) {
        onLoss()
        return
      }
      setData(trace)
    }).catch(error => {
      if (signal.aborted) return
      if ([401, 403, 404, 409, 503].includes(error.status)) onLoss()
      else setFailed(true)
    })
    return () => controller.abort()
  }, [claim, onLoss, retry])
  if (failed) return <p role="alert">证据读取失败。<button className="btn btn-sm" onClick={() => setRetry(n => n + 1)}>重试</button></p>
  if (!data) return <p role="status">正在核对来源…</p>
  return (
    <div data-testid="claim-evidence" className="space-y-2 break-words bg-elev/50 p-3 text-xs text-dim">
      {!data.supersession.current && <p>该证据对应历史修订。</p>}
      <p className="text-fg">{Object.entries(claim.scope).map(([key, value]) => `${key} = ${value}`).join(' · ') || '授权范围内全部对象'}</p>
      <p>基期 {claim.base_period} · 本期 {claim.target_period} · {data.timezone}</p>
      <p>{data.verification_basis === 'independent_recomputation' ? '独立复算' : data.verification === 'verified' ? '已核验' : '仅观察'} · {coverage[data.coverage] ?? '事件覆盖情况未知'}</p>
      {data.facts.map(fact => (
        <div key={fact.fact_id} className="border-t pt-2">
          <p className="text-fg">{fact.period} {fact.object_path.axis} {fact.display_name || fact.subject} · {fact.value}{units[fact.unit] ?? fact.unit}</p>
          <p>{method[fact.operator.split('.')[0]] || '分解算子'}（{fact.operator}）</p>
          {fact.evidence_refs.map((ref, index) => (
            <p key={index} className="break-all text-2xs">
              {ref.kind === 'query_snapshot' ? '查询快照' : '检查记录'} · 修订 {ref.revision}
              {ref.path && <span> · {ref.path.join(' / ')}</span>}
              {ref.artifact && <span> · {ref.artifact}</span>}
            </p>
          ))}
        </div>
      ))}
      <p>截至 {data.as_of_utc} · 日历 {data.calendar_revision.slice(0, 10)} · 数据版本 {data.data_revision ?? '来源未提供'}</p>
    </div>
  )
}

export function ClaimEvidence({ report, onLoss }: { report: DiagnosisReport; onLoss: () => void }) {
  const [open, setOpen] = useState<string>()
  const review = report.field_review
  const confirmed = review?.confirmed_reason
  const claims = report.verified_claims ?? []
  const models = Object.entries((report.ai_usage?.by_model ?? {}) as Record<string, { calls?: number }>)
    .filter(([name, usage]) => name && name !== 'unknown' && Number(usage?.calls) > 0)
    .map(([name, usage]) => `${name}（${usage.calls} 次调用）`)
  return (
    <div className="mt-4 space-y-2 text-xs">
      {report.supersession?.current === false && (
        <p role="status" className="rounded-lg border p-3 text-[var(--warn)]">
          {report.evidence_status === 'legacy' ? '历史报告未逐条核验。' : '当前查看的是历史修订。'} 请重新检查后再用于决策。
        </p>
      )}
      {!!claims.length && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="font-semibold">逐条核对依据</h3>
            <span className="text-dim">口径 v{report.metric_version} · 报告修订 {report.report_revision}{models.length > 0 && ` · 模型 ${models.join('、')}`}</span>
          </div>
          <ul className="divide-y rounded-lg border">
            {claims.map(claim => {
              const expanded = open === claim.claim_id
              const Icon = expanded ? ChevronDown : ChevronRight
              return (
                <li key={claim.claim_id}>
                  <button type="button" data-testid="claim-toggle" aria-expanded={expanded}
                    className="flex w-full items-start gap-2 p-3 text-left leading-relaxed hover:bg-hover focus-visible:ring-2"
                    onClick={() => setOpen(expanded ? undefined : claim.claim_id)}>
                    <Icon className="mt-0.5 shrink-0 text-accent" size={14} />
                    <span>{claim.text}</span>
                  </button>
                  {expanded && <Trace claim={claim} onLoss={onLoss} />}
                </li>
              )
            })}
          </ul>
        </>
      )}
      {review && (
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="rounded-lg border p-3">
            <h3 className="font-semibold">现场确认</h3>
            {confirmed ? <><p>{confirmed.reason}</p><p className="break-all text-dim">{confirmed.actor} · {confirmed.recorded_at} · {confirmed.evidence_refs.join('、')}</p></> : <p>本次暂无有效确认</p>}
          </div>
          <div className="rounded-lg border p-3">
            <h3 className="font-semibold">指标恢复</h3>
            <p>{review.metric_recovered == null ? '尚无恢复记录' : review.metric_recovered ? '已恢复' : '未恢复'}</p>
          </div>
        </div>
      )}
    </div>
  )
}
