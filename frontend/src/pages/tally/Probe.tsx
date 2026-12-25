import { useState } from 'react'
import { assessments, read, send, useJob, useRemote, type Data } from './api'
import { ErrorLine, Field, Raw } from './common'
import { ModelChoice, scopeText } from './Learn'
import type { Sources } from './Sources'

export function Probe({ uid, enabled }: {uid: string; enabled: boolean}) {
  const path = '/records/' + uid + '/probe'
  const [local, save] = useState<Data>()
  const current = useRemote<Data>(path)
  const state = local || current.data
  const job = useJob()
  const [materials, notes] = useState(''), [lineage, origin] = useState('')
  const [exhaustive, confirm] = useState(false)
  const [consent, choose] = useState<Data>({})
  const [selected, select] = useState('')
  const [checked, mark] = useState<Data>()
  const models = useRemote<Data>('/models')
  const sources = useRemote<Sources>('/sources')
  const tables = sources.data?.sources.filter(s => s.snapshot).flatMap(s => Object.keys(s.tables).map(table =>
    ({ name: s.name, table, source_id: s.id, id: s.id + '/' + table }))) || []
  const table = tables.find(t => t.id === selected)
  const submit = () => job.run(async () => {
    if (!table) return
    save(await send<Data>(path, { materials, lineage, exhaustive, consent, previous: state?.id,
      source: { table: table.table, source_id: table.source_id } }))
    notes(''); origin(''); confirm(false); mark(undefined); choose({}); select('')
  })
  return <section className="tg-panel tg-stack">
    <h2>用独立材料核查竞争解释</h2>
    <ErrorLine message={current.error || job.error || models.error || sources.error} />
    {state && <>
      <div className="tg-note">
        <strong>{state.focus.axis} · {state.focus.member}　{state.focus.keys.join('、')} = {state.focus.subject.join('、')}</strong>
        <p>{state.focus.limit}</p>
      </div>
      {state.verdict?.length > 0 && <p>以下判断只针对模型提出的预测。请展开核对原话、实际检查条件及预期。即使记录吻合，也无法证明预测本身成立。</p>}
      {state.verdict?.map((v: Data) => <p key={v.text}><b>{assessments[v.status]}</b>　{v.text}</p>)}
      {state.history?.map((h: Data, i: number) => <details key={i} className="tg-details">
        <summary>{i+1}　{h.probe.question} · {h.finding === 'yes' ? '匹配' : h.finding === 'no' ? '确认缺席' : '证据不足'}</summary>
        <p>检查前仍需区分　{h.live_before.join('、')}</p>
        <p>依据　「{h.probe.quote}」</p>
        <p>第 {h.round} 轮　{state.sources[h.round-1].lineage} · {state.sources[h.round-1].table}　
          以 {h.probe.relation.keys.join('、')} 对应对象，按 {h.probe.relation.day} 归期，检查是否有记录满足 {scopeText([[h.probe.condition]])}</p>
        <ul>{h.probe.expect.map((v: string, j: number) => <li key={j}>
          {state.hypotheses[j]}　{v === 'yes' ? '预期存在' : v === 'no' ? '预期缺席' : '无明确预测'}　
          {assessments[h.after[j]]}
        </li>)}</ul>
        <p>核查 {h.checked} 条，匹配 {h.matched} 条。{h.limit}</p>
      </details>)}
      {state.next && <p>建议补查　{state.next}</p>}
      {state.limit && <p className="tg-warn">{state.limit}</p>}
      {state.id && <>
        <Raw title="按轮次查看假设、预测与来源回执" data={state} />
        <div><button className="btn" disabled={job.busy} onClick={() => job.run(async () => mark(await read<Data>(path + '/verify')))}>复核取证</button>
          {checked && <span>　已按固定版本复核 {checked.count} 项</span>}</div>
      </>}
      {enabled && <><Field label="新增已授权的独立取证表"><select className="field" value={selected} onChange={e => select(e.target.value)}>
        <option value="">选择版本化来源</option>
        {tables.map(t => <option key={t.id} value={t.id}>{t.name} · {t.table}</option>)}
      </select></Field>
      <Field label="原始出处（同源副本填写同一出处）"><input className="field" maxLength={180} value={lineage} onChange={e => origin(e.target.value)} /></Field>
      <Field label="说明资料记录的含义、对应对象和日期，以及掌握的业务经验">
        <textarea className="field" rows={4} maxLength={6000} value={materials} onChange={e => notes(e.target.value)} /></Field>
      <label><input type="checkbox" checked={exhaustive} onChange={e => confirm(e.target.checked)} />
        已独立确认该来源完整覆盖本期该对象，可用未出现的记录判断缺席</label>
      <ModelChoice providers={models.data?.providers || []} value={consent} change={choose} />
      <div><button className="btn btn-primary" disabled={!table || job.busy || !consent.approved || !lineage || materials.length < 5}
        onClick={submit}>{job.busy ? '核查中…' : '推导预测并主动核查'}</button></div></>}
    </>}
  </section>
}
