import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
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
  factor: '因子分解', quality: '质量检查', windows: '事件覆盖检查', ratio: '比率分解', product: '乘积分解',
}
const units: Record<string, string> = { percent: '%', pp: ' 个百分点', number: '', event: '', status: '' }

const basis: Record<string, string> = {
  external_reference_and_independent: '外部参考与独立复算均通过',
  external_reference: '外部参考核对', independent_recomputation: '独立复算',
  observation_only: '仅观察，未独立核验',
}
const factNames: Record<string, string> = {
  quality: '核验状态', base: '基期读数', target: '本期读数', delta: '两期变化', coverage: '事件覆盖',
}
const quality: Record<string, string> = { verified: '通过', observation_only: '仅观察', blocked: '核验未通过' }

function Compare({ original, current }: { original: string; current: DiagnosisReport }) {
  const [previous, setPrevious] = useState<DiagnosisReport>()
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let cancelled = false
    monitoringApi.getCheckReport(original).then(result => {
      if (cancelled) return
      if (result.diagnosis_run_id === original && result.metric_key === current.metric_key) setPrevious(result)
      else setFailed(true)
    }).catch(() => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [original, current.metric_key])
  if (failed) return <p role="alert">原报告当前不可读取，无法比较。</p>
  if (!previous) return <p role="status">核对原报告权限…</p>
  return (
    <div className="grid gap-3 sm:grid-cols-2" data-testid="revision-comparison">
      {[previous, current].map((item, i) => (
        <div key={item.diagnosis_run_id} className="min-w-0 space-y-1 rounded-lg border p-3">
          <p className="font-semibold">{i ? '本次重评' : '原检查'} · 口径 v{item.metric_version}</p>
          <p>{item.scope_label}</p>
          <p>{item.verified_claims?.find(c => c.kind === 'observation')?.text ?? '没有可逐条核对的读数'}</p>
          {i === 0 && <Link className="text-accent" to={`/monitoring/checks/${encodeURIComponent(original)}`}>查看原检查</Link>}
        </div>
      ))}
    </div>
  )
}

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
      <p>{basis[data.verification_basis] ?? quality[data.verification] ?? '核验方式未知'} · {coverage[data.coverage] ?? '事件覆盖情况未知'}</p>
      <dl className="divide-y rounded-lg border bg-panel px-3">
        {data.facts.map(fact => (
          <div key={fact.fact_id} className="grid gap-1 py-2 sm:grid-cols-[minmax(0,1fr)_auto] sm:gap-x-3">
            <dt className="text-fg">{factNames[fact.fact_id] || (fact.kind === 'residual' ? '未解释差额' : fact.display_name || fact.subject)} {fact.period}</dt>
            <dd className="font-semibold text-fg tnum">{coverage[fact.value] ?? quality[fact.value] ?? fact.value}{units[fact.unit] ?? fact.unit}</dd>
            <dd>{method[fact.operator.split('.')[0]] || '分解算子'}（{fact.operator}）{fact.rule_version && ` · 规则 ${fact.rule_version}`}</dd>
            <dd className="sm:col-span-2">
              <details>
                <summary className="cursor-pointer text-accent">查看 {fact.evidence_refs.length} 项来源</summary>
                {fact.evidence_refs.map((ref, index) => (
                  <p key={index} className="mt-1 break-all text-2xs">
                    {ref.kind === 'query_snapshot' ? '查询快照' : '检查记录'} · 修订 {ref.revision}
                    {ref.path && <span> · {ref.path.join(' / ')}</span>}
                    {ref.artifact && <span> · {ref.artifact}</span>}
                  </p>
                ))}
              </details>
            </dd>
          </div>
        ))}
      </dl>
      <p>截至 {data.as_of_utc} · 日历 {data.calendar_revision.slice(0, 10)} · 数据版本 {data.data_revision ?? '来源未提供'}</p>
    </div>
  )
}

export function ClaimEvidence({ report, onLoss }: { report: DiagnosisReport; onLoss: () => void }) {
  const [open, setOpen] = useState<string>()
  const [comparing, setComparing] = useState(false)
  const original = report.reevaluation_audit?.original_run_id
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
      {typeof original === 'string' && original && original !== report.diagnosis_run_id && (
        <>
          <button type="button" className="btn btn-sm" aria-expanded={comparing} onClick={() => setComparing(!comparing)}>对照原检查</button>
          {comparing && <Compare original={original} current={report} />}
        </>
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
