import { useState } from 'react'
import { Link } from 'react-router-dom'
import { actionKey, change, kinds, periodText, send, short, stamp, useJob, useRemote, uses, type Data, type Result } from './api'
import { ErrorLine, Field, Table } from './common'
import type { Done } from './Inquiry'

function Pair({ onDone }: { onDone: Done }) {
  const { data, error } = useRemote<{ records: Data[] }>('/records?kind=observation&limit=250')
  const [a, setA] = useState(''), [b, setB] = useState(''), [mode, setMode] = useState('actual')
  const job = useJob()
  const choices = data?.records.filter(item => item.owned && !item.updated)
  const select = (label: string, name: string, value: string, onChange: (v: string) => void) => <Field label={label}>
    <select name={name} value={value} className="field" required onChange={e => onChange(e.target.value)}>
      <option value="">选择已封存观测</option>
      {choices?.map(x => <option key={x.id} value={x.id}>{periodText(x.period)} · {x.name} v{x.version} · {short(x.id)}</option>)}
    </select>
  </Field>
  return <form className="tg-stack" method="post" action="/api/tally/versions" aria-label="对照历史观测"
    onSubmit={e => { e.preventDefault(); void job.run(async () => {
      if (mode === 'actual') onDone(await send<Result>('/reanalyze', { key: actionKey(), request: { anchor: b, reference_id: a, options: {} } }))
      else onDone(await send<Result>('/versions', { key: actionKey(), request: { old: a, new: b, mode } }))
    }) }}>
    {select('参照观测（旧输入）', 'base', a, setA)}
    {select('本期观测（新输入）', 'target', b, setB)}
    <Field label="比较方式">
      <select name="mode" className="field" value={mode} onChange={e => setMode(e.target.value)}>
        <option value="actual">同一发布的实际变化</option>
        <option value="restate">新规则统一重述</option>
        <option value="ordered">三格顺序法</option>
        <option value="symmetric">四格对称法</option>
      </select>
    </Field>
    <p>只使用保留的原始输入。两套规则的事实范围、成员映射、单位和日历需要一致。</p>
    <ErrorLine message={error || job.error} />
    <div><button className="btn btn-primary" type="submit" disabled={job.busy || a === b}>核对并比较</button></div>
  </form>
}

export function History({ onDone, refresh }: { onDone: Done; refresh: number }) {
  const [tab, setTab] = useState('records')
  const [tick, reload] = useState(0)
  const job = useJob()
  const { data, error } = useRemote<{ records: Data[]; actions: Data[] }>(tab === 'pair' ? null : '/' + tab, refresh + tick)
  const states: Record<string, string> = { reserved: '已预留', dispatched: '执行中', committed: '已提交', failed: '未完成', unknown: '待核对', cancelled: '已取消', abandoned: '已核销' }
  return <section className="tg-panel tg-stack">
    <div className="tg-tabs" role="group" aria-label="历史类型">
      {Object.entries({ records: '历史结果', pair: '选择两份观测', actions: '动作账本' }).map(([k, name]) =>
        <button key={k} type="button" aria-pressed={tab === k} onClick={() => setTab(k)}>{name}</button>)}
    </div>
    <ErrorLine message={error} />
    {tab === 'pair' && <Pair onDone={onDone} />}
    <ErrorLine message={job.error} />
    {data?.actions?.filter(x => x.state === 'unknown' || (['dispatched', 'reserved'].includes(x.state) && Date.parse(x.expires_at) < Date.now()))
      .map(x => <form className="tg-line tg-note" key={x.id} method="post" action={'/api/tally/actions/' + x.id + '/settle'}
        onSubmit={e => {
          e.preventDefault()
          const reason = new FormData(e.currentTarget).get('reason')
          void job.run(async () => { await send('/actions/' + x.id + '/settle', { reason }); reload(i => i + 1) })
        }}>
        <Field label={'核对动作 ' + short(x.id) + ' 后登记依据'}><input className="field" required name="reason" maxLength={180} /></Field>
        <button className="btn btn-ghost" disabled={job.busy} type="submit">核销并停止原动作</button>
        <p>不补写成功结果，不重复派发。已派发但未确认的动作保留全部预留额度。</p>
      </form>)}
    {data?.records && (data.records.length ? <Table title="已封存的结果" headers={['指标', '业务期', '类型', '差额', '创建时间']}>
      {data.records.map(x => <tr key={x.id}><th scope="row">
        <Link className="tg-link" to={'/tally/records/' + x.id}>{x.name} · v{x.version}</Link>
        <small>{short(x.id)}{x.updated && ' · 有更正或撤回'}</small>
      </th><td>{periodText(x.period)}</td><td>{kinds[x.kind] ?? x.kind}</td>
        <td>{x.comparison ? change(x.comparison.value, x.comparison.unit) : '—'}</td><td>{stamp(x.created_at)}</td></tr>)}
    </Table> : <p>尚无可读取的原件。<Link className="tg-link" to="/tally">开始查询</Link></p>)}
    {data?.actions && <Table title="动作账本" headers={['动作', '用途', '已用 / 预留查询', '读取行数', '状态', '时间']}>
      {data.actions.map(x => <tr key={x.id}><th scope="row">{kinds[x.kind] ?? x.kind}<small>{short(x.id)}</small></th>
        <td>{uses[x.purpose]}</td><td>{x.consumed.queries ?? '—'} / {x.reserved.queries ?? '—'}</td>
        <td>{x.consumed.rows ?? '—'}</td><td>{x.result ?
          <Link className="tg-link" to={'/tally/records/' + x.result}>{states[x.state]}</Link> : states[x.state]}<small>{x.failure.message}</small></td>
        <td>{stamp(x.created_at)}</td></tr>)}
    </Table>}
  </section>
}
