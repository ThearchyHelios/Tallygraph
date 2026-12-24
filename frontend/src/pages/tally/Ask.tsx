import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { Search } from 'lucide-react'
import { operations, send, useJob, type Data, type Query, type Release, type Result } from './api'
import { ErrorLine, Field } from './common'
import { QueryForm } from './QueryForm'

export function Ask({ releases, onDone }: { releases: Release[]; onDone: (result: Result) => void }) {
  const state = useLocation().state as { question?: string; scope?: { name: string; id: string }[] } | null
  const [text, update] = useState(state?.question?.trim() || '')
  const [answer, set] = useState<Data>()
  const job = useJob()
  const scope = state?.scope || []
  const ask = (id?: string) => job.run(async () => {
    set(undefined)
    set(await send<Data>('/resolve', { text, release_id: id, source_ids: scope.map(x => x.id) }))
  })
  const seed = answer?.request as Query | undefined
  const release = releases.find(r => r.release_id === seed?.release_id)
  useEffect(() => {
    if (state?.question?.trim()) void ask()
  }, [])
  return <div className="tg-stack">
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
    </section>
    {release && seed && <QueryForm key={seed.release_id + text} seed={seed} releases={[release]} onDone={onDone} />}
  </div>
}
