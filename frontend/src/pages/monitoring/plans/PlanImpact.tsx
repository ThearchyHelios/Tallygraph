import type { PlanImpact } from '../../../api/attributionPlans'

export function ImpactSummary({ impact, version }: { impact: PlanImpact; version: number | null }) {
  return <div className="space-y-3 break-words rounded-lg border bg-elev p-3" data-testid="plan-impact-summary">
    <div className="space-y-1">
      <h3 className="font-semibold">与{version ? '正式版 v' + version : '已保存草稿'}相比</h3>
      {impact.changes.length ? impact.changes.map((line, i) => <p key={i}>{line}</p>) : <p>没有调整。</p>}
    </div>
    {!!impact.changes.length && impact.change_policy && <p>{impact.change_policy.consequence}</p>}
    {!!impact.metrics.length && <p>涉及指标　{impact.metrics.join('、')}</p>}
    <div className="space-y-1">
      <h3 className="font-semibold">关联监控 · {impact.watches.length} 条</h3>
      {impact.watches.map(w => <p key={w.watch_id}>{w.name} v{w.watch_version} → 方案 v{w.version}</p>)}
      {!!impact.watches.length && <p className="text-dim">新版本发布后，已有监控仍使用关联时选定的版本。可在「历史与发布」里逐一调整。</p>}
    </div>
    {impact.issues.map((issue, i) => <p key={i} className="text-warn">{issue}</p>)}
    <p className="text-dim">这里仅检查方案结构和指标关联。保存后仍需试运行并核对实际数据。</p>
  </div>
}
