import { useState } from 'react'
import { Link } from 'react-router-dom'
import { ClipboardCheck, FileSearch, GitPullRequest } from 'lucide-react'
import { actionKey, assessments, fmt, send, short, stamp, useJob, type Data, type Result } from './api'
import { ErrorLine, Field, Raw, Table } from './common'

export type Done = (row: Result) => void

export function Inquiry({ result, onDone }: { result: Result; onDone: Done }) {
  const r = result.release, h = r.hypotheses
  const point = result.analysis?.comparison ? result.observations[result.analysis.comparison.target] :
    Object.values(result.observations).find(x => x.side === 'target') ?? Object.values(result.observations)[0]
  const [rule, setRule] = useState(Object.keys(h)[0])
  const [subject, setSubject] = useState('')
  const [start, setStart] = useState(point.window.from)
  const [end, setEnd] = useState(point.window.until)
  const [knownAt, setKnownAt] = useState(() => new Date().toISOString())
  const [plan, setPlan] = useState<Data>()
  const [key, setKey] = useState('')
  const job = useJob()
  if (!rule || !result.owned || !r.uses.includes('investigation')) return null
  const axis = h[rule].subject
  const index = point.groups.indexOf(axis)
  const available = new Map<string, string>()
  if (index >= 0) {
    for (const cell of point.cells) available.set(cell.members[index], cell.labels[index])
  } else {
    for (const f of result.request.filters) {
      if (f.dimension === axis && f.op === 'in' && f.members.length === 1) available.set(f.members[0], f.members[0])
    }
  }
  const selected = subject || [...available.keys()][0]
  const request = { anchor: result.id, hypothesis: rule, subject: selected, start, end, known_at: knownAt }
  const run = () => job.run(async () => {
    if (plan) {
      onDone(await send<Result>('/investigations', { request, plan_id: plan.plan_id, key }))
    } else {
      setPlan(await send<Data>('/investigations/plan', request))
      setKey(actionKey())
    }
  })
  return <details className="tg-panel tg-details">
    <summary><FileSearch size={15} aria-hidden /> 业务调查</summary>
    <form className="tg-stack" aria-label="业务调查" method="post" action="/api/tally/investigations"
          onChange={() => { setPlan(undefined); job.clear() }} onSubmit={e => { e.preventDefault(); void run() }}>
      <div className="tg-dates">
        <Field label="待核实的假设">
          <select className="field" name="hypothesis" value={rule} onChange={e => { setRule(e.target.value); setSubject('') }}>
            {Object.entries(h).map(([k, item]) => <option key={k} value={k}>{item.label}</option>)}
          </select>
        </Field>
        <Field label={r.dimensions[axis]?.label ?? '调查对象'}>
          <select className="field" name="subject" value={selected ?? ''} required onChange={e => setSubject(e.target.value)}>
            {Array.from(available).map(([k, v]) => <option value={k} key={k}>{v}</option>)}
          </select>
        </Field>
      </div>
      {!selected && <p className="tg-warn">当前原件无法确定对象。请先按{r.dimensions[axis]?.label}分组或指定唯一成员。</p>}
      <p>竞争解释为“{h[rule].alternative}”。{h[rule].limit}</p>
      <div className="tg-dates">
        <Field label="发生窗口开始"><input name="start" className="field" required value={start} onChange={e => setStart(e.target.value)} /></Field>
        <Field label="发生窗口结束"><input name="end" className="field" required value={end} onChange={e => setEnd(e.target.value)} /></Field>
      </div>
      <Field label="知识截止时点（带时区）"><input name="cutoff" className="field" required value={knownAt} onChange={e => setKnownAt(e.target.value)} /></Field>
      {plan && <div className="tg-note">
        <b>{plan.proposition}</b><p>将独立执行 {plan.queries} 次只读查询，检查支持、反证、时间覆盖和同源记录。原分析保持不变。</p>
      </div>}
      <ErrorLine message={job.error} />
      <div><button className="btn btn-primary" disabled={!selected || job.busy} type="submit"><ClipboardCheck size={14} aria-hidden />
        {plan ? '批准并取证' : '预览取证范围'}</button></div>
    </form>
  </details>
}

export function InvestigationResult({ result, builder, onRefresh }: { result: Result; builder: boolean; onRefresh: () => void }) {
  const v = result.investigation!, query = v.context.request
  const [reason, setReason] = useState('')
  const job = useJob()
  const events = [...v.support.map((e: Data) => ({ ...e, direction: '支持' })), ...v.contradict.map((e: Data) => ({ ...e, direction: '反证' }))]
  return <section className="tg-panel tg-stack">
    <div className="tg-line"><h3>{v.proposition}</h3>
      <span className="tg-pill caution">{assessments[v.assessment]}</span></div>
    <p>核查对象 {query.subject} · 截至 {stamp(query.known_at)} · {v.distinct_origins} 组来源</p>
    <div className="tg-summary">
      <div><span>支持记录</span><strong>{v.support.length}</strong></div>
      <div><span>反证记录</span><strong>{v.contradict.length}</strong></div>
      <div><span>支持记录去重时长</span><strong>{fmt(v.minutes)} <small>分钟</small></strong></div>
    </div>
    {events.length > 0 ? <Table title="调查证据" headers={['记录', '方向', '设备或对象', '窗口内时段', '记录时间']}>
      {events.map((item: Data, i: number) => <tr key={i}>
        <th scope="row">{item.id}</th><td>{item.direction}</td><td>{item.asset}</td>
        <td>{stamp(item.start)} <small>至 {stamp(item.end)}</small></td><td>{stamp(item.known_at)}</td>
      </tr>)}
    </Table> : <p>获准来源没有提供能区分该假设的材料。</p>}
    <p>还需排查 {v.alternative}。{v.limit}</p>
    <p className="tg-note">{v.claim_limit}</p>
    <Raw title="窗口与证据坐标" data={v} />
    <Link className="tg-link" to={'/tally/records/' + query.anchor}>回到起点 {short(query.anchor)}</Link>
    {builder && <form className="tg-stack" action={'/api/tally/investigations/' + result.id + '/review'} method="post" aria-label="记录复核意见"
      onSubmit={e => { e.preventDefault(); void job.run(async () => {
        await send('/investigations/' + result.id + '/review', { reason }); setReason(''); onRefresh()
      }) }}>
      <Field label="人工复核意见"><input name="review" className="field" required maxLength={180}
        value={reason} onChange={e => setReason(e.target.value)} /></Field>
      <ErrorLine message={job.error} />
      <div><button className="btn btn-ghost" type="submit" disabled={job.busy}><GitPullRequest size={14} aria-hidden />追加意见</button></div>
    </form>}
  </section>
}
