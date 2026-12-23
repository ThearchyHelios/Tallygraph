import { Link } from 'react-router-dom'
import { planPath, plansApi, plansPath } from '../../../api/attributionPlans'
import type { AttributionPlan } from '../../../api/attributionPlans'
import { getWatchDefinition, type WatchDefinition } from '../../../api/watchDefinition'

const unavailable = '该口径无法用于当前归因方案。请返回指标目录重新选择，并确认有权限使用已启用的日、周或月指标。'

export async function readPlans(planId?: string, definitionRef?: string) {
  if (definitionRef !== undefined && !definitionRef) throw new Error(unavailable)
  const [catalog, list, current, selected] = await Promise.all([
    plansApi.catalog(), plansApi.list(),
    planId && !definitionRef ? plansApi.detail(planId) : undefined,
    definitionRef ? getWatchDefinition(definitionRef) : undefined,
  ])
  if (!definitionRef) return {catalog, plans: list.plans, current, selected: undefined}
  // A name is not an identity. Only request a draft after confirming its owner-scoped listing.
  const metric = catalog.metrics.find(m => m.key === selected?.metric_key && m.edition === selected.edition)
  if (!metric || !selected) throw new Error(unavailable)
  const plans = list.plans.filter(plan => plan.metric_key === metric.key)
  if (planId && !plans.some(plan => plan.id === planId)) throw new Error(unavailable)
  const resolved = planId ? await plansApi.detail(planId) : undefined
  if (resolved && (resolved.id !== planId || resolved.metric_key !== metric.key)) throw new Error(unavailable)
  return {catalog, plans, current: resolved, selected}
}

export function PlanEntry({selected, definitionRef, plans, requirement, choosing, start}: {
  selected: WatchDefinition; definitionRef: string; plans: AttributionPlan[]; requirement: string
  choosing: boolean; start: () => void
}) {
  const query = '?definition=' + encodeURIComponent(definitionRef)
  return <section className="space-y-3 rounded-xl border bg-panel p-4" aria-label="指定指标的归因方案">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold text-sm">{[selected.name, selected.caption, '版本 ' + selected.edition].filter(Boolean).join(' · ')}</h2>
      {!choosing && !!plans.length &&
        <Link className="btn btn-sm" data-testid="plan-choices" to={plansPath + query} state={{requirement}}>重新选择方案</Link>}
    </div>
    {choosing ? <>
      <p>此指标有 {plans.length} 份可用方案。请选择要调整的方案，也可以单独新建。</p>
      <div data-testid="plan-choice" className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        {plans.map(p => <Link key={p.id} data-testid={'plan-choose-' + p.id}
          className="space-y-1 rounded-lg border bg-elev p-3 hover:border-accent"
          to={planPath(p.id) + query} state={{requirement}}>
          <span className="font-semibold">{p.draft.title}</span>
          <p className="text-dim">{p.draft.objective || '未填写目标'}</p>
          <p>{p.active_version ? '已发布版本 ' + p.active_version : '未发布'} · {p.draft.nodes.length} 个分析项</p>
        </Link>)}
      </div>
      <button type="button" className="btn" data-testid="plan-separate" onClick={start}>单独新建方案</button>
    </> : <p className="text-dim">
      {requirement && '已将原话填入归因助手，核对后再请求建议。'}保存只更新草稿，试运行和发布需在方案中单独确认。
    </p>}
  </section>
}
