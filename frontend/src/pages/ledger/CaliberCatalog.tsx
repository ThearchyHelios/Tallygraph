/**
 * 口径与指标目录（/ledger/calibers）：
 *
 * 1. 语义指标卡片（SemanticMetric）：区分建模发布、已有引用与独立维护，直接绑定数据源、物理表、聚合 SQL 表达式、时间列与标准业务实体维度，
 *    保存后自动接入问数页「快速直查」与 metric_query 工具；支持在线试算与从数据目录 / 业务文档批量提取。
 * 2. 工作流口径卡（CaliberDescriptor）：固定工作流版本与口径卡，按实际发布级别显示出具能力。
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { Check, ChevronDown, Layers, Network, Play, Plus, RefreshCw, Search, Sparkles, X, Zap } from 'lucide-react'
import clsx from 'clsx'
import { api } from '../../api/client'
import { followPlatformJob } from '../../api/jobs'
import { useAttachPlatformJob } from '../../lib/useAttachPlatformJob'
import { useBackgroundTasks } from '../../store/backgroundTasks'
import type { SemanticDecomposeJob, SemanticMetric } from '../../api/semanticMetrics'
import { SchemaForm } from '../../components/SchemaForm'
import { EmptyState, ErrorState, IconButton, Notice, PageHeader, Skeleton, Spinner, toast } from '../../components/ui'
import { LEDGER_TEXT } from '../../lib/terms'
import { LEDGER_UI } from '../../lib/termsLedger'
import { useAtLeast } from '../../store/auth'
import {
  DecomposeJobBanner, MetricEditorModal, MetricSuggestModal, SemanticMetricCardsSection,
} from './SemanticMetricStudio'
import { TrialResult, TrialValidation } from './TrialResult'
import { DefinitionDirectory, DefinitionGuide } from './DefinitionGuide'
import { DefinitionRequests } from './DefinitionRequests'
import type { FormSchema } from '../../typesApp'
import type { CaliberDescriptor, CaliberTrialOut, CanonicalEntity } from '../../typesLedger'
import { MetricBrowser } from './MetricBrowser'
import { factorLabel, fromCatalog, workflowRef as keyOf } from './metricHierarchy'

type ViewFilter = 'all' | 'metrics' | 'calibers'

function defaultsOf(schema: FormSchema): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [name, field] of Object.entries(schema.properties ?? {})) {
    if (field?.default !== undefined && field.default !== null && field.default !== '') out[name] = field.default
  }
  return out
}

export function CaliberCatalog() {
  const [params] = useSearchParams()
  const builder = useAtLeast('builder')
  if (!builder) return <DefinitionDirectory />
  if (params.has('request')) return <DefinitionRequests execute />
  const id = params.get('metric')
  if (id !== null) return <SelectedMetric key={params.toString()} id={id} edition={params.get('version')} />
  return <ManagementCatalog />
}

function SelectedMetric({id, edition}: {id: string; edition: string | null}) {
  const navigate = useNavigate()
  const [metric, setMetric] = useState<SemanticMetric>()
  const [entities, setEntities] = useState<CanonicalEntity[]>()
  const [unavailable, setUnavailable] = useState(false)
  const [editing, setEditing] = useState(false)
  const done = () => navigate('/ledger/calibers', {replace: true})
  useEffect(() => {
    let active = true
    async function load() {
      if (!id || !edition) return setUnavailable(true)
      const {metric: current} = await api.semanticMetrics.get(id)
      if (!active) return
      // The management endpoint accepts keys as well as IDs. Never fall back to a different target.
      if (current.id !== id || String(current.version) !== edition || current.status !== 'enabled'
        || current.owner_workspace_id || current.change_impact?.workspace_id) return setUnavailable(true)
      const result = await api.ontology.listEntities()
      if (active) {
        setMetric(current)
        setEntities(result.items)
      }
    }
    load().catch(() => { if (active) setUnavailable(true) })
    return () => { active = false }
  }, [id, edition])
  return <div className="flex h-full flex-col">
    <PageHeader icon={<Layers size={14} />} title="管理指标卡片" actions={
      <Link to="/metrics" className="btn btn-xs">返回指标目录</Link>} />
    <div className="min-h-0 flex-1 overflow-y-auto p-4">
      <div className="mx-auto max-w-5xl space-y-3">
        {unavailable ? <Notice tone="warn">无法核对所选指标的版本、归属或权限。请返回指标目录重新选择。</Notice>
          : metric && entities ? <>
            <div className="text-xs text-dim">独立指标 · 版本 {metric.version} · 已启用</div>
            <SemanticMetricCardsSection metrics={[metric]} entities={entities} onReload={done}
              onEdit={() => setEditing(true)} />
            <MetricEditorModal open={editing} metric={metric} entities={entities}
              onClose={() => setEditing(false)} onSaved={done} />
          </> : <Skeleton rows={2} height={44} />}
      </div>
    </div>
  </div>
}

function ManagementCatalog() {
  const builder = useAtLeast('builder')
  const [items, setItems] = useState<CaliberDescriptor[] | null>(null)
  const [metrics, setMetrics] = useState<SemanticMetric[]>([])
  const [entities, setEntities] = useState<CanonicalEntity[]>([])
  const [filter, setFilter] = useState<ViewFilter>('all')
  const [focused, setFocused] = useState<string>()
  const [metricsError, setMetricsError] = useState<unknown>()
  const [editorOpen, setEditorOpen] = useState(false)
  const [editingMetric, setEditingMetric] = useState<SemanticMetric | null>(null)
  const [suggestOpen, setSuggestOpen] = useState(false)
  const [bannerJob, setBannerJob] = useState<SemanticDecomposeJob | null>(null)
  const [modalInitialJob, setModalInitialJob] = useState<SemanticDecomposeJob | null>(null)
  const [dismissedJobId, setDismissedJobId] = useState<string | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState<string | null>(null)
  const [values, setValues] = useState<Record<string, Record<string, unknown>>>({})
  const [trials, setTrials] = useState<Record<string, CaliberTrialOut>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [discoveringLinks, setDiscoveringLinks] = useState(false)
  const discoverAbortRef = useRef<AbortController | null>(null)

  useEffect(() => () => {
    discoverAbortRef.current?.abort()
    discoverAbortRef.current = null
  }, [])

  useAttachPlatformJob<Record<string, unknown>>({
    enabled: builder,
    dedupeKey: 'ontology_topology',
    onAttach: () => setDiscoveringLinks(true),
    onSucceeded: () => loadMetrics(),
    onError: (err) => toast.error(err),
    onSettled: () => setDiscoveringLinks(false),
  })

  const pendingMetricLinks = useMemo(() => {
    const names = new Map(metrics.map(m => [m.key, m.name]))
    const out: {
      metricId: string
      metricKey: string
      metricName: string
      linkId: string
      kind: string
      targetKey: string
      targetName?: string
      role: string
      lagPeriods: number
      closureErr?: number | null
    }[] = []
    for (const m of metrics) {
      // Governed cards review links alongside the definition in their own editor.
      if (m.owner_workspace_id || m.change_impact?.workspace_id || m.change_impact?.plans || m.change_impact?.watches) continue
      for (const lk of m.links ?? []) {
        if (lk.status === 'proposed' && lk.id) {
          out.push({
            metricId: m.id,
            metricKey: m.key,
            metricName: m.name,
            linkId: lk.id,
            kind: lk.kind,
            targetKey: lk.target_metric_key,
            targetName: names.get(lk.target_metric_key),
            role: lk.role || '',
            lagPeriods: lk.lag_periods ?? 0,
            closureErr: typeof lk.probe_evidence?.closure_rel_error === 'number' ? lk.probe_evidence.closure_rel_error : null,
          })
        }
      }
    }
    return out
  }, [metrics])

  const handleDiscoverMetricLinks = async () => {
    if (discoveringLinks) return
    setDiscoveringLinks(true)
    try {
      const job = await api.ontology.discoverTopologyBackground()
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const ac = new AbortController()
      discoverAbortRef.current?.abort()
      discoverAbortRef.current = ac
      const { result: res } = await followPlatformJob<Record<string, unknown>>(job, {
        signal: ac.signal,
        onUpdate: (j) => useBackgroundTasks.getState().upsertPlatformJob(j),
      })
      const lnkCnt = Number(res.metric_links_changed ?? 0)
      loadMetrics()
      toast.ok(
        lnkCnt > 0
          ? `自动探查完成：发现 ${lnkCnt} 条指标构成因子或跨源上游驱动候选，请审阅确认`
          : '已完成指标算术闭合与上游驱动探查，当前无新增候选关系',
      )
    } catch (e) {
      if (!(e instanceof DOMException && e.name === 'AbortError')) toast.error(e)
    } finally {
      setDiscoveringLinks(false)
    }
  }

  const handleReviewMetricLink = async (metricId: string, linkId: string, status: 'confirmed' | 'rejected') => {
    setBusy(`link:${linkId}`)
    try {
      await api.semanticMetrics.reviewLink(metricId, {
        link_id: linkId, status, expected_version: metrics.find((m) => m.id === metricId)?.version,
      })
      loadMetrics()
      toast.ok(status === 'confirmed' ? '已确认指标关系，现可参与问数据异动因子拆解与伴随波动归因' : '已驳回该候选指标关系')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const refreshDecomposeBanner = () => {
    if (!builder) return
    api.semanticMetrics.decomposeJobs.active().then(
      ({ active, latest }) => {
        setBannerJob(active ?? latest ?? null)
      },
      () => {},
    )
  }

  const loadMetrics = () => {
    if (!builder) return
    setMetricsError(undefined)
    api.semanticMetrics.list().then(
      (res) => setMetrics(res.items ?? []),
      (e) => { setMetrics([]); setMetricsError(e) },
    )
    api.ontology.listEntities().then(
      (res) => setEntities(res.items ?? []),
      () => setEntities([]),
    )
    refreshDecomposeBanner()
  }

  const load = () => {
    setError(null)
    setItems(null)
    api.caliberLedger.catalog().then(
      (body) => setItems(body.calibers),
      (e) => setError(e),
    )
    loadMetrics()
  }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(load, [builder])

  // 当有后台口径拆解任务正在排队或执行时，自动轮询最新阶段进度
  useEffect(() => {
    if (!builder || !bannerJob || (bannerJob.status !== 'queued' && bannerJob.status !== 'running')) return
    let alive = true
    const timer = window.setInterval(() => {
      if (document.hidden) return
      api.semanticMetrics.decomposeJobs.active().then(
        ({ active, latest }) => {
          if (!alive) return
          const next = active ?? latest ?? null
          setBannerJob(next)
          if (!active && latest?.status === 'succeeded') {
            setDismissedJobId(null)
            toast.ok('后台口径文档拆解已完成，点击横幅即可审阅并一键应用')
          }
        },
        () => {},
      )
    }, 1800)
    return () => {
      alive = false
      window.clearInterval(timer)
    }
  }, [builder, bannerJob?.id, bannerJob?.status])

  const handleCancelBannerJob = async (jobId: string) => {
    try {
      const { job: cancelled } = await api.semanticMetrics.decomposeJobs.cancel(jobId)
      setBannerJob(cancelled)
      toast.info('已取消后台拆解任务')
    } catch (e) {
      toast.error(e)
    }
  }

  const filteredWorkflows = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!items || !q) return items ?? []
    return items.filter((d) => [d.workflow_name, d.card.caliber, d.card.title,
      ...d.metrics.map((m) => m.name ?? m.id)].some((s) => String(s ?? '').toLowerCase().includes(q)))
  }, [items, query])

  const filteredMetrics = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return metrics
    return metrics.filter((m) => [
      m.name, m.key, m.table_name, m.source_name, m.description, ...(m.aliases ?? []),
    ].some((s) => String(s ?? '').toLowerCase().includes(q)))
  }, [metrics, query])

  const toggle = (d: CaliberDescriptor) => {
    const key = keyOf(d)
    if (open === key) { setOpen(null); return }
    setOpen(key)
    setValues((v) => (v[key] ? v : { ...v, [key]: defaultsOf(d.entry_schema) }))
  }

  const trial = async (d: CaliberDescriptor) => {
    const key = keyOf(d)
    setBusy(key)
    try {
      const out = await api.caliberLedger.trial(d.workflow_id, d.version, d.card.node_id, values[key] ?? {})
      setTrials((t) => ({ ...t, [key]: out }))
      if (out.status === 'succeeded') toast.ok('试运行完成')
      else if (out.status === 'running') toast.warn('试运行还在进行，打开运行记录看结果')
      else toast.error(out.error || '试运行没有成功')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const treeItems = useMemo(() => fromCatalog(filter === 'calibers' ? [] : metrics,
    filter === 'metrics' ? [] : items ?? []), [filter, items, metrics])
  const matches = new Set([
    ...(filter === 'calibers' ? [] : filteredMetrics.map(m => m.id)),
    ...(filter === 'metrics' ? [] : filteredWorkflows.map(keyOf)),
  ])
  const current = focused && matches.has(focused) ? focused : undefined
  const shownMetrics = current ? filteredMetrics.filter(m => m.id === current) : filteredMetrics
  const shown = current ? filteredWorkflows.filter(d => keyOf(d) === current) : filteredWorkflows
  const showMetrics = filter !== 'calibers' && (!current || !!shownMetrics.length)
  const showCalibers = filter !== 'metrics' && (!current || !!shown.length)
  const select = (ref?: string) => {
    if (ref && !matches.has(ref)) setQuery('')
    setFocused(ref)
  }
  const switchFilter = (value: ViewFilter) => { setFocused(undefined); setFilter(value) }

  return (
    <div className="flex h-full flex-col" data-caliber-catalog="">
      <PageHeader icon={<Layers size={14} />} title="指标管理" subtitle="建模发布的指标在原工作区维护，已被引用的独立指标需先核对变更影响"
                  actions={<div className="flex min-w-0 items-center gap-1 overflow-x-auto">
                    <Link to="/metrics" className="btn btn-xs shrink-0">指标目录</Link>
                    <DefinitionGuide initial={query} />
                    {builder && (
                      <>
                        <button type="button" className="btn btn-xs btn-primary shrink-0" data-metric-create-btn=""
                                onClick={() => { setEditingMetric(null); setEditorOpen(true) }}>
                          <Zap size={12} aria-hidden /> <span className="hidden sm:inline">新建指标卡片</span><span className="sm:hidden">新建指标</span>
                        </button>
                        <button type="button" className="btn btn-xs shrink-0" data-metric-discover-links-btn=""
                                disabled={discoveringLinks}
                                title="实测校验指标间的乘积/比率闭合关系与跨实体上游滞后驱动关系"
                                onClick={() => void handleDiscoverMetricLinks()}>
                          {discoveringLinks ? <Spinner size={11} /> : <Network size={12} aria-hidden />}
                          <span className="hidden xl:inline">自动发现因子关系</span>
                          <span className="hidden sm:inline xl:hidden">发现因子</span>
                        </button>
                        <button type="button" className="btn btn-xs shrink-0" data-metric-suggest-btn=""
                                title="从业务文档或数据目录一键拆解并提取语义指标卡片"
                                onClick={() => {
                                  const activeRunning = bannerJob && (bannerJob.status === 'queued' || bannerJob.status === 'running')
                                    ? bannerJob
                                    : null
                                  setModalInitialJob(activeRunning)
                                  setSuggestOpen(true)
                                }}>
                          <Sparkles size={12} aria-hidden />
                          <span className="hidden xl:inline">文档一键拆解 / 提取指标</span>
                          <span className="hidden sm:inline xl:hidden">文档提取</span>
                        </button>
                      </>
                    )}
                    <Link to="/ledger/drafts" className={clsx('btn btn-xs shrink-0', !builder && 'btn-primary')} data-caliber-drafts-link=""
                           title="从业务文档起草工作流口径。已有答案时，可在草稿中关联一次运行。">
                      <Plus size={12} aria-hidden /> {LEDGER_UI.drafts.entry}
                    </Link>
                    <IconButton label="刷新" icon={<RefreshCw size={12} aria-hidden />} onClick={load} />
                  </div>} />
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-7xl space-y-3 p-3 sm:p-4">
          {builder && bannerJob && bannerJob.id !== dismissedJobId && (
            <DecomposeJobBanner
              job={bannerJob}
              onOpenModal={(j) => {
                setModalInitialJob(j)
                setSuggestOpen(true)
              }}
              onCancel={(jid) => void handleCancelBannerJob(jid)}
              onDismiss={() => setDismissedJobId(bannerJob.id)}
            />
          )}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div role="group" aria-label="口径视图筛选" className="inline-flex max-w-full flex-wrap items-center rounded-md border bg-panel p-0.5 text-xs">
              <button type="button" aria-pressed={filter === 'all'}
                      className={clsx('rounded px-2.5 py-1 transition-colors',
                        filter === 'all' ? 'bg-accent-soft font-medium text-[var(--accent)]' : 'text-dim hover:text-fg')}
                      onClick={() => switchFilter('all')}>
                全部卡片（{metrics.length + (items?.length ?? 0)}）
              </button>
              <button type="button" aria-pressed={filter === 'metrics'} data-filter-metrics=""
                      className={clsx('rounded px-2.5 py-1 transition-colors',
                        filter === 'metrics' ? 'bg-accent-soft font-medium text-[var(--accent)]' : 'text-dim hover:text-fg')}
                      onClick={() => switchFilter('metrics')}>
                指标卡片（{metrics.length}）
              </button>
              <button type="button" aria-pressed={filter === 'calibers'} data-filter-calibers=""
                      className={clsx('rounded px-2.5 py-1 transition-colors',
                        filter === 'calibers' ? 'bg-accent-soft font-medium text-[var(--accent)]' : 'text-dim hover:text-fg')}
                      onClick={() => switchFilter('calibers')}>
                工作流口径卡（{items?.length ?? 0}）
              </button>
            </div>
            <label className="relative min-w-0 flex-1 basis-60 sm:max-w-sm">
              <Search size={13} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-faint" aria-hidden />
              <input className="field w-full pl-8" value={query} onChange={(e) => { setQuery(e.target.value); setFocused(undefined) }}
                     placeholder="按指标名、标识、物理表或工作流查找" aria-label="查找口径" />
            </label>
          </div>

          {builder && pendingMetricLinks.length > 0 && (
            <details className="rounded-md border bg-elev px-3.5 py-2.5 text-xs" open={pendingMetricLinks.length <= 3} data-pending-metric-links="">
              <summary className="cursor-pointer font-medium text-fg">
                待审阅指标构成因子与上游驱动候选（{pendingMetricLinks.length} 条 · 确认后用于问数据异动归因拆解）
              </summary>
              <div className="mt-2 space-y-1.5">
                {pendingMetricLinks.map((item) => (
                  <div key={`${item.metricId}:${item.linkId}`} className="flex flex-wrap items-center justify-between gap-2 rounded border bg-panel px-2.5 py-1.5 text-2xs">
                    <div className="min-w-0 text-dim">
                      <span className="font-medium text-fg">{item.metricName}（{item.metricKey}）</span>
                      <span className="mx-1.5 text-faint">→</span>
                      <span className="break-words text-fg">{item.targetName ? item.targetName + '（' + item.targetKey + '）' : item.targetKey}</span>
                      <span className="ml-2 rounded border px-1 py-0.5 text-faint">
                        {item.kind === 'factor' ? factorLabel(item.role) : `上游驱动 · 领先 ${item.lagPeriods} 期`}
                      </span>
                      {item.closureErr != null && (
                        <span className="ml-1.5 text-faint">
                          实测闭合误差 {(item.closureErr * 100).toFixed(2)}%
                        </span>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        className="btn btn-xs btn-primary"
                        disabled={busy === `link:${item.linkId}`}
                        onClick={() => void handleReviewMetricLink(item.metricId, item.linkId, 'confirmed')}
                      >
                        <Check size={10} aria-hidden /> 确认
                      </button>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={busy === `link:${item.linkId}`}
                        onClick={() => void handleReviewMetricLink(item.metricId, item.linkId, 'rejected')}
                      >
                        <X size={10} aria-hidden /> 驳回
                      </button>
                    </div>
                  </div>
                ))}
                <div className="pt-1 text-right text-2xs text-faint">
                  对象间供货/归属拓扑与异常事件表绑定请在{' '}
                  <Link to="/data/ontology" className="text-[var(--accent)] hover:underline">
                    数据 → 业务本体
                  </Link>{' '}
                  中审阅
                </div>
              </div>
            </details>
          )}

          <MetricBrowser items={treeItems} matches={matches} focus={current} onFocus={select}
            search={query.trim()} key={filter}>
            <div className="space-y-3">
              {showMetrics && !!metricsError && <ErrorState error={metricsError} onRetry={loadMetrics} compact />}
              {showMetrics && (
                <SemanticMetricCardsSection
                  metrics={shownMetrics}
                  entities={entities}
                  onReload={loadMetrics}
                  onEdit={(m) => { setEditingMetric(m); setEditorOpen(true) }}
                />
              )}

              {filter === 'metrics' && !metricsError && !shownMetrics.length && (
                <EmptyState
                  offline={false}
                  icon={<Zap size={22} />}
                  title="还没有匹配的指标卡片"
                  body={query ? '换个关键词试试' : '点击右上角「新建指标卡片」或「文档提取」。独立指标启用后，可以在指标目录中查看。'}
                />
              )}

              {showCalibers && (
                error ? <ErrorState error={error} onRetry={load} compact />
                  : !items ? <Skeleton rows={5} height={38} />
                  : !shown.length ? (
                    filter === 'calibers' || (!shownMetrics.length && !metricsError) ? (
                      <EmptyState offline={false} icon={<Layers size={22} />} title="还没有可用的口径"
                                  body={query ? '换个关键词试试' : '可新建即存即用的指标卡片，或在工作流里发布带口径卡的版本'} />
                    ) : null
                  ) : (
                    <div className="space-y-2">
                      {showMetrics && shownMetrics.length > 0 && (
                        <div className="px-0.5 pt-2 text-xs font-semibold text-dim">
                          工作流口径卡（共 {shown.length} 张）
                        </div>
                      )}
                      {shown.map((d) => {
                        const key = keyOf(d)
                        const expanded = open === key
                        const result = trials[key]
                        return (
                          <section key={key} className="overflow-hidden rounded-lg border bg-panel" data-caliber={key}>
                            <button type="button" className="flex w-full items-start gap-3 px-3 py-2.5 text-left hover:bg-hover"
                                    onClick={() => toggle(d)} aria-expanded={expanded} data-caliber-toggle="">
                              <div className="min-w-0 flex-1">
                                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                                  <span className="text-sm font-medium">{d.workflow_name}</span>
                                  <span className="text-2xs text-faint">v{d.version}</span>
                                  {d.card.caliber && <span className="text-xs text-dim">· {d.card.caliber}</span>}
                                  <span className="rounded border px-1.5 py-0.5 text-2xs text-dim">
                                    {(LEDGER_TEXT.level as Record<string, string>)[d.level] ?? d.level}
                                  </span>
                                </div>
                                <div className="mt-0.5 text-2xs text-faint">
                                  {d.metrics.map((m) => m.name ?? m.id).join('、')}
                                  {d.entry_schema.properties && Object.keys(d.entry_schema.properties).length > 0
                                    ? ` · ${Object.keys(d.entry_schema.properties).length} 个入口字段` : ' · 没有入口字段'}
                                  {d.dependencies.tables.length > 0 ? ` · 读 ${d.dependencies.tables.join('、')}` : ''}
                                </div>
                              </div>
                              <div className="flex shrink-0 items-center gap-2 text-2xs text-faint">
                                <span>{d.composable ? '可组合' : '不可组合'}</span>
                                <span>{d.issuance.auto_issue ? '可自动出具' : '只可一键出具'}</span>
                                <ChevronDown size={14} className={clsx('transition-transform', expanded && 'rotate-180')} aria-hidden />
                              </div>
                            </button>
                            {expanded && (
                              <div className="space-y-3 border-t px-3 py-3" data-caliber-detail="">
                                <div className="grid gap-3 md:grid-cols-2">
                                  <div>
                                    <h3 className="mb-1 text-2xs font-semibold text-dim">指标</h3>
                                    <ul className="space-y-1 text-xs">
                                      {d.metrics.map((m) => (
                                        <li key={m.id} className="border-b border-hairline pb-1 last:border-0">
                                          <div className="flex items-baseline justify-between gap-2">
                                            <span>{m.name ?? m.id}</span>
                                            <span className="text-2xs text-faint">{m.unit || '—'}</span>
                                          </div>
                                          {m.definition?.text && (
                                            <p className="mt-0.5 text-2xs leading-relaxed text-faint">{m.definition.text}</p>
                                          )}
                                          {!!m.params?.length && (
                                            <p className="mt-0.5 text-2xs text-faint">
                                              参数：{m.params.map((p) => `${p.name}（${p.type}）`).join('、')}
                                            </p>
                                          )}
                                        </li>
                                      ))}
                                    </ul>
                                  </div>
                                  <div>
                                    <h3 className="mb-1 text-2xs font-semibold text-dim">依赖</h3>
                                    <p className="text-2xs leading-relaxed text-dim">
                                      数据源：{d.dependencies.sources.join('、') || '—'}<br />
                                      表：{d.dependencies.tables.join('、') || '—'}<br />
                                      {d.compose_reason ? `不能组合：${d.compose_reason}` : '可以按这一版组合'}
                                    </p>
                                    {d.issuance.reasons.length > 0 && (
                                      <p className="mt-1 text-2xs leading-relaxed text-faint">
                                        出具：{d.issuance.reasons.join('；')}
                                      </p>
                                    )}
                                  </div>
                                </div>
                                <div>
                                  <h3 className="mb-1 text-2xs font-semibold text-dim">入口字段</h3>
                                  {d.entry_schema.properties && Object.keys(d.entry_schema.properties).length > 0 ? (
                                    <SchemaForm schema={d.entry_schema} value={values[key] ?? {}}
                                                onChange={(v) => {
                                                  setValues((all) => ({ ...all, [key]: v }))
                                                  setTrials((all) => {
                                                    const next = { ...all }
                                                    delete next[key]
                                                    return next
                                                  })
                                                }}
                                                idPrefix={`caliber-${key}`} />
                                  ) : <p className="text-2xs text-faint">这份口径不需要参数。</p>}
                                </div>
                                <div className="flex flex-wrap items-center gap-2">
                                  <button type="button" className="btn btn-primary btn-sm" disabled={busy === key}
                                          onClick={() => void trial(d)} data-caliber-trial="">
                                    {busy === key ? <Spinner size={12} /> : <Play size={12} aria-hidden />} 试运行
                                  </button>
                                  <Link to={`/studio/${d.workflow_id}`} className="btn btn-sm btn-ghost">打开工作流</Link>
                                  <span className="text-2xs text-faint">试运行是只读探索运行，不是正式出具</span>
                                </div>
                                {result && (
                                  <div className="rounded-md border bg-elev px-3 py-2 text-xs" data-caliber-trial-result={result.status}>
                                    {result.status === 'succeeded' ? (
                                      <ul className="space-y-1">
                                        {result.metrics.map((m) => (
                                          <li key={m.id} className="flex items-baseline justify-between gap-2">
                                            <span>{m.name ?? m.id}</span>
                                            <span className="tnum font-medium">{m.rendered ?? String(m.value ?? '—')}{m.unit ? ` ${m.unit}` : ''}</span>
                                          </li>
                                        ))}
                                      </ul>
                                    ) : (
                                      <Notice tone={result.status === 'running' ? 'info' : 'err'}>
                                        {result.status === 'running' ? '还在运行：' : '试运行没有成功：'}
                                        {result.error || result.status}
                                      </Notice>
                                    )}
                                    {result.run_id && (
                                      <div className="mt-1">
                                        <Link className="text-2xs text-accent hover:underline" to={`/runs/${result.run_id}`}
                                              data-caliber-trial-run="">
                                          {LEDGER_UI.drafts.trialRun}
                                        </Link>
                                      </div>
                                    )}
                                    {result.status === 'succeeded' && <><TrialValidation report={result.validation} /><TrialResult queries={result.queries} /></>}
                                  </div>
                                )}
                              </div>
                            )}
                          </section>
                        )
                      })}
                    </div>
                  )
              )}
            </div>
          </MetricBrowser>
        </div>
      </div>

      {builder && (
        <>
          <MetricEditorModal
            open={editorOpen}
            metric={editingMetric}
            entities={entities}
            onClose={() => { setEditorOpen(false); setEditingMetric(null) }}
            onSaved={loadMetrics}
          />
          <MetricSuggestModal
            open={suggestOpen}
            initialJob={modalInitialJob}
            onClose={() => setSuggestOpen(false)}
            onSaved={loadMetrics}
            onJobUpdated={(nextJob) => {
              setBannerJob(nextJob)
              setModalInitialJob(nextJob)
              if (nextJob) setDismissedJobId(null)
            }}
          />
        </>
      )}
    </div>
  )
}
