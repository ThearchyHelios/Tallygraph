import { useState } from 'react'
import type { TallyPacketRequest, TallyReviewPacket } from '@agentlab/sdk'
import { send, useJob, type Data, type Period } from './api'
import { ErrorLine, Field, Table } from './common'
import {
  controlTables, packetCommand, selectionRequest, type Option, type Registration, type Signature,
} from './LearnSelection'

type Submit = (body: Data) => void
const status = { open: '待登记', confirmed: '已登记', withdrawn: '已撤回', deferred: '已暂缓' }
const kinds = { withdraw: '撤回登记', restore: '恢复登记' }

function contribution(value: unknown) {
  if (!value || typeof value !== 'object') return '未计入'
  return Object.values(value).map(v => v == null ? '未计入' : String(v)).join(' / ') || '未计入'
}

function Review({ item, packet, submit }: { item: Data; packet: TallyReviewPacket; submit: Submit }) {
  const [input, set] = useState<Signature>({ dispositions: {}, independent: false, semantics: false, authority: false })
  const binding = packet.recommended_roster
  const l3 = packet.achieved_assurance === 'L3'
  const command = packetCommand(item, packet, input)
  return <section className="tg-stack" aria-label="登记审核包">
    <div className="tg-note tg-stack" aria-live="polite">
      <h3>解释 {packet.selected_variant_index + 1} · {packet.rendered_definition}</h3>
      <p>适用范围　{packet.rendered_population}</p>
      <p>{packet.period.start} 至 {packet.period.end}（不含截止日） · {l3 ? 'L3 独立清单逐键核对' : 'L2 仅核对每日总数，未核实每个对象'}</p>
      {binding && <p>依据　{binding.table} · 应报 {binding.row_count.toLocaleString()} 条
        {binding.snapshot_id && <> · 快照 <code>{binding.snapshot_id}</code></>}</p>}
    </div>
    {packet.contrasts.map(c => <div className="tg-stack" key={c.contrast_id}>
      <h4>{c.summary} · {c.affected_row_count.toLocaleString()} 条受影响</h4>
      <div className="tg-line">{Object.entries(c.variant_values).map(([name, value]) =>
        <span key={name}>{name}　<b>{value}</b></span>)}</div>
      {!!c.sample_witnesses.length && <Table title="代表性明细" headers={['业务日', '业务键', '所选贡献', '对照贡献']}>
        {c.sample_witnesses.map((w, i) => <tr key={i}>
          <th scope="row">{String(w.day)}</th><td>{Array.isArray(w.key) ? w.key.join(' · ') : '—'}</td>
          <td>{contribution(w.selected)}</td><td>{w.alternative ? contribution(w.alternative) : '—'}</td>
        </tr>)}
      </Table>}
    </div>)}
    <h4>{packet.exceptions.length ? '请处理以下 ' + packet.exceptions.length + ' 项例外' : '没有待处理的例外'}</h4>
    {packet.exceptions.map(ex => <div key={ex.item_id} className="tg-path tg-stack">
      <p>{ex.summary}</p><blockquote>{ex.source_span}</blockquote>
      <Field label="本项处理"><select className="field" value={input.dispositions[ex.item_id] || ''}
        onChange={e => set({ ...input, semantics: false, authority: false,
          dispositions: { ...input.dispositions, [ex.item_id]: e.target.value as 'apply' | 'exclude' } })}>
        <option value="">待判断</option><option value="apply">采用所选解释</option>
        <option value="exclude">排除在本次范围外</option>
      </select></Field>
    </div>)}
    {l3 && <label className="tg-pick"><input type="checkbox" checked={input.independent}
      onChange={e => set({ ...input, independent: e.target.checked })} />我已核实清单与明细来源独立，属于同一批次。</label>}
    <label className="tg-pick"><input type="checkbox" checked={input.semantics}
      onChange={e => set({ ...input, semantics: e.target.checked })} />我确认上述业务定义、适用范围及例外处理。</label>
    <label className="tg-pick"><input type="checkbox" checked={input.authority}
      onChange={e => set({ ...input, authority: e.target.checked })} />我有权为这一期间登记所选解释和核对依据。</label>
    <div className="tg-line"><button type="button" className="btn btn-primary" disabled={!command}
      onClick={() => command && submit(command)}>登记并重新试算</button>
      <span>通过本次试算后方可送审。</span></div>
  </section>
}

function Preview({ item, view, option, submit }: { item: Data; view: Registration; option: Option; submit: Submit }) {
  const job = useJob()
  const [packet, show] = useState<TallyReviewPacket>()
  const [period, setPeriod] = useState<Period>(view.period ?? item.trial?.feedback?.period ?? { start: '', end: '' })
  const suggested = option.execution.roster
  const keys: string[] = option.execution.fact.keys
  const [level, setLevel] = useState<'L2' | 'L3'>(suggested || view.enterprise_floor === 'L3' ? 'L3' : 'L2')
  const tables = controlTables(item, option, level)
  const [picked, choose] = useState('')
  const table = picked || (tables.includes(suggested?.table) ? suggested.table : tables[0])
  const columns: string[] = item.tables[table]?.column_order || []
  const [mapping, setMapping] = useState<Record<string, string>>({})
  const value = (id: string, hint: string) => mapping[id] ?? (columns.includes(hint) ? hint : '')
  const suggestedTable = level === 'L3' && table === suggested?.table
  const day = value('day', suggestedTable ? suggested.day : option.execution.fact.day)
  const joinKeys = keys.map((key, i) => value(String(i), suggestedTable ? suggested.keys[i] : key))
  const count = value('count', '')
  const fields = [day, ...(level === 'L3' ? joinKeys : [count])]
  const ready = table && fields.every(Boolean) && new Set(fields).size === fields.length &&
    period.start && period.end && period.start < period.end
  const column = (label: string, id: string, current: string) =>
    <Field label={label} key={id}><select className="field" value={current}
      onChange={e => setMapping({ ...mapping, [id]: e.target.value })}>
      <option value="">请选择列</option>{columns.map(c => <option key={c} value={c}>
        {item.tables[table].labels?.[c]?.display_name || c}</option>)}
    </select></Field>
  const preview = () => job.run(async () => {
    show(undefined)
    const body: TallyPacketRequest = {
      revision: item.revision, variant_index: option.index, period, allow_empty_days: true,
      ...(level === 'L2' ? { batch: { table, day, count } } :
        { roster: { table, day, keys: joinKeys, date_kind: suggestedTable ? suggested.date_kind : 'business_date' } }),
    }
    show(await send<TallyReviewPacket>('/learning/' + encodeURIComponent(item.id) + '/review-packet', body))
  })
  return <>
    <fieldset className="tg-stack" disabled={job.busy} onChange={() => { show(undefined); job.clear() }}>
      <legend>登记期间与核对依据</legend>
      <div className="tg-dates">
        <Field label="起日（含）"><input className="field" type="date" value={period.start}
          onChange={e => setPeriod({ ...period, start: e.target.value })} /></Field>
        <Field label="截止日（不含）"><input className="field" type="date" value={period.end}
          onChange={e => setPeriod({ ...period, end: e.target.value })} /></Field>
      </div>
      <div className="tg-line">
        <Field label="核对方式"><select className="field" value={level}
          onChange={e => { setLevel(e.target.value as 'L2' | 'L3'); choose(''); setMapping({}) }}>
          <option value="L3">L3 · 独立清单快照</option>
          {view.enterprise_floor !== 'L3' && <option value="L2">L2 · 每日批次总数</option>}
        </select></Field>
        {!!tables.length && <Field label={level === 'L3' ? '已授权的固定快照' : '已授权的控制表'}>
          <select className="field" value={table} onChange={e => { choose(e.target.value); setMapping({}) }}>
            {tables.map(k => <option key={k} value={k}>
              {item.tables[k].name} · {item.tables[k].table} {item.tables[k].snapshot_id?.slice(0, 8)}
            </option>)}
          </select></Field>}
      </div>
      {table ? <div className="tg-line">
        {column('业务日', 'day', day)}
        {level === 'L2' ? column('当日应报总数', 'count', count) :
          keys.map((_, i) => column('第 ' + (i + 1) + ' 个业务键', String(i), joinKeys[i]))}
      </div> : <p role="status">当前任务没有符合条件的表。请在新任务中同时选择明细和核对依据。</p>}
      <p>{level === 'L2' ? '每天都须有控制记录，休息日请提供零值。' : '按日期和业务键核对。仅清单覆盖期内、清单和明细均无记录的日期可为空。'}</p>
      <div className="tg-line"><button type="button" className="btn" disabled={!ready}
        onClick={preview}>{job.busy ? '正在核对…' : '查看影响与例外'}</button><ErrorLine message={job.error} /></div>
    </fieldset>
    {packet && <Review key={packet.packet_id} item={item} packet={packet} submit={submit} />}
  </>
}

export function LearnRegistration({ item, view, blocked, submit }: {
  item: Data; view: Registration; blocked: boolean; submit: Submit
}) {
  const [id, choose] = useState(view.confirmed_option || view.options[0]?.id)
  const [pending, setPending] = useState<'withdraw' | 'restore'>()
  const { receipt } = view
  const option = view.options.find(o => o.id === id)
  const defer = selectionRequest(item, 'defer')
  return <fieldset disabled={blocked} className="tg-panel tg-stack">
    <legend>本任务登记 · {status[view.status]}</legend>
    {view.period && <p>{view.period.start} 至 {view.period.end}（不含截止日） · {item.trust_label}</p>}
    {view.re_review_required ? <p role="alert">试算发现新的差异。请重新查看影响与例外并登记，再按登记期间试算。</p> :
      view.lifecycle === 'pending_trial' && <p role="status">等待按登记期间重新试算，暂不能送审。</p>}
    {view.actions.includes('register') && <details className="tg-details" open={view.re_review_required || view.status !== 'confirmed'}>
      <summary>{view.status === 'confirmed' ? '改选并替代当前登记' : '核对业务定义'}</summary>
      <div className="tg-stack">
        <Field label="选择候选解释"><select className="field" value={id} onChange={e => choose(e.target.value)}>
          {view.options.map(o => <option key={o.id} value={o.id}>解释 {o.index + 1} · {o.label}</option>)}
        </select></Field>
        {option && <Preview key={option.id} item={item} option={option} view={view} submit={submit} />}
      </div>
    </details>}
    <div className="tg-line">
      {(['withdraw', 'restore'] as const).map(action => {
        const request = selectionRequest(item, action)
        if (!request) return null
        const label = kinds[action]
        return pending === action ? <div key={action} className="tg-note tg-stack">
          <p>{action === 'withdraw' ? '撤回后，原登记和试算不再用于送审。' : '恢复将重新核权，仍需重新试算。'}
            目标登记 <code>{receipt?.registration_id}</code></p>
          <div className="tg-line">
            <button type="button" className="btn btn-primary" onClick={() => submit(request)}>确认{label}</button>
            <button type="button" className="btn" onClick={() => setPending(undefined)}>取消</button>
          </div>
        </div> : <button key={action} type="button" className="btn"
          onClick={() => setPending(action)}>{label}</button>
      })}
      {defer && <button type="button" className="btn" onClick={() => submit(defer)}>暂缓决定</button>}
    </div>
  </fieldset>
}
