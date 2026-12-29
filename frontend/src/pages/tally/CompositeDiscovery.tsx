import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Network } from 'lucide-react'
import type { TallyAnalysisGoal, TallyAnalysisPreview, TallyPlanAnalysisRequest, TallyResultV2 } from '@agentlab/sdk'
import { actionKey, dayIn, offset, send, useJob, type Release } from './api'
import { Definition, ErrorLine, Field } from './common'
import { DiscoveryEvidence, goals } from './DiscoveryEvidence'
import { Dates, GraphResult, Instant } from './Temporal'

export function CompositeDiscovery({ releases }: { releases: Release[] }) {
  const [id, select] = useState('')
  const available = releases.filter(r => r.graph_format === 'tallygraph/2' && r.active && !r.paused)
  const release = available.find(r => r.release_id === id) ?? available[0]
  if (!release) return <div role="status" className="tg-panel">没有可用于分析的统一定义发布。</div>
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
  const job = useJob()
  const comparing = goal !== 'read'
  const discover = goal === 'multi_dim_discover'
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
  return <div className="tg-columns">
    <form className="tg-panel tg-stack tg-form" onSubmit={e => { e.preventDefault(); void plan() }}>
      <fieldset className="tg-stack" disabled={job.busy} onChange={reset}>
        <legend>分析条件</legend>
        <Field label="已发布指标"><select className="field" value={release.release_id} onChange={e => select(e.target.value)}>
          {releases.map(r => <option key={r.release_id} value={r.release_id}>{r.name} · v{r.version}</option>)}
        </select></Field>
        <Field label="分析目标"><select className="field" value={goal}
          onChange={e => { setGoal(e.target.value as TallyAnalysisGoal['goal']); setGroups([]) }}>
          {Object.entries(goals).filter(([k]) => k !== 'restate').map(([k, label]) =>
            <option key={k} value={k}>{label}</option>)}
        </select></Field>
        <Dates name="本期" period={period} update={setPeriod} />
        {comparing && <Dates name="参照期" period={reference} update={setReference} />}
        {release.supports_as_of && <Instant label="知识时点（选填）" value={at} onChange={setAt} />}
        {axes.length > 0 && <div className="tg-stack">
          <p>公共维度 · 留空时按目标自动选择</p>
          <div className="tg-line">{axes.map(a => <label key={a.term_id} className="tg-pick">
            <input type="checkbox" checked={groups.includes(a.term_id)}
              disabled={groups.length >= 8 && !groups.includes(a.term_id)}
              onChange={e => setGroups(e.target.checked ? [...groups, a.term_id] : groups.filter(g => g !== a.term_id))} />
            {a.label}
          </label>)}</div>
        </div>}
        {discover && <Field label="最多检查的候选数"><input className="field" type="number"
          min={3} max={20000} value={limit || ''} required onChange={e => setLimit(Number(e.target.value))} /></Field>}
        <Field label="尝试复用本人原件（选填）"><input className="field" value={prior}
          placeholder="填写同一发布的原件编号" onChange={e => setPrior(e.target.value)} /></Field>
        <button type="submit" className="btn" disabled={job.busy}>预览分析计划</button>
        {preview && !result && <button type="button" disabled={!ready} className="btn btn-primary"
          onClick={() => void execute(preview)}>确认并执行</button>}
        <ErrorLine message={job.error} />
      </fieldset>
    </form>
    <div className="tg-stack">
      {result ? <>
        <Link className="tg-link" to={'/tally/records/' + result.id}>查看原件与离线复核</Link>
        <GraphResult value={result} release={release} />
      </> : preview ? <DiscoveryEvidence value={preview.plan} preview /> :
        <section className="tg-panel tg-stack">
          <div className="tg-line"><Network size={19} aria-hidden /><h2>分析计划与多维排查</h2></div>
          <p>预览会核对授权和固定版本，列出可用维度与排除原因。确认后才会读取业务数据。</p>
          <Definition release={release} />
        </section>}
    </div>
  </div>
}
