import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Link2, RotateCcw, Send } from 'lucide-react'
import { plansApi, type PlanRun } from '../../../api/attributionPlans'
import { confirmDialog, promptDialog, toast } from '../../../components/ui'
import { formatDateTime } from '../../../lib/format'
import { PlanChanges } from './PlanAssistant'
import type { PlanControls } from './PlanRuns'

export function Release({ plan, trial, disabled, root, metrics, work, sync }: PlanControls & { trial?: PlanRun }) {
  const [reason, setReason] = useState('')
  const active = plan.versions.find(v => v.version === plan.active_version)
  const ran = trial?.pairs.some(pair => pair.results.some(r => r.status === 'verified' || r.status === 'pending'))
  const ready = !disabled && trial?.current && trial.status === 'passed' && ran && !plan.issues.length
  function publish() {
    void work('发布方案', async () => {
      const value = await plansApi.publish(plan, reason.trim())
      setReason('')
      sync(value)
      toast.ok('已发布归因方案 v' + value.active_version)
    })
  }
  return <section className="space-y-3 rounded-xl border bg-panel p-4">
    <h2 className="text-sm font-semibold">发布新版本</h2>
    {active && <details>
      <summary className="mb-2 cursor-pointer">对比正式版本 v{active.version}</summary>
      <PlanChanges before={active.draft} after={plan.draft} root={root} metrics={metrics}/>
    </details>}
    {trial && !trial.current && <p className="text-warn">最近一次草稿试运行与当前方案或口径不一致。请重新试运行，不能使用更早的结果发布。</p>}
    {trial?.current && trial.status === 'blocked' && <p className="text-warn">最近一次草稿试运行有阻断项，请解决后再试运行。</p>}
    {trial?.current && trial.status === 'passed' && !ran && <p className="text-warn">
      全部期间都没有触发分析步骤。请补充满足条件的期间后重新试运行，当前不能发布。
    </p>}
    <p className="text-dim">{ready ? '发布后可在「历史与发布」中关联监控。原有的监控版本不会自动切换。' :
      '请先保存草稿，解决阻断项并完成一次通过的草稿试运行。'}</p>
    <label className="block">发布说明
      <input className="field mt-1" placeholder="说明核对结果和本次调整" maxLength={300}
        data-testid="plan-reason" value={reason} onChange={e => setReason(e.target.value)}/>
    </label>
    <button type="button" className="btn btn-primary" data-testid="plan-publish" disabled={!ready || !reason.trim()} onClick={publish}>
      <Send size={14}/>发布正式版本
    </button>
  </section>
}

export function Versions({ plan, root, metrics, work, sync, watches, disabled }: PlanControls) {
  const [version, setVersion] = useState<number>()
  const [watchId, setWatchId] = useState('')
  const available = watches.filter(w => w.metric_key === root.key)
  const watch = available.find(w => w.id === watchId)
  const target = plan.versions.find(v => v.version === (version || plan.active_version))
  if (!target) return <p className="rounded-xl border border-dashed p-4 text-dim">草稿试运行通过后，可在试运行页面发布第一个版本。</p>
  async function rollback() {
    const reason = await promptDialog({
      title: `按 v${target!.version} 回滚？`, label: '回滚说明',
      body: '回滚会替换已保存的草稿并创建新的正式版本。历史记录和监控关联保持不变。',
      validate: value => value.trim().length > 300 ? '说明不能超过 300 字。' : null,
      confirmLabel: '确认回滚',
    })
    if (!reason?.trim()) return
    await work('回滚方案', async () => {
      const value = await plansApi.rollback(plan, target!.version, reason.trim())
      sync(value)
      setVersion(undefined)
      toast.ok('已回滚并发布 v' + value.active_version)
    })
  }
  function bind(watchId: string, watchVersion: number, planVersion: number | null) {
    void work('更新监控关联', async () => {
      if (planVersion == null && !(await confirmDialog({
        title: '解除这条监控的归因关联？', body: '仅解除归因方案，原监控的调度设置保持不变。', confirmLabel: '解除关联',
      }))) return
      const value = await plansApi.bind(plan, watchId, watchVersion, planVersion)
      sync(value)
      setWatchId('')
      toast.ok(planVersion ? '已关联监控' : '已解除监控关联')
    })
  }
  return <>
    <section className="min-w-0 space-y-3 rounded-xl border bg-panel p-4">
      <h2 className="text-sm font-semibold">已发布版本</h2>
      <select className="field" aria-label="已发布方案版本" data-testid="plan-history-version" value={target.version}
        onChange={e => setVersion(Number(e.target.value))}>
        {plan.versions.map(v => <option key={v.version} value={v.version}>
          v{v.version} · {v.draft.title}{v.version === plan.active_version ? '（当前）' : ''}
        </option>)}
      </select>
      <p className="break-words">{target.reason}</p>
      <p className="text-dim">{formatDateTime(target.created_at)}</p>
      <details>
        <summary className="mb-2 cursor-pointer">与当前草稿对比</summary>
        <PlanChanges before={target.draft} after={plan.draft} root={root} metrics={metrics}/>
      </details>
      {target.version !== plan.active_version && <button type="button" disabled={disabled}
        className="btn" data-testid={'plan-rollback-' + target.version} onClick={() => void rollback()}>
        <RotateCcw size={14}/>回滚至 v{target.version}
      </button>}
    </section>
    <section className="space-y-3 rounded-xl border bg-panel p-4">
      <h2 className="flex items-center gap-2 text-sm font-semibold"><Link2 size={16}/>关联监控</h2>
      <p className="text-dim">选择同一主指标的监控并固定方案版本。监控或方案升级后，请重新核对关联。</p>
      {plan.bindings.map(binding => <div key={binding.watch_id} className="flex flex-wrap items-center gap-1.5 rounded-lg border p-2">
        <span className="min-w-0 flex-1 break-words">
          {available.find(w => w.id === binding.watch_id)?.name || '已有监控'} v{binding.watch_version} → 方案 v{binding.version}
          {available.find(w => w.id === binding.watch_id)?.version !== binding.watch_version &&
            <span className="block text-warn">监控版本已变化或暂不可用，请重新核对关联。</span>}
        </span>
        <button type="button" className="btn btn-xs" disabled={disabled}
          onClick={() => bind(binding.watch_id, binding.watch_version, null)}>解除关联</button>
      </div>)}
      {available.length ? <>
        <select className="field" aria-label="选择监控" data-testid="plan-watch" value={watchId} onChange={e => setWatchId(e.target.value)}>
          <option value="">选择监控</option>
          {available.map(w => <option key={w.id} value={w.id}>{w.name} · v{w.version}</option>)}
        </select>
        {watch && plan.bindings.some(b => b.watch_id === watch.id) && <p className="text-warn">确认关联后会替换该监控原先使用的方案版本。</p>}
        <button type="button" className="btn" data-testid="plan-bind" disabled={disabled || !watch}
          onClick={() => watch && bind(watch.id, watch.version, target.version)}>关联方案 v{target.version}</button>
      </> : <Link className="btn" to="/monitoring/watches">前往创建指标跟踪</Link>}
    </section>
  </>
}
