import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ClipboardCheck, FileSearch, GitPullRequest } from 'lucide-react'
import { actionKey, assessments, change, fmt, send, short, stamp, useJob, useRemote,
  type Data, type Release, type Result } from './api'
import { ErrorLine, Field, Raw, Table } from './common'
import { EmptyState, KpiCard, KpiStrip, SectionCard, StatusPill, type PillTone } from './ui/primitives'

export type Done = (row: Result) => void
const tones: Record<string, PillTone> = { supported: 'good', contradicted: 'danger', conflict: 'caution' }
const signals: Record<string, string> = { share: '权重变化', within: '原分组的组内项合计', net: '全局净贡献' }
const causes: Record<string, string> = { data: '数据范围', definition: '度量规则', operations: '经营活动', environment: '外部环境' }
const stops: Record<string, string> = { review_conflict: '存在冲突，请核查权威版本',
  missing_prerequisite: '尚缺必要前提', awaiting_coverage: '等待来源覆盖或迟报期结束',
  no_discriminating_record: '没有能区分假设的材料', approved_checks_complete: '已完成获准检查' }

function Action({ base, onDone, children, disabled = false }: {
  base: Data; onDone: Done; children?: ReactNode; disabled?: boolean
}) {
  const [knownAt, setKnownAt] = useState(() => new Date().toISOString())
  const [budget, setBudget] = useState<number>(base.query_budget ?? 3)
  const [rows, setRows] = useState<number>(base.row_budget ?? 30000)
  const [prepared, setPrepared] = useState<{ plan: Data; key: string; intent: string }>()
  const job = useJob()
  const request = { ...base, known_at: knownAt, query_budget: budget, row_budget: rows }
  const intent = JSON.stringify(request)
  const plan = prepared?.intent === intent ? prepared.plan : undefined
  const run = () => job.run(async () => {
    if (plan && prepared) {
      onDone(await send<Result>('/investigations', { request, plan_id: plan.plan_id, key: prepared.key }))
    } else {
      const preview = await send<Data>('/investigations/plan', request)
      setPrepared({ plan: preview, key: actionKey(), intent })
    }
  })
  return <form className="tg-stack" aria-label="业务调查" method="post" action="/api/tally/investigations"
    onChange={() => { setPrepared(undefined); job.clear() }} onSubmit={e => { e.preventDefault(); void run() }}>
    <fieldset className="tg-stack tg-ops-group" disabled={job.busy}>
      <legend>核查范围</legend>
      {children}
      <div className="tg-ops-fields">
        <Field label="知识截止时点（带时区）">
          <input name="cutoff" className="field" required value={knownAt} onChange={e => setKnownAt(e.target.value)} />
        </Field>
        <Field label="最多查询次数"><input name="query_budget" type="number" className="field" min={1} max={8}
          value={budget || ''} required onChange={e => setBudget(Number(e.target.value))} /></Field>
        <Field label="最多返回行数"><input name="row_budget" type="number" className="field" min={1} max={100000}
          value={rows || ''} required onChange={e => setRows(Number(e.target.value))} /></Field>
      </div>
      {plan && <div className="tg-ops-notice" role="status">
        <div className="tg-line"><StatusPill tone="accent">待批准</StatusPill><b>{plan.proposition}</b></div>
        <p>调查对象 {plan.request.subject} {plan.asset} · 发生窗口 {plan.request.start} 至 {plan.request.end}</p>
        <p>知识截止 {plan.request.known_at}，此后录入的材料不会进入本次判断。</p>
        <p>将独立执行 {plan.queries} 次只读查询，检查支持、反证、时间覆盖和同源记录。原分析保持不变。</p>
        <p>竞争解释为「{plan.alternative}」。{plan.limit}</p>
        {plan.coverage.some((c: Data) => !c.window_covered || !c.reporting_closed) &&
          <p className="tg-warn">所选时点尚不能确认全部记录已到齐。未见记录时保留未知。</p>}
        <Raw title="窗口覆盖和原件依据" data={{ coverage: plan.coverage, lead: plan.lead, method: plan.method_fingerprint }} />
      </div>}
      <ErrorLine message={job.error} />
      <div><button className="btn btn-primary" disabled={disabled || job.busy} type="submit">
        <ClipboardCheck size={14} aria-hidden />{job.busy ? '正在处理…' : plan ? '批准并取证' : '预览取证范围'}</button></div>
    </fieldset>
  </form>
}

export function InquiryDesk({ releases, onDone }: { releases: Release[]; onDone: Done }) {
  const options = releases.filter(r => !r.paused).flatMap(r => Object.entries(r.inquiry_scopes ?? {}).map(([key, item]) =>
    ({ id: r.release_id + '/' + key, r, key, item })))
  const [choice, choose] = useState('')
  const selected = options.find(x => x.id === choice) ?? options[0]
  if (!selected) return <EmptyState icon={<FileSearch size={20} />} title="当前没有已批准的独立调查对象与时窗。" />
  const { r, key, item } = selected
  return <SectionCard className="tg-ops" title="单点调查" icon={<FileSearch size={18} aria-hidden />}
    subtitle="按批准的对象和发生窗口查证事件。无需参照，不分摊指标差额。">
    <Field label="批准范围">
      <select className="field" name="scope" value={selected.id} onChange={e => choose(e.target.value)}>
        {options.map(x => <option key={x.id} value={x.id}>{x.item.label} · {x.r.name} v{x.r.version}</option>)}
      </select>
    </Field>
    <div className="tg-ops-notice"><b>{item.authority} · {r.hypotheses[item.hypothesis]?.label}</b>
      <p>{item.start} 至 {item.end}</p></div>
    <Action key={selected.id} base={{ release_id: r.release_id, scope_id: key, hypothesis: item.hypothesis,
      subject: item.subject, start: item.start, end: item.end }} onDone={onDone} />
  </SectionCard>
}

export function Inquiry({ result, onDone }: { result: Result; onDone: Done }) {
  const r = result.release, h = r.hypotheses
  const point = result.analysis?.comparison ? result.observations[result.analysis.comparison.target] :
    Object.values(result.observations).find(x => x.side === 'target') ?? Object.values(result.observations)[0]
  const [rule, setRule] = useState(Object.keys(h)[0])
  const [subject, setSubject] = useState('')
  const [start, setStart] = useState(point.window.from)
  const [end, setEnd] = useState(point.window.until)
  const [opened, open] = useState(false)
  const leads = useRemote<{ candidates: Data[]; total: number; skipped: Data[] }>(
    opened ? '/records/' + result.id + '/investigations' : null)
  if (!rule || !result.owned || !r.uses.includes('investigation') || !r.operations.includes('C09')) return null
  const axis = h[rule].subject
  const index = point.groups.indexOf(axis)
  const available = new Map<string, string>()
  if (index >= 0) {
    for (const cell of point.cells) if (cell.members[index] !== '__unknown__') {
      available.set(cell.members[index], cell.labels[index])
    }
  } else {
    for (const f of result.request.filters) {
      if (f.dimension === axis && f.op === 'in' && f.members.length === 1 && f.members[0] !== '__unknown__') {
        available.set(f.members[0], f.members[0])
      }
    }
  }
  const selected = subject || [...available.keys()][0]
  return <details className="tg-panel tg-details tg-ops-disclosure" onToggle={e => { if (e.currentTarget.open) open(true) }}>
    <summary><FileSearch size={15} aria-hidden /> 业务调查</summary>
    <Action base={{ anchor: result.id, hypothesis: rule, subject: selected, start, end }} disabled={!selected} onDone={onDone}>
      <ErrorLine message={leads.error} />
      {!!leads.data?.total && <div className="tg-ops-item">
        <h3>建议先核查</h3>
        {leads.data.candidates.slice(0, 4).map(c => <div className="tg-line" key={c.hypothesis + '/' + c.subject}>
          <button type="button" className="tg-link" onClick={() => { setRule(c.hypothesis); setSubject(c.subject) }}>
            {c.label} · {h[c.hypothesis]?.label}
          </button>
          <StatusPill tone="accent">{signals[c.signal]} {change(c.value, c.unit)}</StatusPill>
          <span className="tg-meta">{causes[c.category]} · {c.queries} 次读取</span>
        </div>)}
        <p className="tg-meta">建议来自已核对的分组贡献。选择建议只填写范围，取证需要单独批准。</p>
      </div>}
      {leads.data?.skipped.map(x => <p className="tg-meta" key={x.hypothesis}>{h[x.hypothesis]?.label} · {x.reason}</p>)}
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
      <p className="tg-ops-notice">竞争解释为「{h[rule].alternative}」。{h[rule].limit}</p>
      <div className="tg-dates">
        <Field label="发生窗口开始"><input name="start" className="field" required value={start} onChange={e => setStart(e.target.value)} /></Field>
        <Field label="发生窗口结束"><input name="end" className="field" required value={end} onChange={e => setEnd(e.target.value)} /></Field>
      </div>
    </Action>
  </details>
}

export function InvestigationResult({ result, builder, onRefresh, onDone, enabled }: {
  result: Result; builder: boolean; onRefresh: () => void; onDone: Done; enabled: boolean
}) {
  const v = result.investigation!, query = v.context.request, previous = v.context.previous
  const [reason, setReason] = useState('')
  const job = useJob()
  const events = [...v.support.map((e: Data) => ({ ...e, direction: '支持' })),
    ...v.contradict.map((e: Data) => ({ ...e, direction: '反证' })),
    ...(v.windows ?? []).map((e: Data) => ({ ...e, direction: '作业窗口' })),
    ...(v.responses ?? []).map((e: Data) => ({ ...e, direction: '替代记录' }))]
  const publicEvent = (e: Data) => ({ id: e.id, asset: e.asset, start: e.start, end: e.end, known_at: e.known_at, origin: e.origin })
  const publicDisclosure = {
    assessment: v.assessment,
    proposition: v.proposition,
    distinct_origins: v.distinct_origins,
    window_basis: v.window_basis,
    minutes: v.minutes,
    response_minutes: v.response_minutes,
    stop: v.stop,
    gaps: v.gaps,
    alternative: v.alternative,
    limit: v.limit,
    claim_limit: v.claim_limit,
    context: v.context && { request: v.context.request, asset: v.context.asset, previous: v.context.previous },
    support: v.support.map(publicEvent),
    contradict: v.contradict.map(publicEvent),
    ...(v.windows ? { windows: v.windows.map(publicEvent) } : {}),
    ...(v.responses ? { responses: v.responses.map(publicEvent) } : {}),
  }
  return <SectionCard className="tg-ops" title={v.proposition} icon={<FileSearch size={18} aria-hidden />}
    badge={<StatusPill tone={tones[v.assessment]}>{assessments[v.assessment]}</StatusPill>}
    subtitle={<>核查对象 {query.subject} {v.context.asset} · 截至 {stamp(query.known_at)} · {v.distinct_origins} 组支持或反证来源</>}>
    {previous && <div className="tg-ops-notice">
      <Link to={'/tally/records/' + previous.id} className="tg-link">上次调查 · {stamp(previous.known_at)}</Link>
      <p>{assessments[previous.assessment]} → {assessments[v.assessment]}
        {previous.minutes != null && <> · 上次核对为 {fmt(previous.minutes)} 分钟</>}</p>
    </div>}
    <KpiStrip label="调查证据摘要">
      <KpiCard label="支持记录" value={v.support.length} />
      <KpiCard label="反证记录" value={v.contradict.length} />
      {v.minutes != null && <KpiCard label={v.window_basis === 'approved_intersection' ? '作业窗口内去重时长' : '记录去重时长'}
        value={fmt(v.minutes, ' 分钟')} />}
      {v.response_minutes != null && <KpiCard label="其中有替代记录" value={fmt(v.response_minutes, ' 分钟')} />}
    </KpiStrip>
    {events.length > 0 ? <Table title="调查证据" headers={['记录', '用途', '设备或对象', '窗口内时段', '记录时间']}>
      {events.map((item: Data, i: number) => <tr key={i}>
        <th scope="row">{item.id}</th><td><StatusPill tone={item.direction === '支持' ? 'good' : item.direction === '反证' ? 'danger' : 'neutral'}>
          {item.direction}</StatusPill></td><td>{item.asset}</td>
        <td>{stamp(item.start)} <small>至 {stamp(item.end)}</small></td><td>{stamp(item.known_at)}</td>
      </tr>)}
    </Table> : <EmptyState icon={<FileSearch size={20} />} title="获准来源没有提供能区分该假设的材料。" />}
    <p>还需排查 {v.alternative}。{v.limit}</p>
    <div className="tg-ops-notice" data-tone={v.gaps?.length ? 'caution' : undefined}>
      <b>{stops[v.stop] || '调查范围'}</b>
      {v.gaps?.map((note: string) => <p key={note}>{note}</p>)}
      <p>{v.claim_limit}</p>
    </div>
    <Raw title="窗口与证据坐标" data={publicDisclosure} />
    {query.anchor && <Link className="tg-link" to={'/tally/records/' + query.anchor}>回到起点 {short(query.anchor)}</Link>}
    {result.owned && enabled && result.release.operations.includes('C09') && <details className="tg-details">
      <summary>追加调查修订</summary>
      <p>保留本次主体与发生窗口，更新知识截止时点，重新申请取证。</p>
      <Action base={{ ...query, previous: result.id }} onDone={onDone} />
    </details>}
    {builder && <form className="tg-action-bar tg-ops-controls" action={'/api/tally/investigations/' + result.id + '/review'} method="post" aria-label="记录复核意见"
      onSubmit={e => { e.preventDefault(); void job.run(async () => {
        await send('/investigations/' + result.id + '/review', { reason }); setReason(''); onRefresh()
      }) }}>
      <Field label="人工复核意见"><input name="review" className="field" required maxLength={180}
        value={reason} onChange={e => setReason(e.target.value)} /></Field>
      <ErrorLine message={job.error} />
      <div><button className="btn btn-ghost" type="submit" disabled={job.busy}><GitPullRequest size={14} aria-hidden />追加意见</button></div>
    </form>}
  </SectionCard>
}
