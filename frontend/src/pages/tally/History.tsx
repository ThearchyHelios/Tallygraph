import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Archive, BookOpenCheck, CircleHelp, GitCompareArrows, History as HistoryIcon, SearchX } from 'lucide-react'
import {
  actionKey, change, investigationEdition, kinds, periodText, send, short, stamp, useJob, useRemote,
  uses, type Data, type Result,
} from './api'
import { ErrorLine, Field, Table } from './common'
import { EmptyState, FilterBar, KpiCard, KpiStrip, SectionCard, StatusPill, type PillTone } from './ui/primitives'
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
  return <form className="tg-stack tg-ops-item" method="post" action="/api/tally/versions" aria-label="对照历史观测"
    onSubmit={e => { e.preventDefault(); void job.run(async () => {
      if (mode === 'actual') onDone(await send<Result>('/reanalyze', { key: actionKey(), request: { anchor: b, reference_id: a, options: {} } }))
      else onDone(await send<Result>('/versions', { key: actionKey(), request: { old: a, new: b, mode } }))
    }) }}>
    <h3><GitCompareArrows size={16} aria-hidden /> 选择两份观测</h3>
    <div className="tg-dates">
      {select('参照观测（旧输入）', 'base', a, setA)}
      {select('本期观测（新输入）', 'target', b, setB)}
    </div>
    <Field label="比较方式">
      <select name="mode" className="field" value={mode} onChange={e => setMode(e.target.value)}>
        <option value="actual">同一发布的实际变化</option>
        <option value="restate">新规则统一重述</option>
        <option value="ordered">三格顺序法</option>
        <option value="symmetric">四格对称法</option>
      </select>
    </Field>
    {choices && choices.length < 2 && <p className="tg-warn">尚无两份可供比较的已封存观测。</p>}
    {a && a === b && <p className="tg-warn">请选择两份不同的观测。</p>}
    <ErrorLine message={error || job.error} />
    <div className="tg-action-bar tg-ops-footer">
      <p>只使用保留的原始输入。两套规则的事实范围、成员映射、单位和日历需要一致。</p>
      <button className="btn btn-primary" type="submit" disabled={job.busy || !a || !b || a === b}>核对并比较</button>
    </div>
  </form>
}

const types = [
  { id: 'all', label: '全部' }, { id: 'analysis', label: '分析' }, { id: 'investigation_v4', label: '多轮调查' },
  { id: 'version', label: '跨版对照' }, { id: 'report', label: '报告' },
]
const stateLabels: Record<string, string> = {
  reserved: '已预留', dispatched: '执行中', committed: '已提交', failed: '未完成', unknown: '待核对',
  cancelled: '已取消', abandoned: '已核销',
}
const stateTones: Record<string, PillTone> = {
  committed: 'good', dispatched: 'accent', failed: 'danger', unknown: 'caution',
}
const recordKind = (row: Data) => row.edition === investigationEdition ? 'investigation_v4' : row.kind
const needsReview = (row: Data) => row.state === 'unknown'
  || (['dispatched', 'reserved'].includes(row.state) && Date.parse(row.expires_at) < Date.now())

function ActionStatus({ row }: { row: Data }) {
  const pending = needsReview(row)
  const badge = <StatusPill tone={pending ? 'caution' : stateTones[row.state]}>
    {stateLabels[row.state] ?? row.state}{pending && row.state !== 'unknown' && ' · 待核对'}
  </StatusPill>
  return row.result ? <Link className="tg-link" to={'/tally/records/' + row.result}>{badge}</Link> : badge
}

type Counts = { refresh: number; records?: number; actions?: number; pending?: number }

export function History({ onDone, refresh }: { onDone: Done; refresh: number }) {
  const [tab, setTab] = useState('records')
  const [tick, reload] = useState(0)
  const [query, search] = useState('')
  const [type, select] = useState('all')
  const [previous, remember] = useState<Counts>({ refresh })
  const job = useJob()
  const { data, error } = useRemote<{ records?: Data[]; actions?: Data[] }>(tab === 'pair' ? null : '/' + tab, refresh + tick)
  const pending = data?.actions?.filter(needsReview)
  // Each tab has its own endpoint. Keep only counts from other tabs until the next refresh.
  const counts: Counts = {
    ...(previous.refresh === refresh ? previous : { refresh }),
    ...(tab === 'records' && { records: data?.records?.length }),
    ...(tab === 'actions' && { actions: data?.actions?.length, pending: pending?.length }),
  }
  const term = query.trim().toLowerCase()
  const rows = data?.records?.filter(row => {
    const kind = recordKind(row)
    return (type === 'all' || kind === type || (type === 'analysis' && kind === 'analysis_v2'))
      && (row.name.toLowerCase().includes(term) || row.id.toLowerCase().includes(term))
  })
  return <SectionCard className="tg-ops" title="历史与复核" icon={<HistoryIcon size={18} aria-hidden />}
    subtitle="统计当前列表中的记录。打开「动作账本」后显示动作记录数和待核对动作数。">
    <KpiStrip label="历史与动作概览">
      <KpiCard label="已封存记录数" value={counts.records ?? '—'} icon={<Archive size={15} aria-hidden />} tone="accent" />
      <KpiCard label="动作记录数" value={counts.actions ?? '—'} icon={<BookOpenCheck size={15} aria-hidden />} />
      <KpiCard label="待核对动作数" value={counts.pending ?? '—'} icon={<CircleHelp size={15} aria-hidden />}
        tone={counts.pending ? 'warn' : 'neutral'} />
    </KpiStrip>
    <div className="tg-segmented tg-ops-tabs" role="group" aria-label="历史类型">
      {Object.entries({ records: '历史结果', pair: '选择两份观测', actions: '动作账本' }).map(([k, name]) =>
        <button key={k} type="button" aria-pressed={tab === k}
          onClick={() => { remember(counts); setTab(k) }}>{name}</button>)}
    </div>
    <ErrorLine message={error || job.error} />
    {!data && !error && tab !== 'pair' && <p role="status">正在读取记录…</p>}
    {tab === 'pair' && <Pair onDone={onDone} />}
    {data?.records && rows && <>
      <FilterBar query={query} onQuery={search} placeholder="搜索指标名称或记录 ID" options={types}
        active={type} onSelect={select} countText={rows.length + ' / ' + data.records.length + ' 条'} />
      {rows.length ? <Table title="已封存的结果" headers={['指标', '业务期', '类型', '差额', '创建时间']}>
        {rows.map(x => <tr key={x.id}><th scope="row">
          <Link className="tg-link" to={'/tally/records/' + x.id}>{x.name} · v{x.version}</Link>
          <small>{short(x.id)} {x.updated && <StatusPill tone="caution">有更正或撤回</StatusPill>}</small>
        </th><td>{periodText(x.period)}</td><td><StatusPill>{kinds[recordKind(x)] ?? x.kind}</StatusPill></td>
          <td>{x.comparison ? change(x.comparison.value, x.comparison.unit) : '—'}</td><td>{stamp(x.created_at)}</td></tr>)}
      </Table> : data.records.length ? <EmptyState icon={<SearchX size={20} />} title="没有匹配的历史结果"
        action={<button type="button" className="btn btn-xs" onClick={() => { search(''); select('all') }}>清除筛选</button>} />
        : <EmptyState icon={<Archive size={20} />} title="尚无可读取的原件"
          action={<Link className="tg-link" to="/tally">开始查询</Link>} />}
    </>}
    {pending?.map(x => <form className="tg-ops-notice" data-tone="caution" key={x.id}
      method="post" action={'/api/tally/actions/' + x.id + '/settle'}
      onSubmit={e => {
        e.preventDefault()
        const reason = new FormData(e.currentTarget).get('reason')
        void job.run(async () => { await send('/actions/' + x.id + '/settle', { reason }); reload(i => i + 1) })
      }}>
      <div className="tg-line tg-ops-controls">
        <Field label={'核对动作 ' + short(x.id) + ' 后登记依据'}><input className="field" required name="reason" maxLength={180} /></Field>
        <button className="btn" disabled={job.busy} type="submit">核销并停止原动作</button>
      </div>
      <p>不补写成功结果，不重复派发。已派发但未确认的动作保留全部预留额度。</p>
    </form>)}
    {data?.actions && (data.actions.length ? <Table title="动作账本" headers={['动作', '用途', '已用 / 预留查询', '读取行数', '状态', '时间']}>
      {data.actions.map(x => <tr key={x.id}><th scope="row">{kinds[x.kind] ?? x.kind}<small>{short(x.id)}</small></th>
        <td>{uses[x.purpose] ?? x.purpose}</td><td>{x.consumed?.queries ?? '—'} / {x.reserved?.queries ?? '—'}</td>
        <td>{x.consumed?.rows ?? '—'}</td><td><ActionStatus row={x} />
          {x.failure?.message && <small>{x.failure.message}</small>}</td>
        <td>{stamp(x.created_at)}</td></tr>)}
    </Table> : <EmptyState icon={<BookOpenCheck size={20} />} title="暂无动作记录" />)}
  </SectionCard>
}
