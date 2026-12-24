import { Link } from 'react-router-dom'
import { plansPath } from '../../api/attributionPlans'
import type { BusinessDefinition } from '../../api/businessDefinitions'
import { useAtLeast } from '../../store/auth'
import { modelingMetricLink } from '../modeling/metricTarget'
import { RelatedUses } from './RelatedUses'
import { Impact } from './DefinitionMaintenance'

export function DefinitionOverview({item, label, edit, choose}: {
  item: BusinessDefinition; label: string; edit: () => void; choose?: (item: BusinessDefinition) => void
}) {
  const builder = useAtLeast('builder')
  const management = builder ? item.management : undefined
  const ref = encodeURIComponent(item.ref)
  const rules = [item.inclusion, item.calculation, item.date_basis, item.grain].filter(Boolean)
  return <section data-definition-actions="" className="space-y-3 rounded-lg border bg-panel p-3 text-xs leading-relaxed [overflow-wrap:anywhere]">
    <div className="space-y-1">
      <h2 className="text-base font-semibold">{item.name}{item.unit && '（' + item.unit + '）'}</h2>
      <p className="text-dim">{label}</p>
      {item.definition && <p>{item.definition}</p>}
      {rules.length > 0 && <p>{rules.join(' · ')}</p>}
      <p className="text-dim" data-definition-owner="">业务负责人 · {item.owner || '待补充'}</p>
    </div>
    <div className="flex flex-wrap items-center gap-2">
      {choose && <button className="btn btn-sm btn-primary" data-use-definition={item.kind} type="button"
                         onClick={() => choose(item)}>用这份口径提问</button>}
      {item.can_monitor && <Link className="btn btn-sm" to={'/monitoring/watches?create=1&definition=' + ref}>
        新建监控
      </Link>}
      {builder && item.can_plan && <Link className="btn btn-sm" to={plansPath + '?definition=' + ref}>设置归因方案</Link>}
    </div>
    <RelatedUses item={item} workflowId={management && 'workflow_id' in management ? management.workflow_id : undefined}>
      {item.impact && <Impact impact={item.impact} />}
    </RelatedUses>
    <div className="space-y-1.5 border-t pt-2">
      <h3 className="font-medium">维护与修订记录</h3>
      <p className="text-dim">{item.can_publish_guidance ? '可审核和发布业务说明' : '可提出业务说明修改建议'}。在维护口径中查看修改原因和历史修订。</p>
      <div className="flex flex-wrap items-center gap-2">
        <button className="btn btn-xs" type="button" onClick={edit}>维护口径</button>
        {management && ('workspace_id' in management
          ? <Link className="btn btn-xs" to={modelingMetricLink(management.workspace_id, {
              key: management.metric_key, version: Number(item.edition),
            })}>前往建模维护</Link>
          : 'workflow_id' in management
            ? <Link className="btn btn-xs" to={'/studio/' + encodeURIComponent(management.workflow_id)}>打开原工作流</Link>
            : <Link className="btn btn-xs" to={'/ledger/calibers?' + new URLSearchParams({
                metric: management.metric_id, version: item.edition,
              })}>管理指标卡片</Link>)}
        <Link className="btn btn-xs" to={'/metrics?action=request&ref=' + ref}>申请停用或删除</Link>
      </div>
      {management && 'workflow_id' in management && (
        <p className="text-dim">原工作流打开的是编辑草稿。请核对当前发布版本，修改计算后需重新发布。</p>
      )}
    </div>
  </section>
}
