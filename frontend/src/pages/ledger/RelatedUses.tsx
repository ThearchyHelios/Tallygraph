import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { planPath } from '../../api/attributionPlans'
import type { BusinessDefinition } from '../../api/businessDefinitions'
import { useVersionUsage, VersionUsageLine } from '../../canvas/versionUsage'
import { WatchStateBadge } from '../monitoring/MonitoringCharts'

/** The directory returns only destinations the signed-in account can open. */
export function RelatedUses({item, workflowId, children}: {item: BusinessDefinition; workflowId?: string; children?: ReactNode}) {
  const {impact, related} = item
  const usage = useVersionUsage(workflowId ?? '', workflowId ? Number(item.edition) : null)
  const hasLinks = related && (related.watches.length || related.plans.length || related.metrics.length)
  if (!impact && !hasLinks) return null
  return <div className="space-y-1.5 border-t pt-2" data-definition-uses="">
    <h3 className="font-medium">哪些地方在用</h3>
    <div className="text-dim">
      {usage ? <>以下使用情况涵盖同一工作流版本内的全部口径。<VersionUsageLine usage={usage} /></>
        : impact?.scope === 'restricted' && hasLinks ? '仅展示你有权查看的关联项，全部影响范围请向维护者确认。'
        : children}
    </div>
    <RelatedLinks item={item} />
  </div>
}

export function RelatedLinks({item}: {item: BusinessDefinition}) {
  const {impact, related} = item
  if (!related) return impact?.scope === 'metric' && (impact.plans || impact.metrics || impact.watches)
    ? <p className="text-dim">关联项不在当前可查看范围内，变更前请联系维护者核对。</p> : null
  const hasLinks = !!(related.watches.length || related.plans.length || related.metrics.length)
  return <>
    {hasLinks && <ul className="max-h-52 divide-y overflow-y-auto rounded-md border" aria-label="可查看的关联项">
      {related.watches.map(watch => <li key={'watch:' + watch.id}>
        <Link className="flex flex-wrap items-center gap-1.5 px-2 py-1.5 hover:bg-hover"
              to={'/monitoring/watches?watch=' + encodeURIComponent(watch.id)}>
          <span className="font-medium text-[var(--accent)]">监控 · {watch.name}</span>
          <WatchStateBadge state={watch.state} />
          {watch.active_edition != null ? (
            <span className={watch.active_edition !== Number(item.edition) ? 'text-warn' : 'text-dim'}>
              生效配置引用指标版本 {watch.active_edition}
              {watch.active_edition !== Number(item.edition) && '，与当前版本不同'}
              {!watch.draft && '，草稿已改用其他指标'}
            </span>
          ) : <span className="text-dim">仅草稿引用此指标</span>}
        </Link>
      </li>)}
      {related.plans.map(plan => <li key={'plan:' + plan.id}>
        <Link className="block px-2 py-1.5 hover:bg-hover" to={planPath(plan.id)}>
          <span className="font-medium text-[var(--accent)]">归因方案 · {plan.name}</span>
          <span className="ml-2 text-dim">{plan.active_version ? '已发布版本 ' + plan.active_version : '草稿'}</span>
        </Link>
      </li>)}
      {related.metrics.map(other => <li key={other.ref}>
        <Link className="block px-2 py-1.5 text-[var(--accent)] hover:bg-hover" to={'/metrics?ref=' + encodeURIComponent(other.ref)}>
          关联指标 · {other.name} · {other.caption} · 版本 {other.edition}
        </Link>
      </li>)}
    </ul>}
    {impact?.scope === 'metric' && ((impact.watches ?? 0) > related.watches.length ||
      (impact.plans ?? 0) > related.plans.length || (impact.metrics ?? 0) > related.metrics.length) &&
      <p className="text-dim">部分引用不在当前可查看范围内。变更前请联系维护者一并核对。</p>}
  </>
}
