import { useState } from 'react'
import { read, send, useJob, useRemote, type Data } from './api'
import { ErrorLine, Field, Raw } from './common'
import type { Sources } from './Sources'

export function ModelChoice({ providers, value, change }: {
  providers: Data[]; value: Data; change: (v: Data) => void
}) {
  const selected = providers.find(p => p.id === value.provider && p.destination === value.destination)
  return <div className="tg-stack">
    <Field label="允许使用的模型"><select className="field" value={selected?.id || ''} onChange={e => {
      const p = providers.find(p => p.id === e.target.value)
      change({ provider: p?.id, destination: p?.destination, approved: false })
    }}>
      <option value="">{providers.length ? '选择接入' : '请先在设置中启用真实模型'}</option>
      {providers.map(p => <option key={p.id} value={p.id}>{p.name} · {p.model} · {p.host}</option>)}
    </select></Field>
    {selected && <label className="tg-pick"><input type="checkbox" checked={!!value.approved}
      onChange={e => change({ ...value, approved: e.target.checked })} />
      我有权将本次材料、问题、目录及必要的受限探查摘要交给 {selected.host}，允许模型在只读范围内探查</label>}
  </div>
}

export function scopeText(expr: Data[][] = []) {
  return expr.map(g => '(' + g.map(t => t.field + ' ' + ({
    eq: '=', ne: '≠', lt: '<', le: '≤', gt: '>', ge: '≥', in: '属于', not_in: '排除', is_null: '为空', present: '非空',
  } as Data)[t.op] + ' ' + t.values.join('、')).join(' 且 ') + ')').join(' 或 ') || '无附加限制'
}
function term(t: Data) {
  return (t.op === 'sum' ? '求和 ' + t.field : '计数') + ' · ' + scopeText(t.where)
}

export function Learn({ sources, refresh, reload }: {sources: Sources; refresh: number; reload: () => void}) {
  const job = useJob()
  const [item, set] = useState<Data>()
  const [text, edit] = useState('')
  const [consent, choose] = useState<Data>({})
  const [picked, select] = useState<string[]>([])
  const index = useRemote<Data>('/learning', refresh)
  const tables = sources.sources.flatMap(s => Object.keys(s.tables).map(table =>
    ({ name: s.name, table, source_id: s.id, id: s.id + '/' + table })))
  const submit = () => job.run(async () => {
    const next = item ? await send<Data>('/learning/' + item.id + '/answer', {
      revision: item.revision, response: text, consent,
    }) : await send<Data>('/learning', { consent, materials: text,
      sources: tables.filter(t => picked.includes(t.id)).map(({ table, source_id }) => ({ table, source_id })) })
    set(next); edit(''); reload()
  })
  const proposal = item?.proposal
  return <div className="tg-stack">
    <div className="tg-line"><h2>从业务资料学习</h2>
      <select className="field" aria-label="继续建模" disabled={job.busy} value={item?.id || ''}
        onChange={e => { const id = e.target.value; void job.run(async () => {
          set(id ? await read<Data>('/learning/' + id) : undefined); edit(''); choose({})
        }) }}>
        <option value="">新建任务</option>
        {index.data?.tasks.map((t: Data) => <option key={t.id} value={t.id}>{t.name} · 第 {t.revision} 版</option>)}
      </select>
    </div>
    {!item && <fieldset className="tg-toggles"><legend>选择授权资料表，含明细和独立应报依据</legend>
      {tables.map(t => <label key={t.id}><input type="checkbox" checked={picked.includes(t.id)}
        onChange={e => select(e.target.checked ? [...picked, t.id] : picked.filter(k => k !== t.id))} />
        {t.name} · {t.table}</label>)}
      {!tables.length && <span>请先在数据目录接入只读表。</span>}
    </fieldset>}
    {item && <>
      <details className="tg-details"><summary>查阅原始材料与历次回答</summary>
        <p style={{whiteSpace: 'pre-wrap'}}>{item.materials}</p></details>
      {proposal && <>
        <h2>{proposal.name} · {proposal.unit}</h2>
        <p>明细 {item.tables[proposal.fact.table].name} · 按 {proposal.fact.day} 归期 · 身份 {proposal.fact.keys.join('、')} ·
          应报依据 {proposal.roster ? item.tables[proposal.roster.table].name : '尚缺'}</p>
        {proposal.variants.map((v: Data, i: number) => <div className="tg-note" key={i}>
          <strong>{i+1}　{v.meaning}</strong>
          <p>依据　「{v.quote}」</p>
          <p>总体　{scopeText(v.population)}</p>
          <p>{v.right ? '分子' : '计算'}　{term(v.left)}</p>
          {v.right && <p>分母　{term(v.right)}</p>}
        </div>)}
        {proposal.unresolved.map((v: string) => <p className="tg-warn" key={v}>{v}</p>)}
      </>}
      {item.question && <p className="tg-warn">{item.question}</p>}
      <Raw title="模型、工具调用与证据位置" data={{ audit: item.audit, probes: item.probes, locations: item.locations }} />
    </>}
    <Field label={item ? '用业务语言回答或纠正' : '业务资料与希望建立的概念'}>
      <textarea className="field" value={text} rows={6} onChange={e => edit(e.target.value)} />
    </Field>
    <ModelChoice providers={index.data?.providers || []} value={consent} change={choose} />
    <ErrorLine message={index.error || job.error} />
    <div><button className="btn btn-primary" disabled={job.busy || !text.trim() || !consent.approved || (!item && !picked.length)}
      onClick={submit}>{job.busy ? '正在核对资料与候选…' : item ? '结合回答重新建模' : '开始学习'}</button></div>
  </div>
}
