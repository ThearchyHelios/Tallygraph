import { useState, type ReactNode } from 'react'
import type {
  TallyBiTemporalAttributionResult, TallyBiTemporalMode, TallyBiTemporalRequest,
  TallyPlanV2, TallyRequestV2, TallyResultV2,
} from '@agentlab/sdk'
import { actionKey, change, fmt, metric, offset, operations, periodText, send, useJob, useRemote,
  type Catalog, type Data, type Period, type Release } from './api'
import { ClaimLimits, DiscoveryEvidence } from './DiscoveryEvidence'
import { Definition, ErrorLine, Field, Table } from './common'

const modes: Record<TallyBiTemporalMode, string> = {
  ordered_data_first: '先修订数据，再变更规则',
  ordered_rule_first: '先变更规则，再修订数据',
  symmetric: '两种顺序等权平均',
}

export function TrustBadge({ label }: { label?: string }) {
  const level = label?.match(/L[123]/)?.[0]
  if (!level) return null
  return <span className={'tg-pill ' + (level === 'L1' ? 'caution' : 'good')} title={label}>
    {level} · {level === 'L3' ? '独立清单核对' : level === 'L2' ? '每日总数核对' : '仅供探索'}
  </span>
}

// The attribution engine scales both levels to percent before allocating
// percentage-point changes. Query comparison levels are still raw fractions.
const levelUnit = (delta: string) => delta.replace(/^个百分点(?=\/|$)/, '%')

export function RestatementPanel({ value: v }: { value: TallyBiTemporalAttributionResult }) {
  const unit = levelUnit(v.unit)
  return <section className="tg-panel tg-stack" aria-label="双时间重述结果" aria-live="polite">
    <div className="tg-line"><h2>双时间重述</h2>
      <span className="tg-meta">{modes[v.method.split('.')[1].split('/')[0] as TallyBiTemporalMode]}</span></div>
    <p>业务期间　{periodText(v.period)}</p>
    <p className="tg-meta">原报时点　{v.as_of_before}<br />重述时点　{v.as_of_after}</p>
    {v.status === 'insufficient_evidence' ? <div className="tg-warn" role="status">
      <strong>证据不足</strong>
      <ul>{v.uncertain_items.map((text, i) => <li key={i}>{text}</li>)}</ul>
    </div> : <>
      <div className="tg-line">
        <span>原报值　<b>{fmt(v.original_reported, unit)}</b></span>
        <span>重述值　<b>{fmt(v.current_restated, unit)}</b></span>
      </div>
      <dl className="tg-grid-list tg-note">
        <dt>数据修订差额</dt><dd title={v.data_revision_delta}>{change(v.data_revision_delta, v.unit)}</dd>
        <dt>规则与资格变更差额</dt><dd title={v.qualification_and_rule_delta}>{change(v.qualification_and_rule_delta, v.unit)}</dd>
        <dt>总差额</dt><dd title={v.total_delta}><strong>{change(v.total_delta, v.unit)}</strong></dd>
      </dl>
    </>}
  </section>
}

export function HiddenNet({ value, unit = '', count }: { value: TallyResultV2['hidden_net']; unit?: string; count?: number }) {
  if (value == null) return null
  const masked = typeof value === 'string' ? count : value.masked_members
  const net = typeof value === 'string' ? value : value.contribution_pp ?? value.contribution ?? value.value
  const suffix = typeof value === 'object' && value.contribution_pp != null ? '个百分点' : unit
  return <p className="tg-note">未展示{typeof masked === 'number' ? ' ' + masked + ' 个' : '的'}分组
    {typeof net === 'string' && <> · 净贡献 <strong>{change(net, suffix)}</strong></>}，已计入总值。</p>
}

function AnalysisStatus({ analysis, release }: { analysis: TallyResultV2['analysis']; release?: Release }) {
  const { comparison, status, checks = [], missing = [] } = analysis
  const issues = checks.filter(c => c.state === 'violated' || c.state === 'unknown')
  const partial = status === 'partial'
  const comparisonFailed = missing.includes('C04') || issues.some(c => c.operation === 'C04')
  const op = (key: string) => [key, operations[key]].filter(Boolean).join(' ')
  const level = (v: string) => {
    const unit = comparison!.unit
    const percent = release?.format === 'percent' || unit.startsWith('个百分点')
    const suffix = release ? release.unit + (unit.endsWith('/天') ? '/天' : '') : levelUnit(unit)
    return fmt(v, suffix, false, release?.digits ?? 2, percent)
  }
  return <>
    <div className="tg-line">
      <span className={'tg-pill ' + (partial ? 'caution' : 'good')} data-status={status}>
        {partial ? '分析部分完成' : '分析完成'}
      </span>
      {!!missing.length && <strong className="tg-warn">未完成　{missing.map(op).join('、')}</strong>}
    </div>
    {issues.length > 0 && <div className="tg-warn tg-stack" role="status">
      {issues.map((c, i) => <div key={i}>
        <b>{op(c.operation)} · {c.code}</b>
        <p>{c.message}</p>
        {(c.claim_limit || c.limit) && <p>{c.claim_limit || c.limit}</p>}
      </div>)}
    </div>}
    {comparisonFailed ? <p className="tg-warn">本期值可查，两期比较未成立，无法出具差额。</p> :
      comparison && <div className="tg-note tg-stack" aria-label="两期比较">
        <h3>{comparison.label}　{change(comparison.value, comparison.unit)}</h3>
        <div className="tg-line"><span>参照值　{level(comparison.base)}</span><span>本期值　{level(comparison.current)}</span></div>
        {typeof comparison.note === 'string' && comparison.note && <p>{comparison.note}</p>}
      </div>}
  </>
}

export function GraphResult({ value, release }: { value: TallyResultV2; release?: Release }) {
  const { analysis, ...evidence } = value
  const { views, comparison } = analysis
  const drilldown = views.C07?.drilldown as Data | undefined
  const view = views.C06 || views.C05 || drilldown
  const unit = (typeof view?.unit === 'string' && view.unit) || comparison?.unit || release?.unit || ''
  const rows = value.displayed_rows
  const contributions = rows.some(r => r.net != null)
  return <><section className="tg-panel tg-stack" aria-label="统一定义查询结果" aria-live="polite">
    <div className="tg-line"><h2>{release?.name || '查询结果'}</h2><TrustBadge label={value.assurance.achieved_level} /></div>
    <p className="tg-meta">{value.trust_label}</p>
    <h3>本期总值　{release ? metric(value.parent_total, release) : value.parent_total}</h3>
    <AnalysisStatus analysis={analysis} release={release} />
    <ClaimLimits analysis={analysis} assurance={value.assurance.claim_limits} />
    {rows.length > 0 && <Table title="已展示分组" headers={['分组', contributions ? '净贡献' : '本期值']}>
      {rows.map((r, i) => <tr key={i}><th scope="row">{r.members.map(x => x ?? '未匹配').join(' · ') || '总体'}</th>
        <td>{r.net != null ? change(r.net, unit) : release ? metric(r.value ?? null, release) : r.value ?? '—'}</td></tr>)}
    </Table>}
    <HiddenNet value={value.hidden_net} count={typeof view?.hidden_count === 'number' ? view.hidden_count : undefined} unit={unit} />
    {Array.isArray(drilldown?.rows) && <details className="tg-details">
      <summary>按分组查看公式贡献</summary>
      <Table title="公式分解" headers={['分组', '净贡献']}>{drilldown.rows.map((row: Data, i: number) =>
        <tr key={i}><th scope="row">{row.members.join(' · ')}</th><td>{change(row.net, drilldown.unit || unit)}</td></tr>)}</Table>
      <HiddenNet value={drilldown.hidden_net} unit={drilldown.unit || unit} count={drilldown.hidden_count} />
    </details>}
    <p className="tg-meta">分析方法　{analysis.edition}</p>
  </section><DiscoveryEvidence value={evidence} /></>
}

export function TemporalRecord({ result }: { result: Data }) {
  const job = useJob()
  const [verified, set] = useState(false)
  return <div className="tg-stack">
    {result.kind === 'analysis_v2' ? <GraphResult value={result as TallyResultV2} release={result.release} /> :
      <RestatementPanel value={result.version_analysis} />}
    {result.notices?.map((n: Data, i: number) => <p className="tg-warn" key={i}>{n.reason ?? n.kind}</p>)}
    <div className="tg-line">
      <button className="btn" type="button" disabled={job.busy} onClick={() => job.run(async () => {
        set(false)
        set((await send<{ verified: boolean }>('/v2/records/' + encodeURIComponent(result.id) + '/verify')).verified)
      })}>复核原件</button>
      {verified && <span role="status">回放核验通过</span>}<ErrorLine message={job.error} />
    </div>
  </div>
}

export function Instant({ label, value, onChange, required = false }: {
  label: string; value: string; onChange: (s: string) => void; required?: boolean
}) {
  return <Field label={label + '（' + Intl.DateTimeFormat().resolvedOptions().timeZone + '）'}>
    <input type="datetime-local" className="field" step="1" required={required} value={value}
      onChange={e => onChange(e.target.value)} /></Field>
}

export function Dates({ name, period, update }: { name: string; period: Period; update: (p: Period) => void }) {
  return <div className="tg-dates">
    <Field label={name + '起日（含）'}><input type="date" className="field" required value={period.start}
      onChange={e => update({ ...period, start: e.target.value })} /></Field>
    <Field label={name + '截止日（不含）'}><input type="date" className="field" required value={period.end}
      min={offset(period.start, 1)} onChange={e => update({ ...period, end: e.target.value })} /></Field>
  </div>
}

export function TemporalQuery({ release, initial, children }: { release: Release; initial: Period; children: ReactNode }) {
  const [period, setPeriod] = useState(initial)
  const [compare, setCompare] = useState(false)
  const [reference, setReference] = useState({ start: offset(initial.start, -1), end: initial.start })
  const [groups, setGroups] = useState<string[]>([])
  const [restate, switchMode] = useState(false)
  const [original, select] = useState(release.release_id)
  const [mode, setMode] = useState<TallyBiTemporalMode>('ordered_data_first')
  const [before, setBefore] = useState(''), [after, setAfter] = useState('')
  const [preview, setPreview] = useState<{ plan: TallyPlanV2; request: TallyRequestV2; key: string }>()
  const [result, setResult] = useState<TallyResultV2>()
  const [split, setSplit] = useState<TallyBiTemporalAttributionResult>()
  const job = useJob()
  const history = useRemote<Catalog>(restate ? '/catalog?history=true' : null)
  const choices = (history.data?.releases || []).filter(r => r.release_id !== release.release_id &&
    r.space_id === release.space_id && r.object_id === release.object_id && r.binding_key === release.binding_key &&
    r.version < release.version)
  const invalid = restate && before && after && Date.parse(before) > Date.parse(after)
  const submit = () => job.run(async () => {
    setResult(undefined)
    setSplit(undefined)
    if (restate) {
      const body: TallyBiTemporalRequest = {
        period, original_release_id: original, current_release_id: release.release_id, mode,
        as_of_before: new Date(before).toISOString(), as_of_after: new Date(after).toISOString(), key: actionKey(),
      }
      setSplit(await send('/v2/restate', body))
    } else if (preview) {
      setResult(await send('/v2/execute', { request: preview.request, key: preview.key, plan_id: preview.plan.plan_id }))
      setPreview(undefined)
    } else {
      const request: TallyRequestV2 = {
        period, release_id: release.release_id, groups, reference_period: compare ? reference : null,
        ...(after && { as_of: new Date(after).toISOString() }),
        ...(groups.length && { display: { limit: 20, include_hidden_summary: true } }),
      }
      setPreview({ plan: await send('/v2/plan', request), key: actionKey(), request })
    }
  })
  return <div className="tg-columns">
    <form className="tg-panel tg-stack tg-form" onSubmit={e => { e.preventDefault(); void submit() }}>
      <fieldset className="tg-stack" disabled={job.busy} onChange={() => {
        setResult(undefined); setPreview(undefined); setSplit(undefined); job.clear()
      }}>
        <legend>查询条件</legend>
        {children}
        {release.uses.includes('restate') && release.operations.includes('C10') &&
          <Field label="操作"><select className="field" value={restate ? 'restate' : 'query'}
            onChange={e => switchMode(e.target.value === 'restate')}>
            <option value="query">按知识时点查询</option><option value="restate">双时间重述</option>
          </select></Field>}
        <Dates name="业务" period={period} update={setPeriod} />
        {restate && <>
          <Field label="原报版本"><select className="field" value={original} onChange={e => select(e.target.value)}>
            <option value={release.release_id}>v{release.version} · 同版数据修订</option>
            {choices.map(r => <option key={r.release_id} value={r.release_id}>v{r.version} · {r.name}</option>)}
          </select></Field>
          <ErrorLine message={history.error} />
          <Field label="分配方式"><select className="field" value={mode} onChange={e => setMode(e.target.value as TallyBiTemporalMode)}>
            {Object.entries(modes).map(([k, s]) => <option key={k} value={k}>{s}</option>)}
          </select></Field>
          <Instant label="原报知识时点" value={before} onChange={setBefore} required />
        </>}
        {(release.supports_as_of || restate) && <Instant label={restate ? '重述知识时点' : '知识时点（选填）'}
          value={after} onChange={setAfter} required={restate} />}
        {invalid && <p role="alert" className="tg-warn">原报时点不得晚于重述时点。</p>}
        {!restate && <>
          {release.operations.includes('C04') && <label className="tg-pick"><input type="checkbox" checked={compare}
            onChange={e => setCompare(e.target.checked)} />比较另一业务期间</label>}
          {compare && <Dates name="对照" period={reference} update={setReference} />}
          {release.operations.includes('C02') && <div className="tg-line">{Object.entries(release.dimensions).map(([k, d]) =>
            <label className="tg-pick" key={k}><input type="checkbox" checked={groups.includes(k)}
              onChange={e => setGroups(e.target.checked ? [...groups, k] : groups.filter(g => g !== k))} />{d.label}</label>)}</div>}
          {groups.length > 0 && <p className="tg-meta">最多展示 20 组。总值包含全部分组。</p>}
        </>}
        {preview && <div className="tg-note"><p>{preview.plan.rendered_definition}</p>
          <p>{preview.plan.rendered_population}</p><TrustBadge label={preview.plan.assurance.target_level} /></div>}
        <button className="btn btn-primary" disabled={!!invalid || release.paused || !release.active}>
          {job.busy ? '核验中…' : restate ? '计算重述差额' : preview ? '确认并查询' : '查看查询计划'}
        </button>
        <ErrorLine message={job.error} />
      </fieldset>
    </form>
    <div className="tg-stack">
      {preview && <DiscoveryEvidence value={preview.plan} preview />}
      {split ? <RestatementPanel value={split} /> : result ? <GraphResult value={result} release={release} /> :
        <section className="tg-panel tg-stack"><div><TrustBadge label={release.trust_label} /></div><Definition release={release} /></section>}
    </div>
  </div>
}
