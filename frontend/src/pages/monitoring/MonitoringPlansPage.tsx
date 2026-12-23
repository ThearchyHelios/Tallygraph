import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { Plus, Save } from 'lucide-react'
import { planPath, plansApi, plansPath } from '../../api/attributionPlans'
import type { AttributionPlan, PlanCatalog, PlanDocument } from '../../api/attributionPlans'
import type { WatchDefinition } from '../../api/watchDefinition'
import { PlanEntry, readPlans } from './plans/PlanEntry'
import { ApiError } from '../../api/http'
import { Spinner, confirmDialog, toast } from '../../components/ui'
import { canLeave, leavePass, useLeaveGuard } from '../../lib/leave'
import { atLeast, useAuth } from '../../store/auth'
import { MonitoringLayout } from './MonitoringLayout'
import { PlanAssistant, type Work } from './plans/PlanAssistant'
import { PlanHistory, PlanTrial } from './plans/PlanRuns'
import { PlanFeedbackPanel } from './plans/PlanFeedback'
import { PlanMaintenance } from './plans/PlanMaintenance'
import { PlanEditor } from './plans/PlanEditor'
import { checkDraft, metricLabel } from './plans/tree'

const tabs = { editor: '编辑方案', trial: '试运行', history: '历史与发布', maintenance: '调整与影响', feedback: '核实与反馈' }
const blank: PlanDocument = { title: '', objective: '', nodes: [] }
const titleFor = (name: string) => (name + '变化分析').slice(0, 100)

export function MonitoringPlansPage() {
  const me = useAuth(s => s.me)
  const location = useLocation()
  const [params] = useSearchParams()
  const refs = params.getAll('definition')
  const definitionRef = !refs.length ? undefined : refs.length === 1 && !params.has('run') ? refs[0] : ''
  const requirement = definitionRef && typeof location.state?.requirement === 'string' ? location.state.requirement : ''
  if (!me) return <Spinner />
  if (!atLeast(me, 'builder')) return <Navigate to="/monitoring" replace />
  const entry = definitionRef === undefined ? null : [definitionRef, location.key, location.pathname]
  return <PlanWorkspace key={JSON.stringify([me.mode, me.role, me.username, me.groups, entry])}
    definitionRef={definitionRef} requirement={requirement}/>
}

function PlanWorkspace({ definitionRef, requirement }: {definitionRef?: string; requirement: string}) {
  const scoped = definitionRef !== undefined
  const [selected, setSelected] = useState<WatchDefinition>()
  const { planId } = useParams()
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const reportRun = params.get('run') || undefined
  const [tab, setTab] = useState<keyof typeof tabs>('editor')
  const [review, setReview] = useState({ runId: '', nodeId: '' })
  const [plans, setPlans] = useState<AttributionPlan[]>([])
  const [catalog, setCatalog] = useState<PlanCatalog>()
  const [plan, setPlan] = useState<AttributionPlan>()
  const [metricKey, setMetricKey] = useState('')
  const [draft, setDraft] = useState<PlanDocument>(blank)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [hidden, setHidden] = useState(document.hidden)
  const [checking, setChecking] = useState(false)
  const [resetKey, setResetKey] = useState(0)
  const serial = useRef(0)
  const justCreated = useRef('')
  const original = plan?.draft ?? (selected && metricKey ? {...blank, title: titleFor(selected.name)} : blank)
  const dirty = JSON.stringify(original) !== JSON.stringify(draft)
  const previousPlan = useRef(plan)
  previousPlan.current = plan
  useLeaveGuard(dirty || !!busy, async () => {
    if (busy) {
      toast.info('正在' + busy + '，请稍候。')
      return false
    }
    return confirmDialog({
      title: '放弃未保存的方案修改？', body: '离开后，本次编辑和当前对话将丢失。',
      confirmLabel: '放弃修改', cancelLabel: '继续编辑', danger: true,
    })
  }, { blocks: (next, current) => !next || next.pathname !== current.pathname || next.search !== current.search })

  const reset = useCallback((value?: AttributionPlan, start?: WatchDefinition) => {
    setPlan(value)
    setMetricKey(value?.metric_key || start?.metric_key || '')
    setDraft(value?.draft || (start ? {...blank, title: titleFor(start.name)} : blank))
    setConflict(false)
    setTab(reportRun && value ? 'history' : 'editor')
    setReview({ runId: reportRun || '', nodeId: '' })
    setResetKey(key => key + 1)
  }, [reportRun])

  const refresh = useCallback(async (preserve: boolean) => {
    const sequence = ++serial.current
    setChecking(true)
    setError('')
    try {
      const data = await readPlans(planId, definitionRef)
      const {catalog: options, current} = data
      if (sequence !== serial.current) return
      setCatalog(options)
      setPlans(data.plans)
      setSelected(data.selected)
      if (!preserve || (!previousPlan.current && current)) reset(current, !data.plans.length ? data.selected : undefined)
      else if (current) {
        const changed = previousPlan.current?.revision !== current.revision
        if (!changed) setPlan(current)
        setConflict(changed)
      }
    } catch (e) {
      if (sequence !== serial.current) return
      if (!preserve || definitionRef !== undefined || (e instanceof ApiError && [401, 403, 404].includes(e.status))) {
        reset()
        setCatalog(undefined)
        setSelected(undefined)
        setPlans([])
      }
      setError(e instanceof Error ? e.message : '暂时无法加载归因方案。')
    } finally {
      if (sequence === serial.current) setChecking(false)
    }
  }, [planId, reset, definitionRef])

  useEffect(() => {
    if (!planId || justCreated.current !== planId) {
      reset()
      void refresh(false)
    }
    justCreated.current = ''
    const change = () => {
      setHidden(document.hidden)
      if (!document.hidden) void refresh(true)
    }
    document.addEventListener('visibilitychange', change)
    return () => {
      serial.current++
      document.removeEventListener('visibilitychange', change)
    }
  }, [planId, refresh, reset])

  const work: Work = async (label, run) => {
    if (busy) return
    setBusy(label)
    setError('')
    try {
      await run()
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) await refresh(true)
      if (e instanceof ApiError && [401, 403, 404].includes(e.status)) {
        await refresh(true)
      }
      setError(e instanceof Error ? e.message : '操作未完成，请稍后重试。')
    } finally {
      setBusy('')
    }
  }

  function selectRun(runId: string, nodeId = '') {
    setReview({ runId, nodeId })
    if (nodeId) setTab('feedback')
  }

  function sync(saved: AttributionPlan) {
    if (saved.runs[0]?.id !== plan?.runs[0]?.id) selectRun(saved.runs[0]?.id || '')
    setPlan(saved)
    setDraft(saved.draft)
    setPlans(previous => [saved, ...previous.filter(p => p.id !== saved.id)])
    setConflict(false)
  }

  function save() {
    void work('保存草稿', async () => {
      checkDraft(draft)
      const saved = plan
        ? await plansApi.save(plan.id, plan.revision, draft, definitionRef)
        : await plansApi.create(metricKey, draft, definitionRef)
      sync(saved)
      if (!plan || scoped) {
        justCreated.current = saved.id
        navigate(planPath(saved.id), leavePass({ replace: true }))
      }
      toast.ok('已保存方案草稿')
    })
  }

  async function reload() {
    if (dirty && !(await canLeave())) return
    void refresh(false)
  }

  async function chooseMetric(key: string) {
    if (metricKey && !(await confirmDialog({
      title: '更换主指标？', body: '更换后将清空当前结构、对话和已上传材料。', confirmLabel: '更换指标',
    }))) return
    const next = catalog?.metrics.find(m => m.key === key)
    setMetricKey(key)
    setDraft({ ...blank, title: next ? titleFor(next.name) : '' })
    setError('')
  }

  function accept(proposal: PlanDocument) {
    setDraft(proposal)
    setTab('editor')
    toast.ok('已采纳到本页草稿，请核对后保存')
  }

  const root = catalog?.metrics.find(m => m.key === metricKey)
  const metrics = root ? catalog!.metrics.filter(m => m.source_id === root.source_id && m.grain === root.grain) : []
  const choosing = !!selected && !planId && !metricKey
  const controls = !scoped && plan && root ? {
    plan, root, metrics, sync, work, disabled: dirty || conflict, watches: catalog?.watches || [], review, selectRun,
  } : null
  return <MonitoringLayout title="归因方案" subtitle="定义业务指标变化时要计算的关系、比较的对象和核实的线索。"
    rechecking={hidden || (checking && !!catalog)} actions={<>
      {scoped ? <Link className="btn" to={plansPath}>全部方案</Link> : <>
        <select className="field w-52" aria-label="我的归因方案" data-testid="plan-select" disabled={!!busy || checking}
          value={planId || ''} onChange={e => navigate(e.target.value ? planPath(e.target.value) : plansPath)}>
          <option value="">新建归因方案</option>
          {plans.map(p => <option key={p.id} value={p.id}>{p.draft.title} · {p.active_version ? '已发布' : '草稿'}</option>)}
        </select>
        {planId && <button type="button" className="btn" data-testid="plan-new" disabled={!!busy || checking}
          onClick={() => navigate(plansPath)}><Plus size={14}/>新建方案</button>}
      </>}
      {(!scoped || (selected && !choosing)) && <button type="button" className="btn btn-primary" data-testid="plan-save" onClick={save}
        disabled={!root || conflict || !dirty || !!busy || checking}><Save size={14}/>保存草稿</button>}
    </>}>
    <div className="space-y-4 text-xs leading-relaxed">
      {(checking || busy) && <div role="status" className="sticky top-0 z-10 flex items-center gap-2 bg-bg py-1 text-dim"><Spinner size={14}/>{busy || '读取方案'}…</div>}
      {(error || conflict) && <div role="alert" className="sticky top-0 z-10 flex flex-wrap items-center gap-2 rounded-lg border bg-panel p-3">
        <p className="flex-1 text-warn">{conflict ? '其他窗口已更新此方案。您的修改仍在本页，重新加载会读取最新的草稿。' : error}</p>
        <button type="button" className="btn btn-sm" disabled={!!busy || checking} onClick={reload}>重新加载</button>
      </div>}
      {selected && definitionRef && <PlanEntry selected={selected} plans={plans} definitionRef={definitionRef}
        requirement={requirement} choosing={choosing} start={() => reset(undefined, selected)}/>}
      {catalog && !catalog.metrics.length && <section className="space-y-3 rounded-xl border bg-panel p-8 text-center">
        <h2 className="text-sm font-medium">先准备一个业务指标</h2>
        <p className="text-dim">选择已启用且配置了业务日期的日、周或月指标。可以先上传明细表和业务规范，试算后发布。</p>
        <Link className="btn btn-primary" to="/modeling">前往建模</Link>
      </section>}
      {!choosing && (!scoped || root) && !!catalog?.metrics.length && (!planId || plan?.id === planId) &&
        <fieldset className="min-w-0 space-y-4" disabled={!!busy || checking || conflict}>
          <section className="grid items-start gap-3 rounded-xl border bg-panel p-4 md:grid-cols-[1fr_1fr_1.35fr]">
            <label className="min-w-0">主指标
              <select className="field mt-1" data-testid="plan-metric" disabled={!!plan || scoped}
                value={metricKey} onChange={e => void chooseMetric(e.target.value)}>
                <option value="">选择要分析的业务指标</option>
                {(scoped && root ? [root] : catalog.metrics).map(m => <option key={m.key} value={m.key}>{metricLabel(m)}</option>)}
              </select>
            </label>
            <label className="min-w-0">方案名称
              <input className="field mt-1" data-testid="plan-title" disabled={!root} maxLength={100}
                value={draft.title} onChange={e => setDraft({ ...draft, title: e.target.value })}/>
            </label>
            <label className="min-w-0">分析目标
              <textarea className="field mt-1" data-testid="plan-objective" rows={2} disabled={!root} maxLength={2000}
                placeholder="希望解释什么变化？" value={draft.objective} onChange={e => setDraft({ ...draft, objective: e.target.value })}/>
            </label>
            {root && <div className="flex flex-wrap items-center gap-2 md:col-span-3">
              <span className="chip">{dirty ? '修改未保存' : plan ? '草稿已保存' : '新建方案'}</span>
              {plan?.active_version && <span className="chip text-ok">已发布 v{plan.active_version}</span>}
              <span className="text-dim">可选用同一数据源、同一周期的 {metrics.length} 个指标。</span>
              <button className="btn btn-sm btn-ghost ml-auto" type="button" onClick={reload}>重新加载</button>
            </div>}
          </section>
          {!scoped && root && <div className="flex flex-wrap items-center gap-2">
            {(Object.keys(tabs) as Array<keyof typeof tabs>).map(key =>
              <button type="button" key={key} className={'btn ' + (tab === key ? 'border-accent bg-accent-soft text-accent' : '')}
                aria-pressed={tab === key} data-testid={'plan-tab-' + key} disabled={key !== 'editor' && !plan}
                onClick={() => setTab(key)}>{tabs[key]}</button>)}
            {dirty && <span className="text-dim">保存草稿后可试运行。</span>}
          </div>}
          {!!plan?.active_issues?.length && <aside className="space-y-1 rounded-lg border bg-panel p-3">
            <b>已发布方案 v{plan.active_version} 需要复核</b>
            {plan.active_issues.map((issue, i) => <p key={i} className="text-warn">{issue}</p>)}
            <p className="text-dim">当前草稿会单独检查。请按新口径试运行，确认后重新发布并调整监控关联。</p>
          </aside>}
          {!!plan?.issues?.length && !dirty && <aside role="alert" className="space-y-1 rounded-lg border bg-panel p-3 text-warn">
            <b>当前草稿需要调整</b>
            {plan.issues.map((issue, i) => <p key={i}>{issue}</p>)}
          </aside>}
          {root && <div hidden={tab !== 'editor'} key={resetKey + '-' + root.key}>
            <div className="grid min-w-0 items-start gap-4 lg:grid-cols-[1fr_1.18fr_1fr]">
              <PlanAssistant requirement={requirement} definitionRef={definitionRef} root={root} metrics={metrics} plan={plan} draft={draft} work={work} apply={accept}/>
              <PlanEditor root={root} metrics={metrics} nodes={draft.nodes} update={nodes => setDraft({ ...draft, nodes })}/>
            </div>
          </div>}
          {controls && <div hidden={tab !== 'maintenance'} key={'maintain-' + resetKey}>
            <PlanMaintenance {...controls} draft={draft} apply={accept}/>
          </div>}
          {controls && <div hidden={tab !== 'feedback'} key={'feedback-' + resetKey}>
            <PlanFeedbackPanel {...controls} draft={draft} apply={accept}/>
          </div>}
          {controls && tab === 'trial' && <PlanTrial {...controls}/>}
          {controls && tab === 'history' && <PlanHistory {...controls}/>}
        </fieldset>}
    </div>
  </MonitoringLayout>
}
