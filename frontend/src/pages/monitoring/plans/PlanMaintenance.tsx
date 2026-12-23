import { useState } from 'react'
import { plansApi, type PlanDocument, type PlanImpact } from '../../../api/attributionPlans'
import { PlanAssistant, PlanChanges } from './PlanAssistant'
import { ImpactSummary } from './PlanImpact'
import type { PlanControls } from './PlanRuns'
import { checkDraft } from './tree'

export function PlanMaintenance({ plan, draft, apply, work, metrics, root }: PlanControls & {
  draft: PlanDocument; apply: (proposal: PlanDocument) => void
}) {
  const [preview, setPreview] = useState<{ signature: string; impact: PlanImpact }>()
  const signature = JSON.stringify([plan.revision, draft])
  const baseline = plan.versions.find(v => v.version === plan.active_version)?.draft ?? plan.draft
  function compare() {
    void work('核对涉及的指标和监控', async () => {
      checkDraft(draft)
      setPreview({ signature, impact: await plansApi.impact(plan, draft) })
    })
  }

  return <div className="grid min-w-0 items-start gap-4 lg:grid-cols-2">
    <section className="min-w-0 space-y-3 rounded-xl border bg-panel p-4">
      <h2 className="text-sm font-semibold">当前草稿的调整</h2>
      <p className="text-dim">包括本页尚未保存的编辑。对照{plan.active_version ? '正式版 v' + plan.active_version : '已保存草稿'}核对变化。</p>
      <PlanChanges before={baseline} after={draft} metrics={metrics} root={root}/>
      <button type="button" className="btn" data-testid="plan-impact" onClick={compare}>检查草稿影响</button>
      {preview?.signature === signature && <ImpactSummary impact={preview.impact} version={plan.active_version}/>}
    </section>
    <PlanAssistant plan={plan} root={root} metrics={metrics} draft={draft} apply={apply} work={work} purpose="revision"/>
  </div>
}
