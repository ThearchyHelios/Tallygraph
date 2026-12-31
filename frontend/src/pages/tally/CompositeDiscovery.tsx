import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight, ListChecks, Network } from 'lucide-react'
import type { TallyAnalysisGoal, TallyAnalysisPreview, TallyPlanAnalysisRequest, TallyResultV2 } from '@agentlab/sdk'
import { actionKey, dayIn, offset, send, useJob, type Release } from './api'
import { Definition, ErrorLine, Field } from './common'
import { DateRangePresets, EmptyState, StatusPill } from './ui/primitives'
import { DiscoveryEvidence, goals } from './DiscoveryEvidence'
import { Dates, GraphResult, Instant } from './Temporal'

export function CompositeDiscovery({ releases }: { releases: Release[] }) {
  const [id, select] = useState('')
  const available = releases.filter(r => r.graph_format === 'tallygraph/2' && r.active && !r.paused)
  const release = available.find(r => r.release_id === id) ?? available[0]
  if (!release) return <EmptyState icon={<Network size={20} />} title="没有可用于分析的统一定义发布。" />
  return <Explorer key={release.release_id} release={release} releases={available} select={select} />
}

type Selection = { plan: TallyAnalysisPreview; body: TallyPlanAnalysisRequest; key: string }
function Explorer({ release, releases, select }: { release: Release; releases: Release[]; select: (id: string) => void }) {
  const end = release.calendar.closed_through ? offset(release.calendar.closed_through, 1) : dayIn(release.calendar.zone)
  const [period, setPeriod] = useState({ start: offset(end, -1), end })
  const [reference, setReference] = useState({ start: offset(end, -2), end: offset(end, -1) })
  const [goal, setGoal] = useState<TallyAnalysisGoal['goal']>('multi_dim_discover')
  const [at, setAt] = useState('')
  const [prior, setPrior] = useState('')
  const [limit, setLimit] = useState(2000)
  const [groups, setGroups] = useState<string[]>([])
  const [axes, setAxes] = useState<TallyAnalysisPreview['axis_discovery']['common_axes']>([])
  const [preview, setPreview] = useState<Selection>()
  const [result, show] = useState<TallyResultV2>()
  const output = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (preview || result) {
      output.current?.focus({ preventScroll: true })
      output.current?.scrollIntoView?.({ block: 'start' })
    }
  }, [preview, result])
  const job = useJob()
  const comparing = goal !== 'read'
  const discover = goal === 'multi_dim_discover'
  // Dates uses an exclusive end. Never overwrite a custom comparison when selecting a preset.
  const days = (Date.parse(period.end) - Date.parse(period.start)) / 86_400_000
  const previousStart = offset(period.start, -days)
  const steps = preview?.plan.analysis_plan.selected_steps ?? []
  const ready = steps.some(s => s.operation === 'C01') && (!comparing || steps.some(s => s.operation === 'C04'))
    && (!discover || steps.some(s => s.operation === 'C08')) && (!groups.length || steps.some(s => s.operation === 'C02'))
  const reset = () => { setPreview(undefined); show(undefined); job.clear() }
  const plan = () => job.run(async () => {
    const body: TallyPlanAnalysisRequest = {
      request: { release_id: release.release_id, period, query_budget: 64, ...(comparing && { reference_period: reference }),
        ...(at && { as_of: new Date(at).toISOString() }) },
      goal: { goal, groups, comparing, allow_auto_axis: true },
      ...(prior.trim() && { reuse_record_ids: [prior.trim()] }),
    }
    const plan = await send<TallyAnalysisPreview>('/v2/plan-analysis', body)
    setAxes(plan.axis_discovery.common_axes)
    setPreview({ plan, body, key: actionKey() })
    show(undefined)
  })
  const execute = (chosen: Selection) => job.run(async () => {
    const value = await send<TallyResultV2>(discover ? '/v2/discover' : '/v2/execute', {
      ...chosen.body, key: chosen.key, plan_id: chosen.plan.plan_id,
      ...(discover && { search: { max_candidates: limit }, cancellation_budget: 1 }),
    })
    show(value)
  })
  return <div className="tg-columns tg-workbench">
    <form className="tg-panel tg-form tg-workform" aria-label="分析条件" onSubmit={e => { e.preventDefault(); void plan() }}>
      <fieldset className="tg-stack" disabled={job.busy} onChange={reset}>
        <legend className="sr-only">分析条件</legend>
        <fieldset className="tg-query-section">
          <legend><span aria-hidden>1</span>指标与分析目标</legend>
          <Field label="已发布指标"><select className="field" value={release.release_id} onChange={e => select(e.target.value)}>
            {releases.map(r => <option key={r.release_id} value={r.release_id}>{r.name} · v{r.version}</option>)}
          </select></Field>
          <Field label="分析目标"><select className="field" value={goal}
            onChange={e => { setGoal(e.target.value as TallyAnalysisGoal['goal']); setGroups([]) }}>
            {Object.entries(goals).filter(([k]) => k !== 'restate').map(([k, label]) =>
              <option key={k} value={k}>{label}</option>)}
          </select></Field>
        </fieldset>
        <fieldset className="tg-query-section">
          <legend><span aria-hidden>2</span>时间窗口</legend>
          <Dates name="本期" period={period} update={setPeriod} />
          <DateRangePresets anchorEnd={period.end} onSelect={value => { reset(); setPeriod(value) }} />
          {comparing && <>
            <Dates name="参照期" period={reference} update={setReference} />
            {days > 0 && (reference.start !== previousStart || reference.end !== period.start) &&
              <button type="button" className="tg-link" onClick={() => {
                reset()
                setReference({ start: previousStart, end: period.start })
              }}>使用前一等长期间</button>}
          </>}
        </fieldset>
        {(discover || axes.length > 0) && <fieldset className="tg-query-section">
          <legend><span aria-hidden>3</span>分析范围</legend>
          {axes.length > 0 && <fieldset className="tg-toggles">
            <legend>公共维度 · 留空时按目标自动选择</legend>
            {axes.map(a => <label key={a.term_id}>
              <input type="checkbox" checked={groups.includes(a.term_id)}
                disabled={groups.length >= 8 && !groups.includes(a.term_id)}
                onChange={e => setGroups(e.target.checked ? [...groups, a.term_id] : groups.filter(g => g !== a.term_id))} />
              {a.label}
            </label>)}
          </fieldset>}
          {discover && <Field label="最多检查的候选数"><input className="field" type="number"
            min={3} max={20000} value={limit || ''} required onChange={e => setLimit(Number(e.target.value))} /></Field>}
        </fieldset>}
        <details className="tg-details tg-advanced">
          <summary>复用本人原件{release.supports_as_of && '与知识时点'} <StatusPill>{prior.trim() || at ? '已设置' : '选填'}</StatusPill></summary>
          <div className="tg-stack">
            <Field label="尝试复用本人原件（选填）"><input className="field" value={prior}
              placeholder="填写同一发布的原件编号" onChange={e => setPrior(e.target.value)} /></Field>
            {release.supports_as_of && <Instant label="知识时点（选填）" value={at} onChange={setAt} />}
          </div>
        </details>
        {(!preview || result) && <ErrorLine message={job.error} />}
        <div className="tg-preview-action">
          <button type="submit" className={preview && !result ? 'btn' : 'btn btn-primary'} disabled={job.busy}>
            <ListChecks size={15} aria-hidden />预览分析计划
          </button>
        </div>
      </fieldset>
    </form>
    <div className="tg-stack tg-preview" ref={output} tabIndex={-1} role="group" aria-label="分析计划与结果">
      {job.busy && <p className="tg-meta" role="status">正在处理…</p>}
      {result ? <>
        <Link className="tg-link" to={'/tally/records/' + result.id}>查看原件与离线复核</Link>
        <GraphResult value={result} release={release} />
      </> : preview ? <>
        <DiscoveryEvidence value={preview.plan} preview />
        <div className="tg-action-bar">
          {!ready && <p className="tg-warn">当前计划缺少分析所需的步骤，请调整条件后重新预览。</p>}
          <ErrorLine message={job.error} />
          <button type="button" disabled={!ready || job.busy} className="btn btn-primary"
            onClick={() => void execute(preview)}><ArrowRight size={15} aria-hidden />确认并执行</button>
        </div>
      </> : <>
        <section className="tg-panel tg-preview-guide">
          <Network size={22} aria-hidden />
          <div>
            <h2>分析计划与多维排查</h2>
            <p>预览分析计划，核对授权、固定版本引用和可用维度。确认计划后才会读取业务数据。</p>
          </div>
        </section>
        <Definition release={release} />
      </>}
    </div>
  </div>
}
