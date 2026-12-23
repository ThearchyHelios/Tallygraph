import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { CompareForm, Comparison, type ScenarioSheet } from './ScenarioCompare'
import { DecisionPanel } from './ScenarioDecision'
import { monitoringRequestKey } from './monitoringRequestKey'
import { useCatalog } from '../../store/catalog'
import { ApiError, get, request } from '../../api/http'

type Basis = {
  fingerprint: string
  metric_key: string
  metric_version: number
  report_revision: number
  target_period: string
  model_ref: { id: string; version: string }
  scope: Record<string, unknown>
  numerator: number
  denominator: number
  display: string
}
type Control = {
  id: string
  revision: number
  maximum: number
  step: number
  owner: string
  source: string
  valid_until: string
  expired: boolean
  verified_actor: boolean
}
type Workspace = {
  enabled: boolean
  baseline?: Basis
  gaps: string[]
  sheet?: ScenarioSheet
  history: {id: string; revision: number}[]
  can_configure: boolean
  control?: Control
  control_revision: number
}

type Save = (path: string, body: object) => Promise<void>
const field = 'field mt-1 w-full'
const date = (s: string) => new Date(s).toLocaleString('zh-CN')
const source = (card: Basis) => ({
  expected_revision: card.report_revision, basis: card.fingerprint, model_ref: card.model_ref,
})

function VariableForm({ data, card, save }: { data: Workspace; card: Basis; save: Save }) {
  const limit = card.denominator - card.numerator
  if (!limit) return <p>已达到固定总量，没有可调空间。请复核其他可控因素。</p>
  const rule = data.control
  return (
    <div className="space-y-2">
      {rule && (
        <div className="rounded-lg border bg-bg p-3">
          <p className="font-medium">可回收净数量 · 修订 {rule.revision} {rule.expired && '· 已过期'}</p>
          <p>0 至 {rule.maximum} 件，每次 {rule.step} 件 · {rule.owner} · 有效至 {date(rule.valid_until)}</p>
          <p className="break-words text-xs text-dim">业务依据　{rule.source}</p>
          {!rule.verified_actor && <p className="text-xs text-dim">本机演练配置，仅可讨论。正式审批需登录后重新确认。</p>}
        </div>
      )}
      {!rule && !data.can_configure && <p>请管理员先确认净数量的业务上限、步长和来源。</p>}
      {data.can_configure && (
        <details open={!rule || rule.expired}>
          <summary className="cursor-pointer text-sm font-medium">{rule ? '修订可控量' : '确认可控量'}</summary>
          <form className="mt-2 space-y-2" onSubmit={e => {
            e.preventDefault()
            const input = new FormData(e.currentTarget)
            void save('/control', {
              ...source(card), prior_revision: data.control_revision, variable: 'increment', unit: 'unit_count',
              maximum: Number(input.get('maximum')), step: Number(input.get('step')),
              owner: input.get('owner'), source: input.get('source'),
              valid_until: new Date(String(input.get('valid_until'))).toISOString(),
            })
          }}>
            <p className="text-xs text-dim">确认分子、分母均按件数统计。上限需有业务依据，不能从历史贡献推算。新修订使旧待批项失效。</p>
            <div className="grid gap-2 sm:grid-cols-2">
              <label>可回收上限（件）<input required type="number" name="maximum" min={1} max={limit} className={field} /></label>
              <label>调整步长（件）<input required type="number" name="step" min={1} max={limit} className={field} /></label>
              <label>责任岗位<input required name="owner" maxLength={120} className={field} /></label>
              <label>有效至（本机时间）<input required type="datetime-local" name="valid_until" className={field} /></label>
            </div>
            <label className="block">授权来源与适用条件<input required name="source" maxLength={500} className={field} /></label>
            <button className="btn btn-sm" type="submit">保存可控量</button>
          </form>
        </details>
      )}
    </div>
  )
}

export function MonitoringScenarioPanel({ runId, rechecking }: { runId: string; rechecking: boolean }) {
  const url = `/monitoring/checks/${encodeURIComponent(runId)}/scenarios`
  const [params] = useSearchParams()
  const taskId = params.get('scenarioTask')
  const fromInbox = taskId !== null
  const panel = useRef<HTMLDetailsElement>(null)
  const [data, setData] = useState<Workspace>()
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  const [loaded, setLoaded] = useState(0)
  const [validating, setValidating] = useState(false)
  const [history, setHistory] = useState<ScenarioSheet>()
  const [saving, setSaving] = useState(false)
  // POST 成功后仍是旧修订。等对应的刷新完成，才能再次提交决定或审批。
  const refreshing = loaded !== reload
  const busy = saving || refreshing
  const pending = useRef<{ key: string; body: string } | null>(null)
  const refresh = () => setReload(x => x + 1)
  const failed = (err: unknown) => {
    if (err instanceof ApiError && [401, 403, 404].includes(err.status)) {
      setData(undefined)
      setError('')
      return
    }
    if (err instanceof ApiError && err.status === 409) setData(undefined)
    setError(err instanceof ApiError ? err.message : '无法读取推演依据，请稍后重试。')
  }
  useEffect(() => {
    if (rechecking) {
      setValidating(true)
      return
    }
    const controller = new AbortController()
    setError('')
    setHistory(undefined)
    get<Workspace>(url, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result) })
      .catch(err => {
        if (!controller.signal.aborted) {
          setData(undefined)
          failed(err)
        }
      })
      .finally(() => {
        if (controller.signal.aborted) return
        setLoaded(reload)
        setValidating(false)
      })
    return () => controller.abort()
  }, [url, reload, rechecking])
  useEffect(() => {
    if (taskId !== null && data?.enabled) panel.current?.scrollIntoView({ block: 'start' })
  }, [taskId, data?.enabled])

  const save: Save = async (path, body) => {
    if (busy) return
    const serialized = JSON.stringify(body)
    const action = path + serialized
    if (pending.current?.body !== action) pending.current = { key: monitoringRequestKey(), body: action }
    setSaving(true)
    setError('')
    try {
      await request(path.startsWith('/monitoring/') ? path : url + path, {
        method: 'POST', body: serialized, headers: { 'Idempotency-Key': pending.current.key },
      })
      pending.current = null
      void useCatalog.getState().refreshApprovals()
      refresh()
    } catch (err) {
      failed(err)
    } finally {
      setSaving(false)
    }
  }
  const warning = error && <p role="alert">{error} <button className="btn btn-sm" onClick={refresh}>刷新重试</button></p>
  if (!data?.enabled) return warning || null
  // An old inbox link must never become a request to sign a newer revision.
  if (fromInbox && data.sheet?.decision?.approval_task_id !== taskId) {
    return (
      <details hidden={validating} ref={panel} open className="rounded-xl border bg-panel p-4 text-sm" data-testid="monitoring-scenarios">
        <summary className="cursor-pointer font-semibold">情景对比</summary>
        <p role="alert" className="my-2">原待办已失效。请从待办箱打开当前申请，重新核对方案和决定理由。</p>
        <Link className="btn btn-sm" to="/apps?tab=inbox">返回待办箱</Link>
      </details>
    )
  }
  const card = data.baseline
  return (
    <details hidden={validating} ref={panel} open={fromInbox} className="rounded-xl border bg-panel p-4 text-sm" data-testid="monitoring-scenarios">
      <summary className="cursor-pointer font-semibold">情景对比</summary>
      {warning}
      {refreshing && <p role="status" className="mt-2 text-xs text-dim">正在更新情景对比…</p>}
      <fieldset className="mt-3 min-w-0 space-y-3" disabled={busy} aria-busy={busy}>
        {!card ? <p className="text-dim">{data.gaps.join(' ')}</p> : (<>
          <p>{card.metric_key} v{card.metric_version} · 报告修订 {card.report_revision} · {card.target_period}</p>
          <p className="text-dim">{Object.entries(card.scope).map(([k,v]) => k + ' ' + String(v)).join(' · ') || '全部授权对象'}</p>
          <p className="tabular-nums">零干预复算　{card.numerator} ÷ {card.denominator} × 100 = <strong>{card.display}%</strong></p>
          <p className="text-xs text-dim">分母固定，仅作条件试算。原检查不变，尚未证明可以挽回的数量。</p>
          <VariableForm key={data.control_revision} data={fromInbox ? { ...data, can_configure: false } : data} card={card} save={save} />
          {!fromInbox && data.control && !data.control.expired && <CompareForm key={'comparison'+data.control.id}
            submit={input => void save('', {
              ...source(card), prior_revision: data.sheet?.revision ?? 0, control_id: data.control!.id,
              valid_until: data.control!.valid_until, ...input,
            })} />}
        </>)}
        {data.sheet && <Comparison sheet={data.sheet} />}
        {data.sheet && <DecisionPanel key={data.sheet.id} sheet={data.sheet} save={card ? save : undefined} />}
        {data.history.length > 1 && <div className="flex flex-wrap gap-2">
          {data.history.slice(1).map(item => <button className="btn btn-sm" key={item.id}
            onClick={() => get<ScenarioSheet>('/monitoring/scenarios/' + item.id).then(setHistory).catch(failed)}>
            对照修订 {item.revision}
          </button>)}
          {history && <button className="btn btn-sm" onClick={() => setHistory(undefined)}>收起对照</button>}
        </div>}
        {history && <Comparison sheet={history} />}
        {history && <DecisionPanel sheet={history} />}
        <button className="btn btn-sm btn-ghost" onClick={refresh}>刷新推演依据</button>
        {fromInbox && <Link className="btn btn-sm" to="/apps?tab=inbox">返回待办箱</Link>}
      </fieldset>
    </details>
  )
}
