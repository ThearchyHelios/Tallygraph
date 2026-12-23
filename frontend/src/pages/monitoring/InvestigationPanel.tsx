import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Compass, RotateCw } from 'lucide-react'
import { ApiError, request } from '../../api/http'

type Mode = 'deterministic' | 'ai_assisted' | 'autonomous'
type Action = 'pause' | 'resume' | 'cancel' | 'advance'
type Item = {
  id: string
  revision: number
  state: string
  mode: Mode
  manual: boolean
  question: string
  stop_reason: string
  next_checks: string[]
  current: boolean
  deadline: string
  comparison: { as_of_utc: string; anomaly_window: { start: string; end: string } | null }
  budget: { max_queries: number; max_source_requests: number; max_tools: number; max_llm_calls: number }
  usage: { source_requests: number; pending_source_requests: number; tool_calls: number; llm_calls: number; pending_llm_calls: number; late_results: number }
  allowed_actions: Action[]
  steps: Array<{ ordinal: number; tool: string; at: string; output: {
    fallback?: boolean; refs?: string[]; checked_values?: string[]; history?: { sample_size?: number }
  } }>
  hypotheses: Array<{ label: string; prediction: string; falsifier: string; support: string[]; opposition: string[]; gaps: string[] }>
  method_suggestions: Array<{ case_id: string; method: string; conditions: string; counterexample: string }>
}
const tools: Record<string, string> = {
  verify_metric: '核对两期指标', verify_factors: '核对因子贡献', drill_dimension: '核对明细贡献',
  inspect_events: '核对关联记录', inspect_counter_examples: '检查历史对照与反证',
  recommend_methods: '查找已审核的核查方法', plan: '整理核查建议',
}
const actions: Record<Action, string> = { pause: '暂停调查', resume: '继续调查', cancel: '停止调查', advance: '执行下一步' }
const modes: Record<Mode, string> = { deterministic: '规则核查', ai_assisted: 'AI 辅助', autonomous: '自主调查' }
const states: Record<string, string> = {
  queued: '待执行', running: '执行中', paused: '已暂停', completed: '已完成', cancelled: '已停止', failed: '执行失败', limited: '核查受限',
}
const reasons: Record<string, string> = {
  evidence_sufficient: '已完成核查清单', source_blocked: '无法核对数据源', input_changed: '数据或定义已变更，请重新检查',
  no_new_information: '可执行的检查已完成，仍有待补资料', budget_timeout: '已到调查截止时间', budget_exhausted: '剩余额度不足',
  user_cancelled: '已按要求停止', uncertain_dispatch: '上次派发结果未封存，已停止重试并保留原额度占用', tool_unavailable: '工具暂不可用',
  permission_changed: '权限已变化',
}
const translate = (text: string) => Object.entries(tools).reduce((value, [key, label]) => value.replace(key, label), text)
const numeric = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 4 })
const describeEvidence = (step: Item['steps'][number]) => {
  const { checked_values, refs } = step.output
  if (checked_values?.length === 2) {
    return '基准值 ' + numeric.format(Number(checked_values[0])) + '，目标值 ' + numeric.format(Number(checked_values[1]))
  }
  if (!refs?.length) return ''
  const labels: Record<string, string> = { verify_factors: '构成因子', drill_dimension: '明细项', inspect_events: '关联记录' }
  return (labels[step.tool] ?? '核查依据') + ' ' + refs.length + ' 项'
}
const post = <T,>(path: string, data: unknown, key: string) => request<T>(path, {
  method: 'POST', cache: 'no-store', headers: { 'Idempotency-Key': key }, body: JSON.stringify(data), timeoutMs: 20_000,
})
const active = (item: Item | null) => !!item && ['queued', 'running', 'paused'].includes(item.state)

export function InvestigationPanel({ runId, revision }: { runId: string; revision: number }) {
  return <Investigation key={runId + '/' + revision} runId={runId} revision={revision} />
}

function Investigation({ runId, revision }: { runId: string; revision: number }) {
  const base = '/monitoring/checks/' + encodeURIComponent(runId) + '/investigations'
  const [job, setJob] = useState<Item | null>(null)
  const [visible, setVisible] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [busy, setBusy] = useState(false)
  const [manual, setManual] = useState(false)
  const [mode, setMode] = useState<Mode>('deterministic')
  const [question, setQuestion] = useState('')
  const [cap, setCap] = useState(4)
  const [supplement, setSupplement] = useState(false)
  const [formError, setFormError] = useState('')
  const sequence = useRef(0)
  const retry = useRef<{ hash: string; key: string } | null>(null)

  const fail = useCallback((e: unknown) => {
    setJob(null)
    setConflict(false)
    setFormError('')
    if (e instanceof ApiError && [401, 403, 404].includes(e.status)) {
      setVisible(false)
      setError('')
    } else {
      setError(e instanceof ApiError && e.status === 409 ? '检查或调查已更新，请重新载入。'
        : e instanceof ApiError && e.status === 422 ? '请核对调查范围、来源上限及补充记录的起止时间。'
          : '暂时无法获取调查记录，请重试。')
    }
  }, [])

  const refresh = useCallback(async () => {
    const serial = ++sequence.current
    try {
      const data = await request<{ enabled: boolean; item?: Item }>(base, { cache: 'no-store', timeoutMs: 15000 })
      if (serial !== sequence.current) return
      setVisible(data.enabled)
      setJob(data.item ?? null)
      setError('')
    } catch (e) { if (serial === sequence.current) fail(e) }
  }, [base, fail])

  useEffect(() => {
    void refresh()
    const clear = () => { sequence.current++; setJob(null); setVisible(false) }
    const focus = () => { void refresh() }
    window.addEventListener('pagehide', clear)
    window.addEventListener('pageshow', focus)
    window.addEventListener('focus', focus)
    return () => {
      sequence.current++
      window.removeEventListener('pagehide', clear)
      window.removeEventListener('pageshow', focus)
      window.removeEventListener('focus', focus)
    }
  }, [refresh])
  useEffect(() => {
    if (!job || busy) return
    const timer = window.setTimeout(refresh, active(job) ? 1500 : 15000)
    return () => window.clearTimeout(timer)
  }, [job, busy, refresh])

  async function mutate(action?: Action, material?: unknown) {
    const path = action && job ? '/monitoring/investigations/' + job.id + '/actions' : base
    const data = action && job ? { action, expected_revision: job.revision } : {
      expected_revision: revision, mode, manual, question, material, previous_id: job?.id,
      budget: { max_queries: cap, max_source_requests: cap, max_llm_calls: mode === 'deterministic' ? 0 : 1 },
    }
    const hash = JSON.stringify([path, data])
    if (retry.current?.hash !== hash) retry.current = { hash, key: crypto.randomUUID?.() ?? crypto.getRandomValues(new Uint32Array(4)).join('-') }
    const serial = ++sequence.current
    setBusy(true)
    setConflict(false)
    setFormError('')
    try {
      const result = await post<Item>(path, data, retry.current.key)
      if (serial !== sequence.current) return
      retry.current = null
      setError('')
      setJob(result)
      setSupplement(false)
      // An accepted step may finish before the first normal poll. Never enable
      // controls against the dispatch receipt until we have re-read progress.
      if (result.state === 'running' || (result.state === 'queued' && !result.manual)) {
        await new Promise(resolve => window.setTimeout(resolve, 250))
        if (serial === sequence.current) await refresh()
      }
    } catch (e) {
      if (serial !== sequence.current) return
      if (!action && e instanceof ApiError && e.status === 422) {
        setFormError('请核对调查范围、来源上限及补充记录的起止时间。')
      } else if (e instanceof ApiError && e.status === 409) {
        setConflict(true)
        await refresh()
      } else fail(e)
    }
    finally { setBusy(false) }
  }

  if (!visible && !error) return null
  const waiting = active(job)
  return <section className="rounded-xl border bg-panel p-4 space-y-3 text-xs" aria-label="调查记录">
    <header className="flex flex-wrap items-center gap-2">
      <Compass size={16} className="text-accent" />
      <h3 className="text-sm font-semibold text-fg">调查记录</h3>
      <span role="status">{job && (states[job.state] + ' · ' + modes[job.mode])}</span>
      <button className="btn btn-xs ml-auto" type="button" onClick={() => void refresh()} disabled={busy}><RotateCw size={12} />刷新调查</button>
    </header>
    {error && <p role="alert" className="text-[var(--warn)]">{error}</p>}
    {conflict && visible && <p role="alert">调查进度已变化，本次操作未执行。请核对最新记录后再操作。</p>}
    {job && <>
      {job.question && <p>{job.question}</p>}
      <p className="text-dim">
        来源请求 {job.usage.source_requests} / {Math.min(job.budget.max_queries, job.budget.max_source_requests)}
        {job.usage.pending_source_requests > 0 && '（另有预留 ' + job.usage.pending_source_requests + '）'}
        {' · '}工具 {job.usage.tool_calls} / {job.budget.max_tools}
        {' · '}模型 {job.usage.llm_calls} / {job.budget.max_llm_calls}
        {job.usage.pending_llm_calls > 0 && '（另有预留 ' + job.usage.pending_llm_calls + '）'}
        {job.mode !== 'deterministic' && !job.usage.llm_calls && !job.usage.pending_llm_calls && ' · 尚未调用模型，按规则核查'}
        {job.usage.late_results > 0 && ' · 已忽略迟返结果 ' + job.usage.late_results + ' 次'}
      </p>
      {!job.current && <p role="alert">原检查已失效。请重新检查，历史记录仅供核对。</p>}
      {job.stop_reason && <p>{reasons[job.stop_reason] ?? '已停止，需人工复查。'}</p>}
      {waiting && <p className="text-dim">截止于 {new Date(job.deadline).toLocaleString()}，暂停期间继续计时。</p>}
      <div className="flex flex-wrap gap-2">
        {job.allowed_actions.map(a => <button key={a} className="btn btn-xs" type="button" disabled={busy}
          onClick={() => void mutate(a)}>{actions[a]}</button>)}
      </div>
      {!!job.steps.length && <ol className="space-y-1 border-l pl-3">
        {job.steps.map(s => <li key={s.ordinal}>
          <time className="mr-2 text-dim" dateTime={s.at}>{new Date(s.at).toLocaleTimeString()}</time>
          {s.ordinal}. {tools[s.tool]}
          {s.output.fallback && ' · 模型不可用或建议无效，已使用规则'}
          {s.output.history?.sample_size != null && ' · 可比历史日 ' + s.output.history.sample_size + ' 个'}
          {!!s.output.refs?.length && ' · ' + describeEvidence(s)}
        </li>)}
      </ol>}
      {!!job.next_checks.length && <p>尚待检查 {job.next_checks.map(t => tools[t]).join('、')}</p>}
      <div className="grid gap-2 lg:grid-cols-3">
        {job.hypotheses.map(h => <article key={h.label} className="space-y-2 rounded-lg border p-3">
          <h4 className="font-medium">{h.label}</h4>
          <p>{h.prediction}</p>
          <p className="text-dim">证伪条件为{h.falsifier}</p>
          <p className="text-[var(--warn)]">反证 · {h.opposition.join(' ') || '尚无可用反证'}</p>
          <p>支持 · {h.support.join(' ') || '尚无支持记录'}</p>
          <p className="text-dim">待补 · {translate(h.gaps.join(' ') || '暂无')}</p>
        </article>)}
      </div>
      <p className="text-dim">关联线索和补充材料均需人工核实，不能直接认定根因。</p>
      {job.method_suggestions.map(s => <p key={s.case_id}>历史核查方法 · {s.method}。适用条件为{s.conditions}。反例为{s.counterexample}</p>)}
      {!!job.method_suggestions.length && <Link className="text-accent" to={'/monitoring/reviews?caseRun=' + encodeURIComponent(runId)}>复核历史方法</Link>}
    </>}
    {!waiting && !error && job?.current !== false && <form className="space-y-3" onChange={() => setFormError('')} onSubmit={e => {
      e.preventDefault()
      if (!supplement) return void mutate()
      const fields = new FormData(e.currentTarget)
      const time = (field: string) => new Date(String(fields.get(field)))
      const start = time('active_from'), end = time('active_to')
      const interruption = time('interrupted_from'), recovery = time('interrupted_to')
      const recorded = time('recorded_at')
      if ([start, end, interruption, recovery, recorded].some(d => !Number.isFinite(d.getTime()))) {
        return setFormError('请填写有效的本地日期和时间。')
      }
      if (end <= start) return setFormError('计划结束须晚于计划开始。')
      if (recovery <= interruption) return setFormError('中断结束须晚于中断开始。')
      if (recorded < recovery) return setFormError('记录时间不能早于中断结束。')
      void mutate(undefined, {
        kind: 'activity', recorded_at: recorded.toISOString(),
        activity: [{ start: start.toISOString(), end: end.toISOString() }],
        disruptions: [{ start: interruption.toISOString(), end: recovery.toISOString() }],
      })
    }}>
      <div className="flex flex-wrap items-center gap-3">
        <label>核查方式 <select className="field" value={mode} onChange={e => setMode(e.target.value as Mode)}>
          {Object.entries(modes).map(([key, name]) => <option value={key} key={key}>{name}</option>)}
        </select></label>
        <label>来源请求上限 <input className="field w-20" required type="number" min={1} max={12}
          value={cap || ''} onChange={e => setCap(Number(e.target.value))} /></label>
        <label><input type="checkbox" checked={manual} onChange={e => setManual(e.target.checked)} /> 逐步执行</label>
        <label><input type="checkbox" checked={supplement} onChange={e => setSupplement(e.target.checked)} /> 补充时间记录</label>
      </div>
      {supplement && <fieldset className="grid gap-2 md:grid-cols-2">
        <legend>按本地时区（{Intl.DateTimeFormat().resolvedOptions().timeZone}）输入原始记录，晚于原检查截止时间的资料将被排除。</legend>
        {job?.comparison && <p className="md:col-span-2 text-dim">
          原检查截止于 {new Date(job.comparison.as_of_utc).toLocaleString()}。
          {job.comparison.anomaly_window && <>目标业务时段为 {new Date(job.comparison.anomaly_window.start).toLocaleString()} 至 {new Date(job.comparison.anomaly_window.end).toLocaleString()}。</>}
        </p>}
        {Object.entries({ recorded_at: '记录时间', active_from: '计划开始', active_to: '计划结束', interrupted_from: '中断开始', interrupted_to: '中断结束' })
          .map(([key, name]) => <label key={key}>{name} <input required className="field" type="datetime-local" name={key} /></label>)}
      </fieldset>}
      <label className="flex gap-2 items-center">核查问题<input className="field flex-1" maxLength={400} value={question}
        placeholder="选填，保留供人工接管" onChange={e => setQuestion(e.target.value)} /></label>
      {formError && <p role="alert" className="text-[var(--warn)]">{formError}</p>}
      <button type="submit" className="btn btn-primary btn-xs" disabled={busy}>{job ? '新建调查修订' : '发起调查'}</button>
    </form>}
  </section>
}
