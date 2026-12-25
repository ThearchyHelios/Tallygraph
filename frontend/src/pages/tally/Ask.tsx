import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { Search } from 'lucide-react'
import { actionKey, operations, send, useJob, useRemote, type Data, type Query, type Release, type Result } from './api'
import { ModelChoice } from './Learn'
import { ErrorLine, Field, Raw } from './common'
import { QueryForm } from './QueryForm'

export function Ask({ releases, onDone }: { releases: Release[]; onDone: (result: Result) => void }) {
  const state = useLocation().state as { question?: string; scope?: { name: string; id: string }[] } | null
  const [text, update] = useState(state?.question?.trim() || '')
  const [answer, set] = useState<Data>()
  const job = useJob()
  const scope = state?.scope || []
  const [learned, mode] = useState(releases.some(r => r.learned))
  const ask = (id?: string) => job.run(async () => {
    set(undefined)
    set(await send<Data>('/resolve', { text, release_id: id, source_ids: scope.map(x => x.id) }))
  })
  const seed = answer?.request as Query | undefined
  const release = releases.find(r => r.release_id === seed?.release_id)
  useEffect(() => {
    if (!learned && state?.question?.trim()) void ask()
  }, [])
  return <div className="tg-stack">
    {releases.some(r => r.learned) && releases.some(r => !r.learned) && <div className="tg-line">
      <button className="btn" aria-pressed={learned} onClick={() => mode(true)}>学习发布</button>
      <button className="btn" aria-pressed={!learned} onClick={() => mode(false)}>历史格式发布</button>
    </div>}
    {learned ? <SemanticQuestion initial={text} scope={scope.map(x => x.id)} releases={releases} onDone={onDone} /> :
    <section className="tg-panel tg-stack">
      <div className="tg-line"><h2>从业务问题开始</h2><Link to="/tally" className="tg-link tg-actions">直接填写查询条件</Link></div>
      <form className="tg-stack" method="post" action="/api/tally/resolve" onSubmit={e => { e.preventDefault(); void ask() }}>
        <Field label="业务问题">
          <textarea className="field" rows={2} required maxLength={1000} value={text} name="text" disabled={job.busy}
            placeholder="输入指标、期间和维度。可用“产线=甲线”指定成员。"
            onChange={e => { update(e.target.value); set(undefined); job.clear() }} />
        </Field>
        <div className="tg-line">
          <button className="btn btn-primary" disabled={!text.trim() || job.busy} type="submit">
            <Search size={14} aria-hidden />匹配批准口径</button>
          {scope.length > 0 ? <span>限定来源 · {scope.map(x => x.name).join('、')}</span> :
            <span className="tg-meta">仅匹配指标目录，不读取业务数据</span>}
          {releases.some(x => x.object_id === 'factory_teep') && <button type="button" className="tg-link tg-actions"
            onClick={() => { update('2026年12月22日的 TEEP 相比 2026年12月15日为什么下降？按产线和班次拆解。'); set(undefined) }}>填入示例问题</button>}
        </div>
      </form>
      <ErrorLine message={job.error} />
      {answer && !seed && <div className="tg-tight">
        <p role="status">{answer.message}</p>
        <div className="tg-line">{answer.choices.map((x: Data) =>
          <button className="btn btn-ghost" key={x.release_id} type="button" onClick={() => void ask(x.release_id)}>
            {x.name} · {x.space}/{x.binding} v{x.version}
          </button>)}</div>
      </div>}
      {answer && seed && <div className="tg-note" role="status">
        <b>{answer.recognition.metric} · {answer.recognition.calendar}
          {seed.operations.length > 0 && ' · ' + seed.operations.map(x => operations[x]).join('、')}</b>
        <p>{answer.review}</p>
        {answer.clarifications.map((note: string) => <p key={note}>• {note}</p>)}
      </div>}
      {answer && seed && !release && <p role="alert">指标已下线，请刷新并重新选择。</p>}
    </section>}
    {!learned && release && seed && <QueryForm key={seed.release_id + text} seed={seed} releases={[release]} onDone={onDone} />}
  </div>
}



export function SemanticQuestion({ releases, onDone, previous, scope = [], initial = '' }: {
  releases: Release[]; onDone: (r: Result) => void; previous?: string; scope?: string[]; initial?: string
}) {
  const [consent, choose] = useState<Data>({})
  const [text, edit] = useState(initial)
  const [selected, select] = useState('')
  const [answer, set] = useState<Data>()
  const models = useRemote<Data>('/models', 0)
  const job = useJob()
  const ask = () => job.run(async () => {
    set(undefined)
    const reading = await send<Data>('/understand', { text, release_id: selected || null, previous, source_ids: scope, consent })
    if (!reading.request) { set(reading); return }
    const plan = await send<Data>('/plan', reading.request)
    set({ ...reading, plan, key: actionKey() })
  })
  return <section className="tg-panel tg-stack">
    <h2>{previous ? '沿用这次问数的条件追问' : '用已学习的业务定义问数'}</h2>
    {!previous && <Field label="正式发布"><select className="field" value={selected} disabled={job.busy}
      onChange={e => { select(e.target.value); set(undefined) }}>
      <option value="">在授权目录中自动匹配</option>
      {releases.filter(x => x.learned && !x.needs_types).map(x => <option key={x.release_id} value={x.release_id}>{x.name} · v{x.version}</option>)}
    </select></Field>}
    <Field label="业务问题"><textarea className="field" rows={3} value={text} maxLength={1000} disabled={job.busy}
      onChange={e => { edit(e.target.value); set(undefined) }} /></Field>
    <ModelChoice providers={models.data?.providers || []} value={consent} change={choose} />
    <ErrorLine message={models.error || job.error} />
    <div><button className="btn" onClick={ask} disabled={!text.trim() || !consent.approved || job.busy}>
      {job.busy ? '处理中…' : '核对问题和计算范围'}</button></div>
    {answer?.question && <p className="tg-warn">{answer.question} 请在上方补充并重新核对。</p>}
    {answer?.plan && <>
      <div className="tg-note">{answer.summary.map((v: string, i: number) => <p key={i}>{v}</p>)}</div>
      {answer.reading?.clauses?.map((c: Data, i: number) => {
        const op = ({ and: '同时满足', or: '任选', not: '取反', open: '分组开始', close: '分组结束',
          extend: '追加限制', alternative: '与原条件任选', replace: '替换整组限制',
          filter: c.op === 'clear' ? '清除限制' : c.op === 'exclude' ? '排除成员' : '限定成员' } as Data)[c.use]
        return op && <span key={i}>「{c.quote}」 → {op} {c.role}</span>
      })}
      <Raw title="逐段对应、模型复读和来源计划" data={answer.plan} />
      {answer.plan.choices.flatMap((x: Data) => x.checks.filter((c: Data) => c.state === 'violated')
        .map((c: Data) => <p key={c.operation} className="tg-warn">{c.message}</p>))}
      {answer.plan.selected && <div><button className="btn btn-primary" disabled={job.busy}
        onClick={() => job.run(async () => onDone(await send<Result>('/execute', {
          request: answer.request, plan_id: answer.plan.plan_id, key: answer.key, allow_partial: answer.plan.status === 'partial',
        })))}>{answer.plan.status === 'partial' ? '接受上述限制并取可用部分' : '确认原话和范围，执行计算'}</button></div>}
    </>}
  </section>
}
