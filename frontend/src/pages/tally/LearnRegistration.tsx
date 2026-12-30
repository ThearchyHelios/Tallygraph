import { useState } from 'react'
import { AlertTriangle, CheckCircle2, ClipboardCheck, FileCheck2, ShieldCheck } from 'lucide-react'
import { StatusPill } from './ui/primitives'
import type { TallyBatchSelection, TallyPacketRequest, TallyReviewPacket, TallyRosterBinding, TallyRosterSelection } from '@agentlab/sdk'
import { Instant, TrustBadge } from './Temporal'
import { send, useJob, type Data, type Period } from './api'
import { ErrorLine, Field, Table, screenDisclosure } from './common'
import {
  controlTables, factsOf, packetCommand, selectionRequest, type Option, type Registration, type Signature,
} from './LearnSelection'

type Submit = (body: Data) => void
const status = { open: '待登记', confirmed: '已登记', withdrawn: '已撤回', deferred: '已暂缓' }
const kinds = { withdraw: '撤回登记', restore: '恢复登记' }

function contribution(value: unknown) {
  if (!value || typeof value !== 'object') return '未计入'
  return Object.values(value).map(v => v == null ? '未计入' : String(v)).join(' / ') || '未计入'
}

function Bindings({ controls }: { controls: Record<string, TallyRosterBinding> }) {
  return <div className="tg-stack tg-gov-bindings">
    <h3>各事实核对依据</h3>
    <Table title="各事实核对依据" headers={['事实', '保障', '核对依据', '快照', '实收条数']}>
      {Object.entries(controls).map(([id, b]) => <tr key={id}>
        <th scope="row">{id}</th><td><TrustBadge label={b.mode} /></td><td>{b.table}</td>
        <td>{b.snapshot_id ? <code>{b.snapshot_id}</code> : '按日核对'}</td><td>{b.row_count.toLocaleString()}</td>
      </tr>)}
    </Table>
  </div>
}

function Contrast({ contrast: c }: { contrast: TallyReviewPacket['contrasts'][number] }) {
  return <article className="tg-gov-card tg-stack">
    <div className="tg-gov-heading">
      <h4>{c.summary}</h4>
      <StatusPill tone={c.affected_row_count ? 'caution' : 'neutral'}>
        {c.affected_row_count.toLocaleString()} 条受影响
      </StatusPill>
    </div>
    <dl className="tg-gov-values">
      {Object.entries(c.variant_values).map(([name, value]) =>
        <div key={name}><dt>{name}</dt><dd><bdi>{value}</bdi></dd></div>)}
    </dl>
    {!!c.sample_witnesses.length && <Table title="代表性明细" headers={['业务日', '业务键', '所选贡献', '对照贡献']}>
      {c.sample_witnesses.map((w, i) => <tr key={i}>
        <th scope="row">{String(w.day)}</th><td>{Array.isArray(w.key) ? w.key.join(' · ') : '—'}</td>
        <td>{contribution(w.selected)}</td><td>{w.alternative ? contribution(w.alternative) : '—'}</td>
      </tr>)}
    </Table>}
  </article>
}

const exceptionKinds = {
  conflict: '冲突', unmapped_constraint: '未映射约束', reextract_diff: '重新提取差异', domain_anomaly: '取值异常',
}

export function Review({ item, packet, submit }: { item: Data; packet: TallyReviewPacket; submit: Submit }) {
  const [input, set] = useState<Signature>({ dispositions: {}, independent: false, semantics: false, authority: false })
  const binding = packet.recommended_roster
  const l3 = packet.achieved_assurance === 'L3' ||
    Object.values(packet.fact_controls ?? {}).some(b => b.mode === 'L3_roster_snapshot')
  const command = packetCommand(item, packet, input)
  const resolved = packet.exceptions.filter(ex => input.dispositions[ex.item_id]).length
  const conflicts = packet.rule_conflicts ?? []
  return <section className="tg-stack tg-gov-packet" aria-label="登记审核包">
    <div className="tg-gov-banner" data-tone="accent" aria-live="polite">
      <div className="tg-gov-heading">
        <h3><ClipboardCheck size={17} aria-hidden /> 登记审核包 · 解释 {packet.selected_variant_index + 1}</h3>
        <TrustBadge label={packet.achieved_assurance} />
      </div>
      <strong className="tg-gov-definition"><bdi>{packet.rendered_definition}</bdi></strong>
      <dl className="tg-grid-list">
        <dt>适用范围</dt><dd><bdi>{packet.rendered_population}</bdi></dd>
        <dt>登记期间</dt><dd>{packet.period.start} 至 {packet.period.end}（不含截止日）</dd>
        {packet.as_of && <><dt>知识时点</dt><dd>{packet.as_of}</dd></>}
        {binding && !packet.fact_controls && <><dt>核对依据</dt>
          <dd>{binding.table} · 应报 {binding.row_count.toLocaleString()} 条
            {binding.snapshot_id && <> · 快照 <code>{binding.snapshot_id}</code></>}
          </dd></>}
      </dl>
    </div>
    {packet.fact_controls && Object.keys(packet.fact_controls).length > 0 && <Bindings controls={packet.fact_controls} />}
    {!!conflicts.length && <div className="tg-gov-banner" data-tone="danger" role="alert">
      <h3><AlertTriangle size={16} aria-hidden /> 规则冲突 · 请调整规则后重新核对</h3>
      {conflicts.map(c => <div key={c.overlapping_domain_digest + c.left_layer_id + c.right_layer_id} className="tg-gov-card">
        <div className="tg-line">
          <strong>{c.left_layer_id} 与 {c.right_layer_id} · {c.target_scope}</strong>
          <StatusPill tone="danger">{c.proof_status === 'counterexample_proved' ? '已找到反例' : '无法证明一致'}</StatusPill>
        </div>
        {c.overlap_window && <p>重叠期间　{c.overlap_window.start} 至 {c.overlap_window.end}（不含截止日）</p>}
        <p>{c.witness_description}</p>
        {c.typed_witness && (() => {
          const { value: safe, masked } = screenDisclosure(c.typed_witness)
          return <code>{JSON.stringify(safe)}{masked ? '（已隐去受限字段）' : ''}</code>
        })()}
      </div>)}
    </div>}
    {!!packet.contrasts.length && <>
      <h3>解释对照与影响</h3>
      <div className="tg-gov-grid">
        {packet.contrasts.map(c => <Contrast key={c.contrast_id} contrast={c} />)}
      </div>
    </>}
    {!conflicts.length && <>
      <div className="tg-gov-heading">
        <h3>{packet.exceptions.length ? '请处理以下 ' + packet.exceptions.length + ' 项例外' : '没有待处理的例外'}</h3>
        {!!packet.exceptions.length && <StatusPill tone={resolved === packet.exceptions.length ? 'good' : 'caution'}>
          已处理 {resolved} / {packet.exceptions.length}
        </StatusPill>}
      </div>
      {!!packet.exceptions.length && <div className="tg-gov-grid">
        {packet.exceptions.map((ex, i) => <article key={ex.item_id} className="tg-gov-card tg-stack tg-gov-exception">
          <div className="tg-gov-heading">
            <h4>例外 {i + 1} · {exceptionKinds[ex.kind] ?? '待核对'}</h4>
            {input.dispositions[ex.item_id] ? <StatusPill tone="good" icon={<CheckCircle2 size={13} aria-hidden />}>已处理</StatusPill>
              : <StatusPill tone="caution">待判断</StatusPill>}
          </div>
          <p>{ex.summary}</p>
          <blockquote className="tg-gov-quote"><small>原文依据</small><bdi>{ex.source_span}</bdi></blockquote>
          <Field label="本项处理"><select className="field" value={input.dispositions[ex.item_id] || ''}
            onChange={e => set({ ...input, semantics: false, authority: false,
              dispositions: { ...input.dispositions, [ex.item_id]: e.target.value as 'apply' | 'exclude' } })}>
            <option value="">待判断</option><option value="apply">采用所选解释</option>
            <option value="exclude">排除在本次范围外</option>
          </select></Field>
        </article>)}
      </div>}
      <fieldset className="tg-gov-checklist tg-stack">
        <legend><ShieldCheck size={16} aria-hidden /> 登记前确认</legend>
        {l3 && <label className="tg-pick"><input type="checkbox" checked={input.independent}
          onChange={e => set({ ...input, independent: e.target.checked })} />我已核实清单与明细来源独立，属于同一批次。</label>}
        <label className="tg-pick"><input type="checkbox" checked={input.semantics}
          onChange={e => set({ ...input, semantics: e.target.checked })} />我确认上述业务定义、适用范围及例外处理。</label>
        <label className="tg-pick"><input type="checkbox" checked={input.authority}
          onChange={e => set({ ...input, authority: e.target.checked })} />我有权为这一期间登记所选解释和核对依据。</label>
      </fieldset>
      <div className="tg-line">
        <button type="button" className="btn btn-primary" disabled={!command} onClick={() => command && submit(command)}>
          <FileCheck2 size={15} aria-hidden />登记并重新试算
        </button>
        <span>通过本次试算后方可送审。</span>
      </div>
    </>}
  </section>
}

function Preview({ item, view, option, submit }: { item: Data; view: Registration; option: Option; submit: Submit }) {
  const job = useJob()
  const [packet, show] = useState<TallyReviewPacket>()
  const [period, setPeriod] = useState<Period>(view.period ?? item.trial?.feedback?.period ?? { start: '', end: '' })
  const [at, setAt] = useState('')
  const [proofs, setProofs] = useState<Record<string, string>>({})
  const [mappings, setMappings] = useState<Record<string, { level?: 'L2' | 'L3'; table?: string; fields?: Record<string, string> }>>({})
  const facts = factsOf(option)
  const extended = !!option.execution.semantic_projection
  const needsTime = option.execution.relations?.some((r: Data) => r.temporal_mode === 'as_of' || r.temporal_anchor === 'as_of_date')
  const controls = facts.map(({ id, fact }, index) => {
    const suggested = !index && option.execution.roster
    const keys: string[] = fact.keys
    const mapping = mappings[id] || {}
    const level = mapping.level ?? (suggested || view.enterprise_floor === 'L3' ? 'L3' : 'L2')
    const tables = controlTables(item, option, level, fact.table)
    const table = mapping.table || (tables.includes(suggested?.table) ? suggested.table : tables[0])
    const columns: string[] = item.tables[table]?.column_order || []
    const value = (key: string, hint: string) => mapping.fields?.[key] ?? (columns.includes(hint) ? hint : '')
    const useSuggestion = level === 'L3' && suggested && table === suggested.table
    const day = value('day', useSuggestion ? suggested.day : fact.day)
    const joinKeys = keys.map((key, i) => value(String(i), useSuggestion ? suggested.keys[i] : key))
    const count = value('count', '')
    const fields = [day, ...(level === 'L3' ? joinKeys : [count])]
    const effective = fact.revision_mode === 'effective_view'
    const valid = table && fields.every(Boolean) && new Set(fields).size === fields.length && (!effective || proofs[id]?.trim())
    const selection: TallyBatchSelection | TallyRosterSelection = level === 'L2' ? { table, day, count } :
      { table, day, keys: joinKeys, date_kind: useSuggestion ? suggested.date_kind : 'business_date' }
    const update = (next: typeof mapping) => setMappings({ ...mappings, [id]: next })
    const column = (label: string, key: string, current: string) =>
      <Field label={label} key={key}><select className="field" value={current}
        onChange={e => update({ ...mapping, fields: { ...mapping.fields, [key]: e.target.value } })}>
        <option value="">请选择列</option>{columns.map(c => <option key={c} value={c}>
          {item.tables[table].labels?.[c]?.display_name || c}</option>)}
      </select></Field>
    const panel = <div key={id} className="tg-stack tg-gov-card">
      {extended && <h4>事实 {id} · {item.tables[fact.table]?.name}</h4>}
      {effective && <Field label="上游生效视图闭合依据"><input className="field" value={proofs[id] || ''}
        onChange={e => setProofs({ ...proofs, [id]: e.target.value })} /></Field>}
      <div className="tg-dates">
        <Field label="核对方式"><select className="field" value={level}
          onChange={e => update({ level: e.target.value as 'L2' | 'L3' })}>
          <option value="L3">L3 · 独立清单快照</option>
          {view.enterprise_floor !== 'L3' && <option value="L2">L2 · 每日批次总数</option>}
        </select></Field>
        {!!tables.length && <Field label={level === 'L3' ? '已授权的固定快照' : '已授权的控制表'}>
          <select className="field" value={table} onChange={e => update({ level, table: e.target.value })}>
            {tables.map(k => <option key={k} value={k}>
              {item.tables[k].name} · {item.tables[k].table} {item.tables[k].snapshot_id?.slice(0, 8)}
            </option>)}
          </select></Field>}
      </div>
      {table ? <div className="tg-dates">
        {column('业务日', 'day', day)}
        {level === 'L2' ? column('当日应报总数', 'count', count) :
          keys.map((_, i) => column('第 ' + (i + 1) + ' 个业务键', String(i), joinKeys[i]))}
      </div> : <p role="status">当前任务没有符合条件的表。请在新任务中同时选择明细和核对依据。</p>}
      <p>{level === 'L2' ? '每天都须有控制记录，休息日请提供零值。' : '按日期和业务键核对。仅清单覆盖期内、清单和明细均无记录的日期可为空。'}</p>
    </div>
    return { id, selection, valid, panel }
  })
  const ready = controls.every(c => c.valid) && period.start && period.end && period.start < period.end && (!needsTime || at)
  const preview = () => job.run(async () => {
    show(undefined)
    const primary = controls[0]?.selection
    const body: TallyPacketRequest = {
      revision: item.revision, variant_index: option.index, period, allow_empty_days: true,
      ...(at && { as_of: new Date(at).toISOString() }),
      ...(extended ? { fact_controls: Object.fromEntries(controls.map(c => [c.id, c.selection])), effective_view_proofs: proofs }
        : 'count' in primary ? { batch: primary } : { roster: primary }),
    }
    show(await send<TallyReviewPacket>('/learning/' + encodeURIComponent(item.id) + '/review-packet', body))
  })
  return <>
    <fieldset className="tg-stack" disabled={job.busy} onChange={() => { show(undefined); job.clear() }}>
      <legend>登记期间与核对依据</legend>
      {option.execution.composite && <p>引用项按固定发布版本核验，保障等级取所有输入的最低等级。</p>}
      <div className="tg-dates">
        <Field label="起日（含）"><input className="field" type="date" value={period.start}
          onChange={e => setPeriod({ ...period, start: e.target.value })} /></Field>
        <Field label="截止日（不含）"><input className="field" type="date" value={period.end}
          onChange={e => setPeriod({ ...period, end: e.target.value })} /></Field>
      </div>
      {extended && (needsTime || facts.every(f => f.fact.known_at_col)) &&
        <Instant label={needsTime ? '知识时点（必填）' : '知识时点（选填）'} value={at} onChange={setAt} required={needsTime} />}
      {controls.map(c => c.panel)}
      <div className="tg-line"><button type="button" className="btn btn-primary" disabled={!ready}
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
  return <fieldset disabled={blocked} className="tg-section-card tg-gov-registration">
    <legend><ClipboardCheck size={16} aria-hidden /> 本任务登记 · <StatusPill
      tone={view.status === 'confirmed' ? 'good' : view.status === 'open' ? 'accent' : 'caution'}>{status[view.status]}</StatusPill></legend>
    {view.period && <p>{view.period.start} 至 {view.period.end}（不含截止日） · {item.trust_label}</p>}
    {view.as_of && <p>已登记知识时点　{view.as_of}</p>}
    {view.fact_controls && Object.keys(view.fact_controls).length > 0 && <Bindings controls={view.fact_controls} />}
    {view.re_review_required ? <p className="tg-gov-banner" data-tone="caution" role="alert">试算发现新的差异。请重新查看影响与例外并登记，再按登记期间试算。</p> :
      view.lifecycle === 'pending_trial' && <p className="tg-gov-banner" data-tone="accent" role="status">等待按登记期间重新试算，暂不能送审。</p>}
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
        return pending === action ? <div key={action} className="tg-gov-banner" data-tone="caution">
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
