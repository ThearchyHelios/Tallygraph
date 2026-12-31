import { useState, type ReactNode } from 'react'
import { CalendarDays, ShieldAlert, ShieldCheck, TriangleAlert } from 'lucide-react'
import type {
  TallyBiTemporalAttributionResult, TallyBiTemporalMode, TallyBiTemporalRequest,
  TallyPlanV2, TallyRequestV2, TallyResultV2,
} from '@agentlab/sdk'
import { actionKey, change, fmt, metric, offset, operations, periodText, send, useJob, useRemote,
  type Catalog, type Data, type Period, type Release } from './api'
import { ClaimLimits, DiscoveryEvidence } from './DiscoveryEvidence'
import { Definition, ErrorLine, Field, Table } from './common'
import { AttributionWaterfall, BiTemporalBridge } from './charts'
import { AuditDrawer, DateRangePresets, StatusPill } from './ui/primitives'

const modes: Record<TallyBiTemporalMode, string> = {
  ordered_data_first: '先修订数据，再变更规则',
  ordered_rule_first: '先变更规则，再修订数据',
  symmetric: '两种顺序等权平均',
}

export function TrustBadge({ label }: { label?: string }) {
  const level = label?.match(/L[123]/)?.[0]
  if (!level) return null
  const Icon = level === 'L1' ? ShieldAlert : ShieldCheck
  return <StatusPill tone={level === 'L1' ? 'caution' : 'good'} title={label} icon={<Icon size={14} aria-hidden />}>
    {level} · {level === 'L3' ? '独立清单核对' : level === 'L2' ? '每日总数核对' : '仅供探索'}
  </StatusPill>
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
    <BiTemporalBridge value={v} levelUnit={unit} />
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
      <StatusPill tone={partial ? 'caution' : 'good'}
        icon={partial ? <TriangleAlert size={14} aria-hidden /> : <ShieldCheck size={14} aria-hidden />}>
        {partial ? '分析部分完成' : '分析完成'}
      </StatusPill>
      {!!missing.length && <strong className="tg-warn">未完成　{missing.map(op).join('、')}</strong>}
    </div>
    {issues.length > 0 && <div className="tg-warn tg-stack" role="status">
      {issues.map((c, i) => <div key={i}>
        <b>{op(c.operation)} · {c.code}</b>
        {c.message && <p>{c.message}</p>}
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
  const label = (row: typeof rows[number]) => row.members.map(x => x ?? '未匹配').join(' · ') || '总体'
  const contributions = rows.flatMap(row => row.net == null ? [] : [{ label: label(row), value: row.net }])
  const checkLimits = (analysis.checks ?? []).filter(c => c.state === 'violated' || c.state === 'unknown')
    .map(c => c.claim_limit || c.limit || '')
  return <><section className="tg-panel tg-stack" aria-label="统一定义查询结果" aria-live="polite">
    <div className="tg-line"><h2>{release?.name || '查询结果'}</h2><TrustBadge label={value.assurance.achieved_level} /></div>
    {value.trust_label && value.trust_label !== value.assurance.achieved_level && <p className="tg-meta">{value.trust_label}</p>}
    <h3>本期总值　{release ? metric(value.parent_total, release) : value.parent_total}</h3>
    <AnalysisStatus analysis={analysis} release={release} />
    <ClaimLimits analysis={analysis} assurance={[...(value.assurance.claim_limits ?? []), ...checkLimits]} />
    {contributions.length > 0 && <AttributionWaterfall title="已展示分组的净贡献" items={contributions} unit={unit} />}
    {rows.length > 0 && <Table title="已展示分组" headers={['分组', contributions.length ? '净贡献' : '本期值']}>
      {rows.map((r, i) => <tr key={i}><th scope="row">{label(r)}</th>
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
  const [verified, set] = useState<boolean>()
  return <div className="tg-stack">
    <div className="tg-action-bar tg-record-review">
      <strong>复核原件</strong>
      {result.release?.version && <span className="tg-meta">v{result.release.version}</span>}
      <button className="btn btn-xs btn-primary" type="button" disabled={job.busy} onClick={() => job.run(async () => {
        set(undefined)
        const proof = await send<{ id: string; verified: boolean }>('/v2/records/' + encodeURIComponent(result.id) + '/verify')
        set(proof.id === result.id && proof.verified === true)
      })}><ShieldCheck size={14} aria-hidden />{job.busy ? '核验中…' : '一键离线核验'}</button>
      <AuditDrawer title="原件与审计证据" subtitle={result.release?.name}>
        <dl className="tg-grid-list">
          <dt>分析记录</dt><dd><code>{result.id}</code></dd>
          <dt>动作</dt><dd><code>{result.action_id}</code></dd>
          <dt>内容校验</dt><dd><code>{result.fingerprint}</code></dd>
          {result.plan_id && <><dt>查询计划</dt><dd><code>{result.plan_id}</code></dd></>}
          {result.committed_result_digest && <><dt>结果摘要</dt><dd><code>{result.committed_result_digest}</code></dd></>}
          <dt>方法版本</dt><dd>{result.analysis?.edition || result.version_analysis?.method}</dd>
        </dl>
      </AuditDrawer>
      {verified === true && <span role="status" className="tg-positive">回放核验通过</span>}
      {verified === false && <span role="alert" className="tg-warn">未能确认这份原件的核验结果。</span>}
      <ErrorLine message={job.error} />
    </div>
    {result.kind === 'analysis_v2' ? <GraphResult value={result as TallyResultV2} release={result.release} /> :
      <RestatementPanel value={result.version_analysis} />}
    {result.notices?.map((n: Data, i: number) => <p className="tg-warn" key={i}>{n.reason ?? n.kind}</p>)}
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
  const clearResult = () => {
    setResult(undefined)
    setPreview(undefined)
    setSplit(undefined)
    job.clear()
  }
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
        ...(release.supports_as_of && after && { as_of: new Date(after).toISOString() }),
        ...(groups.length && { display: { limit: 20, include_hidden_summary: true } }),
      }
      setPreview({ plan: await send('/v2/plan', request), key: actionKey(), request })
    }
  })
  return <div className="tg-columns">
    <form className="tg-section-card tg-form tg-temporal-form" aria-label="时间查询条件"
      onSubmit={e => { e.preventDefault(); void submit() }}>
      <fieldset className="tg-stack" disabled={job.busy} onChange={clearResult}>
        <legend>查询条件</legend>
        {children}
        {release.uses.includes('restate') && release.operations.includes('C10') &&
          <div className="tg-segmented" role="group" aria-label="操作">
            <button type="button" aria-pressed={!restate} onClick={() => {
              if (restate) { switchMode(false); clearResult() }
            }}>按知识时点查询</button>
            <button type="button" aria-pressed={restate} onClick={() => {
              if (!restate) { switchMode(true); clearResult() }
            }}>双时间重述</button>
          </div>}
        <div className="tg-temporal-period">
          <strong><CalendarDays size={14} aria-hidden /> 业务期间</strong>
          <DateRangePresets anchorEnd={period.end} onSelect={p => { setPeriod(p); clearResult() }} />
          <Dates name="业务" period={period} update={setPeriod} />
        </div>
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
          {compare && <div className="tg-temporal-period">
            <strong><CalendarDays size={14} aria-hidden /> 对照期间</strong>
            <DateRangePresets anchorEnd={reference.end} onSelect={p => { setReference(p); clearResult() }} />
            <Dates name="对照" period={reference} update={setReference} />
          </div>}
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
