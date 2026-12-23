import { useState } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'
import { History, Play, Plus, Trash2 } from 'lucide-react'
import type { AttributionPlan, PlanCatalog, PlanMetric, PlanPair, PlanRun, ResultStatus } from '../../../api/attributionPlans'
import { plansApi } from '../../../api/attributionPlans'
import { formatDateTime } from '../../../lib/format'
import { BusinessScopePicker } from '../BusinessScopePicker'
import { periodLabel } from '../metricRules'
import { kindNames, ordered } from './tree'
import { Release, Versions } from './PlanVersions'
import type { Work } from './PlanAssistant'

export type PlanControls = {
  plan: AttributionPlan
  watches: PlanCatalog['watches']
  root: PlanMetric
  metrics: PlanMetric[]
  work: Work
  sync: (value: AttributionPlan) => void
  review: { runId: string; nodeId: string }
  selectRun: (runId: string, nodeId?: string) => void
  disabled: boolean
}

const statusLabels: Record<ResultStatus, string> = {
  verified: '核对通过', blocked: '已阻断', skipped: '未执行', pending: '待核实',
}
const format = (value: number | null, unit: string) => value == null ? '—' :
  value.toLocaleString('zh-CN', { maximumSignificantDigits: 8 }) + ' ' + unit

export function runName(run: PlanRun) {
  return run.watch_id ? '监控执行 v' + run.version : run.version ? '正式执行 v' + run.version : '草稿试运行'
}

// Earlier runs only included counterchecks for hypotheses and investigations.
// Render each saved instruction once, including when a condition was not met.
export function runDetails(details: string[] = [], countercheck?: string) {
  return countercheck ? details.filter(line => line !== '人工排查反例　' + countercheck) : details
}

function RunSummary({ run, root, selectRun }: Pick<PlanControls, 'root' | 'selectRun'> & { run: PlanRun }) {
  const scope = Object.entries(run.scope).map(([key, value]) => {
    const label = root.dimensions.find(d => d.key === key)?.label || key
    return label + ' · ' + String(value)
  })
  const rows = ordered(run.draft.nodes)
  return <section className="min-w-0 space-y-3 rounded-xl border bg-panel p-4" data-testid="plan-run-result">
    <header className="flex flex-wrap items-center gap-2">
      <h2 className="break-words text-sm font-semibold">{run.draft.title}</h2>
      <span className={clsx('chip', run.status === 'passed' ? 'text-ok' : 'text-err')}>{run.status === 'passed' ? '执行通过' : '已阻断'}</span>
      <span className="chip">{runName(run)}</span>
      <span className="ml-auto text-dim">{formatDateTime(run.created_at)}</span>
    </header>
    {run.diagnosis_run_id && <Link className="btn btn-sm" data-testid="plan-monitor-report"
      to={'/monitoring/checks/' + encodeURIComponent(run.diagnosis_run_id)}>打开原监控归因单</Link>}
    <p className="break-words text-dim">{scope.length ? scope.join('，') : '全部已授权对象'}</p>
    {run.draft.objective && <p className="break-words">{run.draft.objective}</p>}
    {run.pairs.map((pair, pairIndex) => <article key={pairIndex} className="space-y-3 border-t pt-3">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-elev p-3">
        <div><p className="text-dim">基期 · {pair.base_period}</p><p className="tnum text-lg font-semibold">{format(pair.base_value, pair.unit)}</p></div>
        <span className="text-dim">→</span>
        <div><p className="text-dim">目标期 · {pair.target_period}</p><p className="tnum text-lg font-semibold">{format(pair.target_value, pair.unit)}</p></div>
        <div><p className="text-dim">变化量</p><p className="tnum text-lg font-semibold">
          {format(pair.base_value === null || pair.target_value === null ? null : pair.target_value - pair.base_value, pair.unit === '%' ? '个百分点' : pair.unit)}
        </p></div>
      </div>
      {pair.issues.map((v, i) => <p className="break-words text-err" key={i}>{v}</p>)}
      {pair.results.map(result => {
        const row = rows.find(r => r.node.id === result.id)
        const check = row?.node.countercheck
        const details = runDetails(result.details, check)
        return <div className="space-y-1.5 border-l-2 pl-3" key={result.id} style={{marginLeft: ((row?.depth || 1) - 1) * 14}}>
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={clsx('chip', {verified: 'text-ok', blocked: 'text-err', pending: 'text-warn', skipped: 'text-dim'}[result.status])}>{statusLabels[result.status]}</span>
            <b className="break-words">{result.label}</b>
            <span className="text-2xs text-dim">{kindNames[result.kind]}</span>
            {run.status === 'passed' && (result.status === 'pending' || result.status === 'verified') &&
              <button type="button" className="btn btn-xs ml-auto" data-testid={`plan-review-${pairIndex}-${result.id}`}
                onClick={() => selectRun(run.id, result.id)}>核实并反馈</button>}
          </div>
          {row?.node.description && <p className="break-words text-dim">{row.node.description}</p>}
          <p className="break-words">{result.summary}</p>
          {check && <p className="whitespace-pre-wrap break-words text-dim" data-testid={`plan-run-countercheck-${pairIndex}-${result.id}`}>
            反例核对　{check}
          </p>}
          {!!details.length && <ul className="space-y-1 rounded-lg bg-elev p-2 text-dim">
            {details.map((detail, i) => <li key={i} className="tnum break-words">{detail}</li>)}
          </ul>}
        </div>
      })}
      {pair.evidence && <details className="rounded-lg border p-2.5">
        <summary className="cursor-pointer font-medium">核对指标原值与口径版本</summary>
        {Object.entries(pair.evidence).map(([key, row]) =>
          <div key={key} className="mt-2 flex flex-wrap items-center justify-between gap-2 border-t pt-2">
            <span>{row.name} · v{row.version}</span>
            <span className="tnum">{format(row.base_value, row.unit)} → {format(row.target_value, row.unit)}</span>
            <span className="text-dim">{row.trust_level === 'verified_trusted' ? '独立核验通过' : '仅供观察'}</span>
          </div>)}
      </details>}
    </article>)}
  </section>
}

const emptyPair = { base_period: '', target_period: '' }
export function PlanTrial(controls: PlanControls) {
  const { plan, root, work, sync, disabled } = controls
  const recent = plan.runs.find(r => !r.version)
  const [pairs, setPairs] = useState<PlanPair[]>(() => recent?.pairs.map(({ base_period, target_period }) =>
    ({ base_period, target_period })) || [emptyPair])
  const [scope, setScope] = useState<Record<string, unknown>>(recent?.scope || {})
  const [suggested, setSuggested] = useState<PlanPair>()
  const [version, setVersion] = useState('')
  const last = version ? plan.runs.find(r => r.version === Number(version) && !r.watch_id) : recent
  const pending = last && (last.pairs.length !== pairs.length ||
    pairs.some((p, i) => p.base_period.trim() !== last.pairs[i].base_period || p.target_period.trim() !== last.pairs[i].target_period) ||
    Object.keys(scope).length !== Object.keys(last.scope).length ||
    Object.entries(scope).some(([key, value]) => String(last.scope[key]) !== String(value)))
  const change = (idx: number, values: Partial<PlanPair>) => setPairs(current =>
    current.map((p, i) => i === idx ? { ...p, ...values } : p))
  function trial() {
    void work('核对历史数据', async () => {
      if (pairs.some(p => !p.base_period.trim() || !p.target_period.trim())) throw new Error('请填写基期和目标期。')
      const period = root.grain === 'month' ? /^\d{4}-\d{2}$/ : /^\d{4}-\d{2}-\d{2}$/
      if (pairs.some(p => !period.test(p.base_period.trim()) || !period.test(p.target_period.trim()))) {
        throw new Error('请按 ' + periodLabel(root.grain) + ' 填写基期和目标期。')
      }
      if (new Set(pairs.map(p => [p.base_period.trim(), p.target_period.trim()].join('/'))).size !== pairs.length) {
        throw new Error('请移除重复的对比期间。')
      }
      const value = await plansApi.trial(plan, pairs, scope, version ? Number(version) : undefined)
      sync(value)
    })
  }
  return <div className="grid min-w-0 items-start gap-4 lg:grid-cols-[minmax(0,0.85fr)_minmax(0,1.15fr)]">
    <div className="min-w-0 space-y-4">
      <section className="space-y-3 rounded-xl border bg-panel p-4">
        <h2 className="text-sm font-semibold">历史试运行</h2>
        <p className="text-dim">按当前可用数据逐组复核。执行通过后，业务假设仍需人工核实。此操作不会发送通知。</p>
        {!!plan.versions.length && <label className="block">执行版本
          <select className="field mt-1" data-testid="plan-version" value={version} onChange={e => setVersion(e.target.value)}>
            <option value="">当前草稿</option>
            {plan.versions.map(v => <option key={v.version} value={v.version}>v{v.version} · {v.draft.title}</option>)}
          </select>
        </label>}
        <BusinessScopePicker metricKey={root.key} scope={scope} explicitAllScope={!Object.keys(scope).length}
          showTargetMode={false} onChange={value => setScope(value.scope)}
          onContextLoaded={ctx => {
            const range = ctx.date_range
            if (range?.suggested_base_period && range.suggested_target_period) setSuggested({
              base_period: range.suggested_base_period, target_period: range.suggested_target_period,
            })
          }}/>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label className="font-medium">对比期间 · {periodLabel(root.grain)}</label>
          {suggested && <button type="button" className="btn btn-xs" onClick={() => change(0, suggested)}>填入最近两期</button>}
        </div>
        {pairs.map((pair, i) => <div className="flex items-end gap-2" key={i}>
          <label className="min-w-0 flex-1">基期 {i + 1}
            <input className="field mt-1" value={pair.base_period} data-testid={'plan-base-' + i} placeholder={periodLabel(root.grain)}
              onChange={e => change(i, { base_period: e.target.value })}/>
          </label>
          <label className="min-w-0 flex-1">目标期 {i + 1}
            <input className="field mt-1" value={pair.target_period} data-testid={'plan-target-' + i} placeholder={periodLabel(root.grain)}
              onChange={e => change(i, { target_period: e.target.value })}/>
          </label>
          {pairs.length > 1 && <button type="button" className="btn" aria-label={'移除第 ' + (i + 1) + ' 组'}
            onClick={() => setPairs(pairs.filter((_, k) => k !== i))}><Trash2 size={14}/></button>}
        </div>)}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <button type="button" className="btn" data-testid="plan-add-pair" disabled={pairs.length >= 5}
            onClick={() => setPairs([...pairs, emptyPair])}><Plus size={14}/>增加一组</button>
          <button type="button" className="btn btn-primary" data-testid="plan-trial" disabled={disabled} onClick={trial}>
            <Play size={14}/>{version ? '执行正式版本' : '试运行草稿'}
          </button>
        </div>
      </section>
      {pending && <p className="text-warn">范围或期间已调整，现有结果来自上次运行。请按新选择重新执行。</p>}
      {!version && <Release {...controls} trial={recent} disabled={disabled || pending === true}/>}
    </div>
    {last ? <RunSummary run={last} root={root} selectRun={controls.selectRun}/> :
      <p className="rounded-xl border border-dashed p-10 text-center text-dim">试运行后，这里会展示两期读数、核对结果和需要人工确认的事项。</p>}
  </div>
}

export function PlanHistory(controls: PlanControls) {
  const { plan, root, review: { runId: selected }, selectRun } = controls
  const run = selected ? plan.runs.find(r => r.id === selected) : plan.runs[0]
  return <div className="grid min-w-0 items-start gap-4 lg:grid-cols-[minmax(0,0.7fr)_minmax(0,1.3fr)]">
    <div className="min-w-0 space-y-4">
      <section className="space-y-2 rounded-xl border bg-panel p-4">
        <h2 className="flex items-center gap-2 text-sm font-semibold"><History size={15}/>运行记录</h2>
        {!plan.runs.length && <p className="text-dim">试运行后可回看当时的分析结构和证据。</p>}
        {plan.runs.map(r => <button type="button" key={r.id} data-testid={'plan-run-' + r.id}
          className={clsx('block w-full rounded-lg border p-3 text-left', run?.id === r.id ? 'border-accent bg-accent-soft' : 'hover:bg-hover')}
          aria-pressed={run?.id === r.id} onClick={() => selectRun(r.id)}>
          <span className="flex justify-between gap-2"><b>{runName(r)}</b><span>{r.status === 'passed' ? '执行通过' : '已阻断'}</span></span>
          <span className="tnum mt-1 block">{r.pairs[0]?.base_period} → {r.pairs[0]?.target_period} · 共 {r.pairs.length} 组</span>
          <span className="text-2xs text-dim">{formatDateTime(r.created_at)}</span>
        </button>)}
      </section>
      <Versions {...controls}/>
    </div>
    {selected && !run && <p className="text-warn">未找到对应的运行记录，请核对访问权限或选择其他记录。</p>}
    {run && <RunSummary run={run} root={root} selectRun={selectRun}/>}
  </div>
}
