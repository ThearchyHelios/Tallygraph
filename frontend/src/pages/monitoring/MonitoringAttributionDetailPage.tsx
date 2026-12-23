import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import clsx from 'clsx'
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Compass,
  Database,
  FileSearch,
  GitBranch,
  HelpCircle,
  MessageSquarePlus,
  Play,
  Send,
  ShieldCheck,
  Sparkles,
  X,
} from 'lucide-react'
import { atLeast, loginOn, useAuth } from '../../store/auth'
import { ClaimEvidence } from './ClaimEvidence'
import { ReportPlans } from './plans/ReportPlans'
import { InvestigationPanel } from './InvestigationPanel'
import { MonitoringScenarioPanel } from './MonitoringScenarioPanel'
import { monitoringApi } from '../../api/monitoring'
import { periodLabel } from './metricRules'
import type {
  DiagnosisReport,
  FollowUpAnswer,
  MetricMonitoringContext,
  MonitoringIncident,
  MonitoringObservation,
  SemanticMetricSummary,
} from '../../api/monitoring'
import type { TurnAttributionTreeItem } from '../../api/chatTurns'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { AttributionFunnelCard } from '../../run/AttributionFunnelCardView'
import { Markdown } from '../../run/Markdown'
import { BusinessScopePicker } from './BusinessScopePicker'
import {
  BatchCheckSheetPanel,
  CheckSheetCard,
  parseReferenceInput,
  parseToleranceInput,
} from './CheckSheetCard'
import { MonitoringLayout } from './MonitoringLayout'
import {
  ContributionBarChart,
  IncidentStateBadge,
  SeverityBadge,
  TrendComparisonChart,
  TrustBadge,
} from './MonitoringCharts'

const REVIEW_ACTIONS = {
  confirm: '确认分析结论（须附证据）',
  reject: '驳回错误解释',
  ack: '受理 / 标记复核中',
  resolve: '处置完成并关闭',
  reopen: '重新打开异常',
  close: '直接关闭事件',
} as const

const SAMPLE_PROVENANCE_META_KEYS = new Set([
  'full_object_scope',
  'full_object_label',
  'business_period',
  'event_timestamp',
  'local_timestamp',
  'detected_timestamp_kind',
  'applied_tz_basis',
  'timezone',
  'source_record_id',
  'trace_ref',
  'trace_degraded',
  'channel_key',
  'channel_label',
  'event_type_column',
  'event_window',
  'rule_version',
  'rule_source',
  'inclusion_reason',
  'require_onsite_confirmation',
])

function formatSampleDetailFields(sample: Record<string, unknown>): string {
  return Object.entries(sample)
    .filter(([k, v]) => !SAMPLE_PROVENANCE_META_KEYS.has(k) && v != null && typeof v !== 'object' && String(v).trim() !== '')
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(' · ')
}

export function MonitoringAttributionDetailPage() {
  const { incidentId, runId } = useParams()
  const me = useAuth(s => s.me)
  const key = JSON.stringify([incidentId, runId, me?.mode, me?.username, me?.role, me?.groups, me?.verified])
  return <Detail key={key} canBuild={!!me && (!loginOn(me) || atLeast(me, 'builder'))} />
}

function Detail({ canBuild }: { canBuild: boolean }) {
  const { incidentId, runId } = useParams<{ incidentId?: string; runId?: string }>()
  const [searchParams] = useSearchParams()
  const navigate = useNavigate()

  // Landing mode (/monitoring/attribution) state
  const [recentIncidents, setRecentIncidents] = useState<MonitoringIncident[]>([])
  const [enabledMetrics, setEnabledMetrics] = useState<SemanticMetricSummary[]>([])
  const [landingTab, setLandingTab] = useState<'single' | 'batch'>('single')
  const [adhocMetric, setAdhocMetric] = useState(() => searchParams.get('metric') || '')
  const [adhocMetricCtx, setAdhocMetricCtx] = useState<MetricMonitoringContext | null>(null)
  const [adhocBase, setAdhocBase] = useState('')
  const [adhocTarget, setAdhocTarget] = useState('')
  const [adhocScope, setAdhocScope] = useState<Record<string, unknown>>({})
  const [adhocExplicitAll, setAdhocExplicitAll] = useState(true)
  const [adhocScopeError, setAdhocScopeError] = useState<string | null>(null)
  const [adhocCheckMode, setAdhocCheckMode] = useState<'diagnose' | 'check'>('diagnose')
  const [adhocTolerance, setAdhocTolerance] = useState('0.05')
  const [adhocFormError, setAdhocFormError] = useState<string | null>(null)
  const [adhocBaseRef, setAdhocBaseRef] = useState('')
  const [adhocTargetRef, setAdhocTargetRef] = useState('')
  const [adhocRefSource, setAdhocRefSource] = useState('')
  const [adhocMode, setAdhocMode] = useState<'deterministic' | 'ai_assisted' | 'autonomous'>('deterministic')
  const [adhocBusy, setAdhocBusy] = useState(false)

  // Detail mode state
  const [incident, setIncident] = useState<MonitoringIncident | null>(null)
  const [report, setReport] = useState<DiagnosisReport | null>(null)
  const [watchObs, setWatchObs] = useState<MonitoringObservation[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  // UI interactions
  const [activeDimIdx, setActiveDimIdx] = useState(0)
  const [treeExpanded, setTreeExpanded] = useState<Record<string, boolean>>({ root: true, l1: true, l2: true, l3: true })
  const [showFunnelCard, setShowFunnelCard] = useState(false)
  const [evidenceDrawerOpen, setEvidenceDrawerOpen] = useState(false)
  const [selectedEvidenceRef, setSelectedEvidenceRef] = useState<string | null>(null)
  const [reevalBusy, setReevalBusy] = useState(false)

  // Contextual Follow-Up Q&A state
  const [question, setQuestion] = useState('')
  const [allowLiveExplore, setAllowLiveExplore] = useState(false)
  const [askBusy, setAskBusy] = useState(false)
  const [qaHistory, setQaHistory] = useState<FollowUpAnswer[]>([])

  // Structured Human Review Form state
  const [selectedReview, setReviewAction] = useState<keyof typeof REVIEW_ACTIONS>('confirm')
  const reviewOptions = (Object.keys(REVIEW_ACTIONS) as Array<keyof typeof REVIEW_ACTIONS>)
    .filter(action => incident?.allowed_actions.includes(action))
  const reviewAction = reviewOptions.includes(selectedReview) ? selectedReview : reviewOptions[0]
  const [reviewReason, setReviewReason] = useState('')
  const [rootCauseNote, setRootCauseNote] = useState('')
  const [improvementAction, setImprovementAction] = useState('')
  const [dataIssueFlag, setDataIssueFlag] = useState(false)
  const [evidenceRefsInput, setEvidenceRefsInput] = useState('')
  const [reviewBusy, setReviewBusy] = useState(false)

  const isLanding = !incidentId && !runId

  const loadLanding = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [incRes, metRes] = await Promise.all([
        monitoringApi.listIncidents({ limit: 30 }),
        monitoringApi.listEnabledMetrics().catch(() => ({ items: [], total: 0 })),
      ])
      setRecentIncidents(incRes.items)
      setEnabledMetrics(metRes.items)
      if (!adhocMetric && metRes.items.length > 0) {
        setAdhocMetric(metRes.items[0].key)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : '加载归因分析列表失败')
    } finally {
      setLoading(false)
    }
  }, [adhocMetric])

  const sequence = useRef(0)
  const [rechecking, setRechecking] = useState(false)
  const reviewBasis = useRef<string | null>(null)
  const clearReview = useCallback((reference = '') => {
    setReviewAction('confirm')
    setEvidenceRefsInput(reference)
    setReviewReason('')
    setRootCauseNote('')
    setImprovementAction('')
    setDataIssueFlag(false)
  }, [])
  const loadDetail = useCallback(async (returning = false) => {
    const request = ++sequence.current
    // A focus event often means the reviewer has just consulted another document.
    // Hide and disable the existing form until identity and source have been checked.
    setRechecking(returning)
    if (!returning) {
      setReport(null)
      setIncident(null)
      setWatchObs([])
      setLoading(true)
    }
    setEvidenceDrawerOpen(false)
    setSelectedEvidenceRef(null)
    setQaHistory([])
    setError(null)
    try {
      if (returning) {
        const identity = await useAuth.getState().load()
        if (request !== sequence.current) return
        if (!identity) throw new Error('暂时无法确认当前身份，请重试。')
      }
      if (incidentId) {
        const inc = await monitoringApi.getIncident(incidentId)
        if (request !== sequence.current) return
        const [rep, obs] = await Promise.all([
          inc.latest_diagnosis_run_id
            ? monitoringApi.getCheckReport(inc.latest_diagnosis_run_id)
            : Promise.resolve(null),
          monitoringApi.listWatchObservations(inc.watch_id, { limit: 35 }).catch(() => ({ items: [] })),
        ])
        if (request !== sequence.current) return
        setIncident(inc)
        setReport(rep)
        setWatchObs([...obs.items].reverse())
        const basis = JSON.stringify([inc.revision, rep?.diagnosis_run_id, rep?.report_revision])
        if (basis !== reviewBasis.current) {
          if (reviewBasis.current !== null) toast.warn('事件或证据已更新，请重新核对后再提交。')
          setReviewAction('confirm')
          clearReview(rep ? `run:${rep.diagnosis_run_id}` : '')
          reviewBasis.current = basis
        }
      } else if (runId) {
        setIncident(null)
        const rep = await monitoringApi.getCheckReport(runId)
        if (request !== sequence.current) return
        setReport(rep)
        setWatchObs([])
      }
    } catch (e) {
      if (request !== sequence.current) return
      setReport(null)
      setIncident(null)
      setWatchObs([])
      setQuestion('')
      reviewBasis.current = null
      clearReview()
      setError(e instanceof Error ? e.message : '加载归因分析详情失败')
    } finally {
      if (request === sequence.current) {
        setLoading(false)
        setRechecking(false)
      }
    }
  }, [incidentId, runId, clearReview])

  useEffect(() => {
    if (isLanding) void loadLanding()
    else void loadDetail()
    const refresh = () => { if (!isLanding) void loadDetail(true) }
    const onRestore = (event: PageTransitionEvent) => { if (event.persisted) refresh() }
    window.addEventListener('focus', refresh)
    window.addEventListener('pageshow', onRestore)
    return () => {
      sequence.current++
      window.removeEventListener('focus', refresh)
      window.removeEventListener('pageshow', onRestore)
    }
  }, [isLanding, loadLanding, loadDetail])

  const handleRunAdhoc = async () => {
    setAdhocFormError(null)
    if (!adhocMetric) {
      toast.warn('请选择要诊断的语义指标')
      return
    }
    if (adhocScopeError) {
      setAdhocFormError(adhocScopeError)
      toast.warn(adhocScopeError)
      return
    }
    if (!adhocBase.trim() || !adhocTarget.trim()) {
      const msg = '请填写对比基期与目标期（系统会依据可用数据填充建议周期）'
      setAdhocFormError(msg)
      toast.warn(msg)
      return
    }
    const selMetricUnit = enabledMetrics.find((m) => m.key === adhocMetric)?.unit ?? ''
    const baseRefParsed = parseReferenceInput(adhocBaseRef, selMetricUnit, '基期外部参考值')
    if (baseRefParsed.kind === 'invalid') {
      setAdhocFormError(baseRefParsed.error)
      toast.warn(baseRefParsed.error)
      return
    }
    const targetRefParsed = parseReferenceInput(adhocTargetRef, selMetricUnit, '本期外部参考值')
    if (targetRefParsed.kind === 'invalid') {
      setAdhocFormError(targetRefParsed.error)
      toast.warn(targetRefParsed.error)
      return
    }
    const tolParsed = parseToleranceInput(adhocTolerance, 0.05)
    if (tolParsed.kind === 'invalid') {
      setAdhocFormError(tolParsed.error)
      toast.warn(tolParsed.error)
      return
    }

    setAdhocBusy(true)
    try {
      const expMap: Record<string, number> = {}
      if (baseRefParsed.kind === 'ok') {
        expMap[adhocBase.trim()] = baseRefParsed.value
      }
      if (targetRefParsed.kind === 'ok') {
        expMap[adhocTarget.trim()] = targetRefParsed.value
      }
      const res = await monitoringApi.createSyncCheck({
        metric_key: adhocMetric,
        scope: adhocScope,
        base_period: adhocBase.trim(),
        target_period: adhocTarget.trim(),
        mode: adhocCheckMode,
        force_drill: true,
        tolerance_pp: tolParsed.value,
        expected_values: Object.keys(expMap).length > 0 ? expMap : undefined,
        expected_source: adhocRefSource.trim() || (Object.keys(expMap).length > 0 ? '业务手动录入外部参考' : undefined),
        investigation_mode: adhocMode,
      })
      toast.ok(
        res.status === 'blocked_by_data_quality'
          ? '核对检查已完成：检测到数据质量/口径阻断项，已阻止错误归因'
          : res.status === 'budget_limited' ? '诊断预算不足，已保留本次核验记录' : '指标检查与归因单已完成并封存',
      )
      navigate(`/monitoring/checks/${res.diagnosis_run_id}`)
    } catch (e) {
      toast.error(e)
    } finally {
      setAdhocBusy(false)
    }
  }

  const handleAsk = async (qText?: string, forceLive?: boolean) => {
    const q = (qText ?? question).trim()
    if (!q) return
    const request = sequence.current
    const live = forceLive ?? allowLiveExplore
    setAskBusy(true)
    try {
      const ans = incidentId
        ? await monitoringApi.askIncidentFollowUp(incidentId, q, live)
        : runId
          ? await monitoringApi.askCheckFollowUp(runId, q, live)
          : null
      if (ans && request === sequence.current) {
        setQaHistory((prev) => [...prev, ans])
        if (!qText) setQuestion('')
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setAskBusy(false)
    }
  }

  const handleSubmitReview = async () => {
    if (!incident || !reviewAction) return
    const refs = evidenceRefsInput
      .split(/[\n,，]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (reviewAction === 'confirm' && refs.length === 0) {
      toast.warn('确认原因时请提供至少一条可核实的证据引用，例如原始单据编号')
      return
    }
    setReviewBusy(true)
    try {
      const updated = await monitoringApi.applyIncidentAction(incident.id, {
        expected_revision: incident.revision,
        action: reviewAction,
        reason: reviewReason.trim() || `人工执行 ${reviewAction}`,
        root_cause_note: rootCauseNote.trim(),
        data_issue_flag: dataIssueFlag,
        improvement_action: improvementAction.trim(),
        evidence_refs: refs,
      })
      setIncident(updated)
      setReviewAction('confirm')
      reviewBasis.current = JSON.stringify([updated.revision, report?.diagnosis_run_id, report?.report_revision])
      setReviewReason('')
      setRootCauseNote('')
      setImprovementAction('')
      setDataIssueFlag(false)
      toast.ok('人工复核意见已持久化至异常时间线（未自动改动生产口径或监控规则）')
    } catch (e) {
      toast.error(e)
    } finally {
      setReviewBusy(false)
    }
  }

  const openEvidence = (ref?: string) => {
    setSelectedEvidenceRef(ref ?? null)
    setEvidenceDrawerOpen(true)
  }

  const handleReevaluate = async (useCurrentPolicy: boolean) => {
    if (!report?.diagnosis_run_id) return
    setReevalBusy(true)
    try {
      const res = await monitoringApi.reevaluateCheckReport(report.diagnosis_run_id, {
        use_current_policy: useCurrentPolicy,
        reason: useCurrentPolicy ? '按当前已发布规则重评（保留原报告）' : '按原冻结规则重评（保留原报告）',
      })
      toast.ok(useCurrentPolicy ? '已按当前规则生成新重评报告（原报告未改动）' : '已按原冻结规则生成重评报告（原报告未改动）')
      setEvidenceDrawerOpen(false)
      navigate(`/monitoring/checks/${res.diagnosis_run_id}`)
    } catch (e) {
      toast.error(e)
    } finally {
      setReevalBusy(false)
    }
  }

  const breakdowns = report?.dimension_breakdowns ?? []
  const activeBreakdown = breakdowns[activeDimIdx] ?? breakdowns[0] ?? null
  const l3 = ((report?.attribution_tree?.stages as Record<string, unknown> | undefined)?.l3_topology_events ?? {}) as Record<string, unknown>
  const enrichedEvents = (Array.isArray(l3.enriched_events) ? l3.enriched_events : []) as Array<Record<string, unknown>>
  const prunedEvents = (Array.isArray(l3.pruned_background_events) ? l3.pruned_background_events : []) as Array<Record<string, unknown>>
  const unverifiableEventBindings = (Array.isArray(l3.unverifiable_event_bindings) ? l3.unverifiable_event_bindings : []) as Array<Record<string, unknown>>
  const unconfirmedRuleBindings = (Array.isArray(l3.unconfirmed_event_rule_bindings) ? l3.unconfirmed_event_rule_bindings : []) as Array<Record<string, unknown>>
  const frozenPolicyIssues = (Array.isArray(l3.frozen_policy_issues) ? l3.frozen_policy_issues : []) as Array<Record<string, unknown>>
  const eventTimeIssues = (Array.isArray(l3.event_time_issues) ? l3.event_time_issues : []) as Array<Record<string, unknown>>
  const eventCompletenessIssues = (Array.isArray(l3.event_completeness_issues) ? l3.event_completeness_issues : []) as Array<Record<string, unknown>>
  const eventEvidenceCompleteness = (Array.isArray(l3.event_evidence_completeness) ? l3.event_evidence_completeness : []) as Array<Record<string, unknown>>
  const partialObservedEvents = (Array.isArray(l3.partial_observed_events) ? l3.partial_observed_events : []) as Array<Record<string, unknown>>
  const checkedEventWindows = (Array.isArray(l3.event_windows_checked) ? l3.event_windows_checked : []) as Array<Record<string, unknown>>

  // A chart is sorted by absolute size. Only the verified, signed ranking can name leaders.
  const ranking = report?.verified_claims?.find(c =>
    c.kind === 'ranking' && c.claim_id === `ranking.dimension.${breakdowns.indexOf(activeBreakdown)}`,
  )
  const deduction = activeBreakdown?.unallocated_deduction
  const quickQuestions = [
    ranking?.leaders?.length && activeBreakdown
      ? `如何核对「${activeBreakdown.dimension_label}=${ranking.leaders.join('、')}」对本次${ranking.direction === 'up' ? '上升' : '下降'}的贡献？`
      : deduction
        ? '如何核对各切片的扣减前产出和未分摊扣减？'
        : activeBreakdown ? '各维度切片的贡献有哪些可核实的依据？' : '两期指标是如何复算和核对的？',
    ...(checkedEventWindows.length || enrichedEvents.length || partialObservedEvents.length
      ? ['哪些事件与本次变化有关？还有什么证据缺口？'] : []),
    ...(activeBreakdown ? ['其他同类对象是否存在相同问题？'] : []),
    '最近三个月是否反复发生？',
    '哪些结论还需要业务人员确认？',
  ]

  const deltaUnit = useMemo(() => {
    if (!report) return ''
    return report.unit?.includes('%') ? '个百分点' : report.unit || ''
  }, [report])

  // ---------------------------------------------------------------------------
  // Landing View (/monitoring/attribution)
  // ---------------------------------------------------------------------------
  if (isLanding) {
    const metric = enabledMetrics.find(m => m.key === adhocMetric)
    const periodFormat = periodLabel(metric?.default_time_grain)
    const changeMetric = (key: string) => {
      setAdhocMetric(key)
      setAdhocScope({})
      setAdhocExplicitAll(false)
      setAdhocScopeError(null)
      setAdhocMetricCtx(null)
      setAdhocBase('')
      setAdhocTarget('')
      setAdhocBaseRef('')
      setAdhocTargetRef('')
      setAdhocRefSource('')
      setAdhocTolerance('0.05')
      setAdhocFormError(null)
    }
    const referenceHint = metric?.unit?.includes('%') ? '可选，支持 95 或 95%'
      : metric?.unit ? '可选，单位为' + metric.unit : '可选，填写数值'
    return (
      <MonitoringLayout
        title="智能监控 · 指标检查与归因单"
        subtitle="选指标 → 选对象 → 选基期和本期 → 自行核对检查 → 查看分视角归因与可追溯证据"
        onRefresh={() => void loadLanding()}
      >
        <div className="flex flex-col gap-5">
          {/* Primary Check & Attribution Workbench */}
          <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-fg">发起指标检查与归因单</h2>
                <p className="mt-0.5 text-2xs text-dim">
                  比较同一对象的两个统计期，或一次核对多个对象和期间。可选填外部参考值与容差。
                </p>
              </div>
              <div className="flex items-center gap-1 rounded-lg border bg-elev/50 p-0.5 text-2xs">
                <button
                  type="button"
                  data-testid="tab-single-check"
                  onClick={() => setLandingTab('single')}
                  className={clsx(
                    'rounded-md px-3 py-1 font-medium',
                    landingTab === 'single' ? 'bg-accent text-white' : 'text-dim hover:text-fg',
                  )}
                >
                  单对象两期检查与归因
                </button>
                <button
                  type="button"
                  data-testid="tab-batch-check"
                  onClick={() => setLandingTab('batch')}
                  className={clsx(
                    'rounded-md px-3 py-1 font-medium',
                    landingTab === 'batch' ? 'bg-accent text-white' : 'text-dim hover:text-fg',
                  )}
                >
                  多对象多期批量检查单
                </button>
              </div>
            </div>

            {landingTab === 'single' ? (
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 text-xs">
                <div className="flex flex-col gap-3">
                  <div>
                    <label className="mb-1 block text-2xs text-dim">1. 选择已发布业务指标</label>
                    <select
                      data-testid="check-metric-select"
                      className="field"
                      value={adhocMetric}
                      onChange={(e) => changeMetric(e.target.value)}
                    >
                      {enabledMetrics.length === 0 ? (
                        <option value="">暂无已启用指标（请先在业务建模中心发布）</option>
                      ) : (
                        enabledMetrics.map((m) => (
                          <option key={m.key} value={m.key}>
                            {m.name} ({m.key})
                          </option>
                        ))
                      )}
                    </select>
                  </div>

                  <div>
                    <label className="mb-1 block text-2xs text-dim">2. 选择检查对象范围</label>
                    <BusinessScopePicker
                      key={adhocMetric}
                      metricKey={adhocMetric}
                      scope={adhocScope}
                      explicitAllScope={adhocExplicitAll}
                      showTargetMode={false}
                      allowAdvancedJson={false}
                      onChange={({ scope, explicitAllScope, scopeError }) => {
                        setAdhocScope(scope)
                        setAdhocExplicitAll(explicitAllScope)
                        setAdhocScopeError(scopeError)
                      }}
                      onContextLoaded={(ctx) => {
                        setAdhocMetricCtx(ctx)
                        if (ctx.date_range.suggested_base_period) setAdhocBase(ctx.date_range.suggested_base_period)
                        if (ctx.date_range.suggested_target_period) setAdhocTarget(ctx.date_range.suggested_target_period)
                      }}
                    />
                  </div>
                </div>

                <div className="flex flex-col gap-3">
                  <div className="grid grid-cols-2 gap-2.5">
                    <div>
                      <label className="mb-1 block text-2xs text-dim">3. 对比基期</label>
                      <input
                        data-testid="check-base-period"
                        className="field mono"
                        value={adhocBase}
                        onChange={(e) => setAdhocBase(e.target.value)}
                        placeholder={periodFormat}
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-2xs text-dim">本期（目标期）</label>
                      <input
                        data-testid="check-target-period"
                        className="field mono"
                        value={adhocTarget}
                        onChange={(e) => setAdhocTarget(e.target.value)}
                        placeholder={periodFormat}
                      />
                    </div>
                  </div>

                  {/* Optional External Reference & Tolerance */}
                  <div className="rounded-lg border bg-elev/35 p-3 space-y-2">
                    <div className="text-2xs font-medium text-fg">
                      4. 外部参考值与核对容差（可选；留空则按独立复算或观测级边界执行）
                    </div>
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="mb-1 block text-[11px] text-dim">基期外部参考值</label>
                        <input
                          data-testid="check-base-ref"
                          className="field mono h-7 text-xs"
                          value={adhocBaseRef}
                          onChange={(e) => {
                            setAdhocBaseRef(e.target.value)
                            setAdhocFormError(null)
                          }}
                          placeholder={referenceHint}
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] text-dim">本期外部参考值</label>
                        <input
                          data-testid="check-target-ref"
                          className="field mono h-7 text-xs"
                          value={adhocTargetRef}
                          onChange={(e) => {
                            setAdhocTargetRef(e.target.value)
                            setAdhocFormError(null)
                          }}
                          placeholder={referenceHint}
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] text-dim">参考来源说明</label>
                        <input
                          className="field h-7 text-xs"
                          value={adhocRefSource}
                          onChange={(e) => setAdhocRefSource(e.target.value)}
                          placeholder="如 客户 BI 独立报表"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] text-dim">允许容差（0 表示零容差）</label>
                        <input
                          data-testid="check-tolerance"
                          className="field mono h-7 text-xs"
                          value={adhocTolerance}
                          onChange={(e) => {
                            setAdhocTolerance(e.target.value)
                            setAdhocFormError(null)
                          }}
                        />
                      </div>
                    </div>
                    {adhocFormError && (
                      <div
                        data-testid="single-check-form-error"
                        className="rounded border px-2.5 py-1.5 text-[11px] text-[var(--err)]"
                        style={{
                          borderColor: 'color-mix(in srgb, var(--err) 40%, var(--border))',
                          background: 'color-mix(in srgb, var(--err) 8%, transparent)',
                        }}
                      >
                        {adhocFormError}
                      </div>
                    )}
                  </div>

                  <div className="grid grid-cols-2 gap-2.5">
                    <div>
                      <label className="mb-1 block text-2xs text-dim">执行深度</label>
                      <select
                        className="field"
                        value={adhocCheckMode}
                        onChange={(e) => setAdhocCheckMode(e.target.value as typeof adhocCheckMode)}
                      >
                        <option value="diagnose">核对检查 + 自主归因（推荐）</option>
                        <option value="check">仅执行数据核对检查单</option>
                      </select>
                    </div>
                    <div>
                      <label className="mb-1 block text-2xs text-dim">调查模式</label>
                      <select
                        className="field"
                        value={adhocMode}
                        onChange={(e) => setAdhocMode(e.target.value as typeof adhocMode)}
                      >
                        <option value="deterministic">Deterministic（纯确定性）</option>
                        <option value="ai_assisted">AI Assisted（AI 证据解读）</option>
                        <option value="autonomous">Autonomous（AI 自主调查）</option>
                      </select>
                    </div>
                  </div>

                  <button
                    type="button"
                    data-testid="run-single-check-btn"
                    className="btn btn-primary mt-1 justify-center"
                    disabled={adhocBusy || !adhocMetric}
                    onClick={() => void handleRunAdhoc()}
                  >
                    <Play size={13} />
                    {adhocBusy ? '正在核对并生成归因单…' : '开始检查并生成归因单'}
                  </button>
                </div>
              </div>
            ) : (
              <BatchCheckSheetPanel
                key={adhocMetric}
                enabledMetrics={enabledMetrics}
                metricKey={adhocMetric}
                onMetricChange={changeMetric}
                metricContext={adhocMetricCtx}
              />
            )}
          </section>

          {/* Recent Incidents List */}
          <section className="rounded-xl border bg-panel">
            <div className="border-b px-4 py-3">
              <h2 className="text-sm font-semibold text-fg">近期异常归因列表</h2>
            </div>
            {loading ? (
              <div className="flex h-32 items-center justify-center gap-2 text-xs text-dim">
                <Spinner size={14} /> 加载中…
              </div>
            ) : recentIncidents.length === 0 ? (
              <div className="p-6 text-center text-xs text-dim">
                暂无持续监控异常事件，可直接使用上方检查单核对已发布指标并查看归因与证据。
              </div>
            ) : (
              <div className="divide-y">
                {recentIncidents.map((inc) => (
                  <Link
                    key={inc.id}
                    to={`/monitoring/incidents/${inc.id}`}
                    className="flex items-center justify-between gap-3 px-4 py-3 hover:bg-hover/40"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <SeverityBadge severity={inc.severity} />
                        <IncidentStateBadge state={inc.state} />
                        <span className="truncate text-xs font-semibold text-fg">{inc.summary_title}</span>
                      </div>
                      <div className="mt-1 text-2xs text-dim">
                        {inc.first_period} ~ {inc.latest_period} · {String(inc.summary_fact_card?.top_contributor ?? inc.scope_label)}
                      </div>
                    </div>
                    <span className="shrink-0 text-xs font-medium text-accent">打开详情 →</span>
                  </Link>
                ))}
              </div>
            )}
          </section>
        </div>
      </MonitoringLayout>
    )
  }

  // ---------------------------------------------------------------------------
  // Full Attribution Detail View (/monitoring/incidents/:id or /checks/:runId)
  // ---------------------------------------------------------------------------
  return (
    <MonitoringLayout
      title={incident ? incident.summary_title : report ? `${report.metric_name} · 单次归因详情` : '归因分析详情'}
      subtitle={
        report?.evidence_status === 'legacy'
          ? '早期检查记录 · 请先重评'
          : report
          ? `${report.scope_label} · 对比周期 ${report.base_period} → ${report.target_period} · 口径 v${report.metric_version}${report.definition_hash ? ` (${report.definition_hash.slice(0, 10)})` : ""}`
          : incident
            ? `${incident.scope_label} · ${incident.first_period} ~ ${incident.latest_period}`
            : ''
      }
      rechecking={rechecking}
      onRefresh={() => void loadDetail()}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          {report && report.supersession?.current !== false && (
            <Link
              to={`/monitoring/watches?from_check=${encodeURIComponent(report.diagnosis_run_id)}`}
              className="btn btn-sm btn-primary"
              data-testid="create-watch-from-check-btn"
            >
              从本次检查建持续跟踪
            </Link>
          )}
          {report && report.evidence_status !== "legacy" && (
            <button type="button" className="btn btn-sm" onClick={() => openEvidence()}>
              <FileSearch size={13} />
              证据抽屉 ({report.evidence_refs.length})
            </button>
          )}
          <Link to="/monitoring/incidents" className="btn btn-sm btn-ghost">
            <ArrowLeft size={13} />
            返回待处理
          </Link>
        </div>
      }
    >
      {loading ? (
        <div className="flex h-60 items-center justify-center gap-2 text-sm text-dim">
          <Spinner />
          正在加载归因报告与证据树…
        </div>
      ) : error ? (
        <div className="rounded-xl border bg-panel p-6 text-center">
          <p className="text-sm text-[var(--err)]">{error}</p>
          <button type="button" className="btn btn-sm mt-3" onClick={() => void loadDetail()}>
            重试
          </button>
        </div>
      ) : report?.evidence_status === 'legacy' ? (
        <section className="space-y-3 rounded-xl border bg-panel p-5 text-sm">
          <h2 className="font-semibold">历史检查</h2>
          <p>{report.summary_markdown}</p>
          <button type="button" disabled={reevalBusy} className="btn btn-sm btn-primary" onClick={() => void handleReevaluate(false)}>
            {reevalBusy ? '正在重评…' : '按原规则重评并保留原件'}
          </button>
        </section>
      ) : (
        <div className="flex flex-col gap-5">
          {/* A. Anomaly Overview Card */}
          <section data-testid="comparison-overview" className="rounded-xl border bg-panel p-5">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  {incident && <SeverityBadge severity={incident.severity} />}
                  {incident && <IncidentStateBadge state={incident.state} />}
                  <TrustBadge level={report?.trust_level ?? incident?.trust_level} />
                  {incident?.metric_recovered && (
                    <span
                      className="rounded px-2 py-0.5 text-2xs font-medium text-[var(--ok)]"
                      style={{ background: 'color-mix(in srgb, var(--ok) 14%, transparent)' }}
                    >
                      指标已恢复（复核态独立：{incident.resolution_state}）
                    </span>
                  )}
                </div>

                {incident?.incident_timing && (
                  <div className="mt-3 space-y-1 text-xs leading-relaxed text-dim" data-testid="incident-timing">
                    <p>
                      首次越线 {incident.incident_timing.onset_period ?? '待核实'} · 触发期 {incident.incident_timing.trigger_period}
                      {' · '}首次建单 {formatDateTime(incident.incident_timing.first_detected_at)}
                    </p>
                    {incident.incident_timing.limitation && <p className="text-fg">{incident.incident_timing.limitation}</p>}
                  </div>
                )}
                <div className="mt-3 flex flex-wrap items-baseline gap-4 tnum">
                  {report?.target_value != null && (
                    <button
                      type="button"
                      className="text-left hover:underline"
                      onClick={() => openEvidence(report.evidence_refs[0])}
                      title="点击查看指标计算与核验依据"
                    >
                      <span className="text-3xl font-bold tracking-tight text-fg">
                        {report.target_value.toFixed(2)}
                        <span className="ml-0.5 text-lg font-medium text-dim">{report.unit}</span>
                      </span>
                    </button>
                  )}
                  {report?.delta != null && (
                    <span
                      className="text-base font-semibold"
                      data-testid="comparison-delta"
                    >
                      {report.delta === 0 ? '持平' : <>
                        {report.delta > 0 ? '上升 ' : '下降 '}
                        {Math.abs(report.delta) < 0.01 ? '不足 0.01' : Math.abs(report.delta).toFixed(2)} {deltaUnit}
                      </>}
                    </span>
                  )}
                  {report?.base_value != null && (
                    <span className="text-xs text-dim">
                      对比基期 ({report.base_period})：{report.base_value.toFixed(2)}{report.unit}
                    </span>
                  )}
                </div>
              </div>

              {report && (
                <div className="flex flex-col items-end gap-1 text-right text-2xs text-dim">
                  <div>
                    范围：<b className="text-fg">{report.scope_label}</b>
                  </div>
                  <details className="max-w-full break-all">
                    <summary className="cursor-pointer">查看核对编号与分析方式</summary>
                    <div>运行编号 · {report.diagnosis_run_id}</div>
                    {report.manifest_hash && <div>证据清单指纹 · {report.manifest_hash}</div>}
                    <div>摘要模式 · {report.narrative_mode}</div>
                    {report.investigation?.investigation_mode && <div>调查模式 · {report.investigation.investigation_mode}</div>}
                  </details>
                </div>
              )}
            </div>

            {watchObs.length >= 2 && (
              <div className="mt-4 border-t pt-4">
                <TrendComparisonChart
                  title="关联监控近期趋势"
                  points={watchObs.map((o) => ({
                    period: o.period_end,
                    value: o.metric_value,
                    expected: o.expected_value,
                    gate_status: o.gate_status,
                  }))}
                  unit={report?.unit ?? ''}
                  height={165}
                />
              </div>
            )}
          </section>

          {report && (
            <>
              {/* Self-Auditable Check Sheet Card */}
              {report.check_sheet && (
                <CheckSheetCard
                  checkSheet={report.check_sheet}
                  onOpenEvidence={() => openEvidence(report.evidence_refs[0])}
                />
              )}

              {canBuild && !rechecking && <ReportPlans key={report.diagnosis_run_id} runId={report.diagnosis_run_id}/>}

              {/* B. AI Analysis Summary + 4-Tier Epistemic Conclusions */}
              <section className="rounded-xl border bg-panel p-5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Sparkles size={16} className="text-accent" />
                    <h2 className="text-sm font-semibold text-fg">归因摘要与核验依据</h2>
                  </div>
                  <span className="text-2xs text-faint">
                    数值由程序计算，事件与原因需分别核实
                  </span>
                </div>

                {report.narrative_guard_violations.length > 0 && (
                  <div
                    className="mt-3 rounded-lg border px-3 py-2 text-2xs"
                    style={{
                      background: 'color-mix(in srgb, var(--warn) 10%, transparent)',
                      borderColor: 'color-mix(in srgb, var(--warn) 35%, var(--border))',
                      color: 'var(--warn)',
                    }}
                  >
                    {report.narrative_guard_violations.every((v) => v.code === 'ai_narrative_error' || v.code === 'narrative_unavailable')
                      ? '模型调用不可用，已安全回退确定性事实卡：'
                      : '语义校验拦截了模型表述偏差并已安全回退确定性事实卡：'}
                    {report.narrative_guard_violations.map((v) => v.message).join('；')}
                  </div>
                )}

                <div
                  className="mt-3 rounded-lg border p-4 text-xs leading-relaxed"
                  style={{
                    background: 'color-mix(in srgb, var(--accent) 5%, var(--bg-elev))',
                    borderColor: 'color-mix(in srgb, var(--accent) 22%, var(--border))',
                  }}
                >
                  <div data-testid="monitoring-summary" data-run-id={report.diagnosis_run_id}>
                    <Markdown text={report.summary_markdown} />
                  </div>
                </div>

                {!rechecking && <ClaimEvidence report={report} onLoss={loadDetail} />}

                {/* Four-Tier Explicit Cards */}
                <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2">
                  {/* Tier 1: Verified Facts */}
                  <div className="rounded-lg border bg-elev/40 p-3.5">
                    <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--ok)]">
                      <ShieldCheck size={14} />
                      1. 已验证的计算事实 ({report.conclusions.verified_facts.length})
                    </div>
                    <ul className="mt-2 space-y-1.5 text-xs text-fg">
                      {report.conclusions.verified_facts.map((item, idx) => (
                        <li key={idx} className="leading-relaxed">
                          • {String(item.claim || '')}
                        </li>
                      ))}
                    </ul>
                  </div>

                  {/* Tier 2: Quantified Contributions */}
                  <div className="rounded-lg border bg-elev/40 p-3.5">
                    <div className="flex items-center gap-1.5 text-xs font-semibold text-accent">
                      <GitBranch size={14} />
                      2. 已量化的变化贡献 ({report.conclusions.quantified_contributions.length})
                    </div>
                    <ul className="mt-2 space-y-1.5 text-xs text-fg">
                      {report.conclusions.quantified_contributions.length === 0 ? (
                        <li className="text-dim">未生成闭合的构成因子或维度贡献（已安全停止在可验证层）。</li>
                      ) : (
                        report.conclusions.quantified_contributions.slice(0, 6).map((item, idx) => (
                          <li key={idx} className="leading-relaxed">
                            • {String(item.claim || '')}
                          </li>
                        ))
                      )}
                    </ul>
                  </div>

                  {/* Tier 3: Evidenced Associations (NON-CAUSAL!) */}
                  <div className="rounded-lg border bg-elev/40 p-3.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-fg">
                        <Compass size={14} className="text-accent" />
                        3. 有证据支持的关联原因 ({report.conclusions.evidenced_associations.length})
                      </span>
                      <span className="rounded bg-hover px-1.5 py-0.5 text-[10px] text-dim">非因果定论</span>
                    </div>
                    <ul className="mt-2 space-y-2 text-xs text-fg">
                      {report.conclusions.evidenced_associations.length === 0 ? (
                        eventCompletenessIssues.length > 0 ? (
                          <li className="space-y-2">
                            <div
                              className="rounded border px-2.5 py-2 text-2xs"
                              style={{
                                borderColor: 'color-mix(in srgb, var(--warn) 45%, var(--border))',
                                background: 'color-mix(in srgb, var(--warn) 10%, var(--bg-panel))',
                              }}
                            >
                              <div className="font-semibold text-[var(--warn)]">
                                事件取证在查询预算内未读全（不作「未命中」或显著关联结论）
                              </div>
                              <div className="mt-0.5 text-fg">
                                主指标与构成因子核验保持有效；以下保留截断前已扫描到的原始记录供复核（详见第 4 栏改进建议）。
                              </div>
                            </div>
                            {partialObservedEvents.map((po, pIdx) => {
                              const sRows = Array.isArray(po.sample_rows) ? (po.sample_rows as Array<Record<string, unknown>>) : []
                              const sr0 = sRows[0]
                              const isHist = String(po.coverage_status || '') === 'history_baseline_incomplete'
                              return (
                                <div key={`po-t3-${pIdx}`} className="rounded border bg-panel px-2.5 py-1.5 text-2xs space-y-1">
                                  <div className="flex flex-wrap items-center gap-1.5">
                                    <span className="rounded bg-[var(--warn)]/15 px-1.5 py-0.5 text-[10px] font-medium text-[var(--warn)]">
                                      {isHist ? '历史基线未读全 · 仅保留当期记录' : '当期取证未读全 · 仅已见记录'}
                                    </span>
                                    <b className="mono text-fg">{String(po.event_type || '')}</b>
                                    {Boolean(po.channel_label) && (
                                      <span className="mono text-dim">通道：{String(po.channel_label)}</span>
                                    )}
                                  </div>
                                  <div className="text-dim">{String(po.completeness_note || '')}</div>
                                  {sr0 && (
                                    <div className="flex flex-wrap gap-1.5 text-[10px] text-dim">
                                      {Boolean(sr0.business_period) && (
                                        <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                          业务期：{String(sr0.business_period)}
                                        </span>
                                      )}
                                      {Boolean(sr0.event_timestamp) && (
                                        <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                          时间：{String(sr0.event_timestamp)}
                                        </span>
                                      )}
                                      {(Boolean(sr0.source_record_id) || Boolean(sr0.trace_ref)) && (
                                        <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono text-accent">
                                          {sr0.source_record_id
                                            ? `记录标识：${String(sr0.source_record_id)}`
                                            : `追溯引用：${String(sr0.trace_ref)}`}
                                        </span>
                                      )}
                                    </div>
                                  )}
                                </div>
                              )
                            })}
                          </li>
                        ) : (
                          <li className="text-dim">
                            {report.status === 'budget_limited'
                              ? '诊断已达预算上限，事件取证未完成。'
                              : report.status === 'blocked_by_data_quality' || report.mode === 'check' || report.attribution_tree == null
                              ? '尚未执行事件核查：因前置数据质量/口径核对被阻断或当前仅执行纯核对检查，未发起事件取证（不等同于已查无记录）。'
                              : unverifiableEventBindings.length > 0
                                ? '事件归属无法核实：已按安全边界停止跨上级关联取证（详见第 4 栏）。'
                                : frozenPolicyIssues.length > 0
                                  ? '历史规则快照受限：已按安全边界停止事件取证（详见第 4 栏）。'
                                  : '在当前允许取证窗口内未命中已确认的关联事件或上游伴随波动。'}
                          </li>
                        )
                      ) : (
                        report.conclusions.evidenced_associations.map((item, idx) => {
                          const ew = (item.event_window as Record<string, unknown> | undefined) ?? null
                          return (
                            <li key={idx} className="leading-relaxed space-y-1">
                              <div>• {String(item.claim || '')}</div>
                              {item.kind === 'enriched_event' && (
                                <div className="ml-3 flex flex-wrap gap-1.5 text-[10px] text-dim">
                                  {Boolean(item.full_object_label) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 text-fg">
                                      对象：{String(item.full_object_label)}
                                    </span>
                                  )}
                                  {Boolean(item.business_period) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono">
                                      业务期：{String(item.business_period)}
                                    </span>
                                  )}
                                  {Boolean(item.event_timestamp) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono">
                                      时间：{String(item.event_timestamp)}{item.timezone ? ` (${String(item.timezone)})` : ''}
                                    </span>
                                  )}
                                  {Boolean(item.applied_tz_basis) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono">
                                      时间归属：{String(item.applied_tz_basis)}
                                    </span>
                                  )}
                                  {Boolean(item.channel_label) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono">
                                      来源通道：{String(item.channel_label)}
                                    </span>
                                  )}
                                  {(Boolean(item.source_record_id) || Boolean(item.trace_ref)) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono text-accent">
                                      {item.source_record_id ? `记录标识：${String(item.source_record_id)}` : `追溯引用：${String(item.trace_ref)}`}
                                    </span>
                                  )}
                                  {Boolean(item.trace_degraded) && (
                                    <span className="rounded border border-[var(--warn)]/40 bg-panel px-1.5 py-0.5 text-[var(--warn)]">
                                      无主键 · 追溯降级
                                    </span>
                                  )}
                                  {ew && Boolean(ew.start_period) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono">
                                      窗口：{String(ew.start_period)}~{String(ew.end_period)} (lag={String(ew.lag_periods ?? 0)})
                                    </span>
                                  )}
                                  {Boolean(item.rule_version) && (
                                    <span className="rounded border bg-panel px-1.5 py-0.5 mono">
                                      规则：{String(item.rule_version)}
                                    </span>
                                  )}
                                </div>
                              )}
                            </li>
                          )
                        })
                      )}
                    </ul>
                  </div>

                  {/* Tier 4: Pending Onsite Verification */}
                  <div className="rounded-lg border bg-elev/40 p-3.5">
                    <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--warn)]">
                      <HelpCircle size={14} />
                      4. 尚待现场核实的原因 ({report.conclusions.pending_verification.length})
                    </div>
                    <ul className="mt-2 space-y-1.5 text-xs text-fg">
                      {report.conclusions.pending_verification.map((item, idx) => (
                        <li key={idx} className="leading-relaxed">
                          <div className="flex flex-wrap items-center gap-1.5">
                            {Boolean(item.status_label) && (
                              <span
                                className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                                style={{
                                  background:
                                    item.code === 'event_ownership_unverifiable' ||
                                    item.code === 'current_event_evidence_incomplete' ||
                                    item.code === 'history_event_evidence_incomplete' ||
                                    item.kind === 'factor_not_computable'
                                      ? 'color-mix(in srgb, var(--err) 14%, transparent)'
                                      : 'color-mix(in srgb, var(--warn) 14%, transparent)',
                                  color:
                                    item.code === 'event_ownership_unverifiable' ||
                                    item.code === 'current_event_evidence_incomplete' ||
                                    item.code === 'history_event_evidence_incomplete' ||
                                    item.kind === 'factor_not_computable'
                                      ? 'var(--err)'
                                      : 'var(--warn)',
                                }}
                              >
                                {String(item.status_label)}
                              </span>
                            )}
                            <span>• {String(item.claim || '')}</span>
                          </div>
                          {Boolean(item.action) && (
                            <span className="block pl-3 text-2xs text-dim">建议：{String(item.action)}</span>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              </section>

              {report.diagnosis_run_id && report.report_revision && report.evidence_status === 'verified' && report.supersession?.current && (
                <>
                  {canBuild && report.cases_enabled && (
                    <Link className="text-xs text-accent hover:underline" to={`/monitoring/reviews?caseRun=${encodeURIComponent(report.diagnosis_run_id)}`}>
                      查看现场复核与案例
                    </Link>
                  )}
                  <InvestigationPanel key={`investigation-${report.diagnosis_run_id}`} runId={report.diagnosis_run_id} revision={report.report_revision} />
                  {canBuild && <MonitoringScenarioPanel key={`scenario-${report.diagnosis_run_id}`} runId={report.diagnosis_run_id} rechecking={rechecking} />}
                </>
              )}

              {/* C & D. Contribution Charts & Interactive Expandable Attribution Tree */}
              {report.check_sheet && !report.check_sheet.attribution_allowed ? (
                <section className="rounded-xl border border-[var(--err)]/40 bg-panel p-5 text-xs space-y-1.5">
                  <div className="flex items-center gap-2 font-semibold text-[var(--err)]">
                    <AlertTriangle size={15} />
                    已按可信计算门禁阻断量化归因（未展示因子拆解或维度贡献）
                  </div>
                  <p className="text-dim">
                    请先根据上方检查单核对数据完整性、口径版本和参考差值，处理阻断原因后再发起归因分析。
                  </p>
                </section>
              ) : (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-elev/40 px-3.5 py-2 text-2xs text-dim">
                    <span>
                      <b className="text-fg">分析视角隔离说明：</b>
                      {report.check_sheet?.perspectives_separation_note ||
                        '左侧「视角 A：构成因子分解（L1 乘法闭合）」与右侧「视角 B：业务维度下钻（L2 单维度独立切面）」相互独立，严禁跨视角或跨维度直接相加。'}
                    </span>
                  </div>
                  <section className="grid grid-cols-1 gap-5 lg:grid-cols-2">
                {/* L1 Factor Decomposition Chart */}
                {report.factor_decomposition.performed && report.factor_decomposition.factors.length > 0 ? (
                  <ContributionBarChart
                    title="L1 构成因子贡献拆解（LMDI / 闭合分解）"
                    closureVerified={report.factor_decomposition.closure_verified}
                    residual={report.factor_decomposition.residual}
                    items={report.factor_decomposition.factors.map((f) => ({
                      label: f.metric_name,
                      sublabel: `${f.base_value} → ${f.target_value}`,
                      contribution: f.contribution_display,
                      unit: f.contribution_unit || deltaUnit,
                      share: f.share,
                    }))}
                  />
                ) : (
                  <div className="rounded-xl border bg-panel p-4 text-xs text-dim space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h4 className="font-semibold text-fg">L1 构成因子拆解</h4>
                      {report.factor_decomposition.status &&
                        report.factor_decomposition.status.startsWith('factor_') && (
                          <span
                            className="rounded px-2 py-0.5 text-[10px] font-medium"
                            style={{
                              background: 'color-mix(in srgb, var(--warn) 14%, transparent)',
                              color: 'var(--warn)',
                            }}
                          >
                            因子当前范围不可计算（主指标监控正常）
                          </span>
                        )}
                    </div>
                    <p>{report.factor_decomposition.note || '当前指标未配置已确认的闭合因子分解关系。'}</p>
                    {Boolean((report.factor_decomposition.applicable_scope as Record<string, unknown> | undefined)?.scope_restriction) && (
                      <p className="text-[11px] text-faint">
                        适用范围说明：{String((report.factor_decomposition.applicable_scope as Record<string, unknown>).scope_restriction)}
                      </p>
                    )}
                  </div>
                )}

                {/* L2 Dimension Breakdown Chart (independent per dimension!) */}
                <div className="flex flex-col gap-2">
                  {breakdowns.length > 1 && (
                    <div className="flex flex-wrap gap-1.5">
                      {breakdowns.map((b, idx) => (
                        <button
                          key={b.dimension_key}
                          type="button"
                          onClick={() => setActiveDimIdx(idx)}
                          className={clsx(
                            'rounded-md px-2.5 py-1 text-2xs font-medium',
                            idx === activeDimIdx ? 'bg-accent text-white' : 'border bg-panel text-dim hover:text-fg',
                          )}
                        >
                          按「{b.dimension_label}」独立切面
                        </button>
                      ))}
                    </div>
                  )}
                  {activeBreakdown && activeBreakdown.top_items.length > 0 ? (
                    <div data-testid="dimension-chart">
                      {deduction && (
                        <p className="mb-2 text-xs leading-relaxed text-dim">
                          切片按扣减前产出拆解。{deduction.note}
                        </p>
                      )}
                      <ContributionBarChart
                        title={`L2 业务维度下钻 · ${activeBreakdown.dimension_label}`}
                        closureVerified={activeBreakdown.closure_verified}
                        nonAdditiveWarning
                        items={[
                          ...activeBreakdown.top_items.map((it) => {
                            const rawDelta = (it as Record<string, unknown>).delta
                            return {
                              label: it.slice,
                              sublabel:
                                it.base_value != null && it.target_value != null
                                  ? `${it.base_value} → ${it.target_value}`
                                  : undefined,
                              contribution: it.contribution_display ?? it.contribution,
                              delta: typeof rawDelta === 'number' ? rawDelta : null,
                              unit: activeBreakdown.contribution_unit || deltaUnit,
                              share: it.share,
                              rateEffect: it.rate_effect,
                              mixEffect: it.mix_effect,
                            }
                          }),
                          ...(activeBreakdown.others
                            ? [
                                {
                                  label: `${activeBreakdown.others.slice} (${activeBreakdown.others.count}项)`,
                                  contribution: activeBreakdown.others.contribution_display,
                                  unit: activeBreakdown.contribution_unit || deltaUnit,
                                },
                              ]
                            : []),
                          ...(deduction ? [{
                            label: '未分摊扣减',
                            sublabel: `${deduction.base_deduction} → ${deduction.target_deduction}`,
                            contribution: deduction.contribution_display,
                            unit: deduction.contribution_unit,
                          }] : []),
                        ]}
                      />
                    </div>
                  ) : (
                    <div className="rounded-xl border bg-panel p-4 text-xs text-dim">
                      <h4 className="font-semibold text-fg">L2 业务维度下钻</h4>
                      <p className="mt-2">{activeBreakdown?.note || '当前无可进一步下钻的未锁定业务维度。'}</p>
                    </div>
                  )}
                </div>
              </section>
                </>
              )}

              {/* Expandable Interactive Attribution Tree + Reusable AttributionFunnelCard */}
              <section className="rounded-xl border bg-panel p-5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <GitBranch size={15} className="text-accent" />
                    <h2 className="text-sm font-semibold text-fg">交互式归因证据树</h2>
                    <span className="text-2xs text-faint">指标 → 构成因子 → 业务维度对象 → 关联事件</span>
                  </div>
                  {report.attribution_tree && (
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      onClick={() => setShowFunnelCard((s) => !s)}
                    >
                      {showFunnelCard ? '隐藏 Harness 漏斗视图' : '展开 Harness 漏斗原卡片'}
                    </button>
                  )}
                </div>

                {/* Interactive Tree Nodes */}
                <div className="mt-3 flex flex-col gap-2 text-xs">
                  {/* Root */}
                  <div className="rounded-lg border bg-elev/40 p-3">
                    <button
                      type="button"
                      className="flex w-full items-center justify-between text-left"
                      onClick={() => setTreeExpanded((s) => ({ ...s, root: !s.root }))}
                    >
                      <span className="inline-flex items-center gap-1.5 font-semibold text-fg">
                        {treeExpanded.root ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                        根指标：{report.metric_name}（{report.scope_label}）
                      </span>
                      <span className="tnum font-semibold text-[var(--err)]">
                        {report.delta != null ? `${report.delta > 0 ? '+' : ''}${report.delta.toFixed(2)} ${deltaUnit}` : '—'}
                      </span>
                    </button>

                    {treeExpanded.root && (
                      <div className="mt-2.5 ml-4 border-l pl-4 space-y-2.5">
                        {/* L1 Branch */}
                        <div>
                          <button
                            type="button"
                            className="inline-flex items-center gap-1 font-medium text-fg"
                            onClick={() => setTreeExpanded((s) => ({ ...s, l1: !s.l1 }))}
                          >
                            {treeExpanded.l1 ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            L1 构成因子 ({report.factor_decomposition.factors.length})
                          </button>
                          {treeExpanded.l1 && (
                            <div className="mt-1.5 ml-4 space-y-1">
                              {report.factor_decomposition.factors.map((f) => (
                                <div key={f.metric_key} className="flex items-center justify-between rounded bg-panel px-2.5 py-1.5 border tnum">
                                  <span>{f.metric_name}（{f.base_value} → {f.target_value}）</span>
                                  <button type="button" className="font-semibold text-accent hover:underline" onClick={() => openEvidence()}>
                                    {typeof f.contribution_display === 'number' && Number.isFinite(f.contribution_display)
                                      ? `${f.contribution_display > 0 ? '+' : ''}${f.contribution_display.toFixed(2)} ${f.contribution_unit || deltaUnit}`
                                      : '—'}
                                  </button>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>

                        {/* L2 Branch */}
                        <div>
                          <button
                            type="button"
                            className="inline-flex items-center gap-1 font-medium text-fg"
                            onClick={() => setTreeExpanded((s) => ({ ...s, l2: !s.l2 }))}
                          >
                            {treeExpanded.l2 ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            L2 业务维度切片 ({breakdowns.length} 个独立维度)
                          </button>
                          {treeExpanded.l2 && (
                            <div className="mt-1.5 ml-4 space-y-1.5">
                              {breakdowns.map((bd) => (
                                <div key={bd.dimension_key} data-testid="dimension-tree" className="rounded border bg-panel p-2">
                                  <div className="text-2xs font-medium text-dim">
                                    维度：{bd.dimension_label}{bd.unallocated_deduction && ' · 按扣减前产出拆解'}
                                  </div>
                                  <div className="mt-1 flex flex-wrap gap-1.5">
                                    {[
                                      ...bd.top_items,
                                      ...(bd.others ? [bd.others] : []),
                                      ...(bd.unallocated_deduction ? [{
                                        slice: '未分摊扣减',
                                        contribution_display: bd.unallocated_deduction.contribution_display,
                                        contribution: bd.unallocated_deduction.contribution_display,
                                      }] : []),
                                    ].map((it, index) => {
                                      const cVal = typeof it.contribution_display === 'number' && Number.isFinite(it.contribution_display)
                                        ? it.contribution_display
                                        : typeof it.contribution === 'number' && Number.isFinite(it.contribution)
                                          ? it.contribution
                                          : null
                                      const rawDelta = (it as Record<string, unknown>).delta
                                      const dVal = typeof rawDelta === 'number' && Number.isFinite(rawDelta) ? rawDelta : null
                                      const showVal = cVal ?? dVal
                                      return (
                                        <button
                                          key={index}
                                          type="button"
                                          onClick={() => openEvidence()}
                                          className="rounded-md border bg-elev px-2 py-1 text-2xs tnum hover:border-[var(--accent)]"
                                        >
                                          {it.slice}:{' '}
                                          <b style={{ color: (showVal ?? 0) < 0 ? 'var(--err)' : 'var(--ok)' }}>
                                            {cVal != null
                                              ? `${cVal > 0 ? '+' : ''}${cVal.toFixed(2)} ${bd.contribution_unit || deltaUnit}`
                                              : dVal != null
                                                ? `变化 ${dVal > 0 ? '+' : ''}${dVal.toFixed(2)}`
                                                : '—'}
                                          </b>
                                        </button>
                                      )
                                    })}
                                  </div>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>

                        {/* L3 Events Branch */}
                        <div>
                          <button
                            type="button"
                            className="inline-flex items-center gap-1 font-medium text-fg"
                            onClick={() => setTreeExpanded((s) => ({ ...s, l3: !s.l3 }))}
                          >
                            {treeExpanded.l3 ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            L3 关联业务事件 ({enrichedEvents.length} 富集线索 / {prunedEvents.length} 已排除背景)
                          </button>
                          {treeExpanded.l3 && (
                            <div className="mt-1.5 ml-4 space-y-1.5">
                              {unverifiableEventBindings.map((uv, idx) => (
                                <div
                                  key={`uv-${idx}`}
                                  className="rounded border px-2.5 py-2 text-2xs"
                                  style={{
                                    borderColor: 'color-mix(in srgb, var(--err) 40%, var(--border))',
                                    background: 'color-mix(in srgb, var(--err) 8%, var(--bg-panel))',
                                  }}
                                >
                                  <div className="font-semibold text-[var(--err)]">
                                    [事件归属无法核实] {String(uv.entity_label || uv.entity_key || '事件流')}
                                  </div>
                                  <div className="mt-0.5 text-fg">{String(uv.reason || '')}</div>
                                  {Boolean(uv.action) && (
                                    <div className="mt-0.5 text-dim">下一步：{String(uv.action)}</div>
                                  )}
                                </div>
                              ))}
                              {unconfirmedRuleBindings.map((ur, idx) => (
                                <div
                                  key={`ur-${idx}`}
                                  className="rounded border px-2.5 py-1.5 text-2xs"
                                  style={{
                                    borderColor: 'color-mix(in srgb, var(--warn) 40%, var(--border))',
                                    background: 'color-mix(in srgb, var(--warn) 8%, var(--bg-panel))',
                                  }}
                                >
                                  <span className="font-semibold text-[var(--warn)]">[规则未确认 · 保守当期]</span>{' '}
                                  <span className="text-dim">{String(ur.reason || ur.note || '')}</span>
                                </div>
                              ))}
                              {frozenPolicyIssues.map((fi, idx) => (
                                <div
                                  key={`fi-${idx}`}
                                  className="rounded border px-2.5 py-2 text-2xs"
                                  style={{
                                    borderColor: 'color-mix(in srgb, var(--err) 40%, var(--border))',
                                    background: 'color-mix(in srgb, var(--err) 8%, var(--bg-panel))',
                                  }}
                                >
                                  <div className="font-semibold text-[var(--err)]">
                                    [{String(fi.label || '历史规则不可精确重现')}] {String(fi.entity_label || fi.entity_key || '')}
                                  </div>
                                  <div className="mt-0.5 text-fg">{String(fi.reason || '')}</div>
                                  {Boolean(fi.action) && <div className="mt-0.5 text-dim">下一步：{String(fi.action)}</div>}
                                </div>
                              ))}
                              {eventTimeIssues.map((ti, idx) => (
                                <div
                                  key={`ti-${idx}`}
                                  className="rounded border px-2.5 py-2 text-2xs"
                                  style={{
                                    borderColor: 'color-mix(in srgb, var(--warn) 40%, var(--border))',
                                    background: 'color-mix(in srgb, var(--warn) 8%, var(--bg-panel))',
                                  }}
                                >
                                  <div className="font-semibold text-[var(--warn)]">
                                    [{String(ti.label || '部分事件时间无法可靠归属')}]
                                  </div>
                                  <div className="mt-0.5 text-fg">{String(ti.reason || '')}</div>
                                </div>
                              ))}
                              {eventEvidenceCompleteness.length > 0 && (
                                <div className="flex flex-wrap gap-1.5 text-[10px]">
                                  {eventEvidenceCompleteness.map((ec, idx) => {
                                    const okComp = ec.complete === true
                                    const stageLbl = String(ec.stage || '') === 'self_history' ? '历史基线' : '当期窗口'
                                    return (
                                      <span
                                        key={`ec-${idx}`}
                                        className="rounded border px-1.5 py-0.5 mono"
                                        style={{
                                          borderColor: okComp
                                            ? 'color-mix(in srgb, var(--ok) 35%, var(--border))'
                                            : 'color-mix(in srgb, var(--err) 45%, var(--border))',
                                          color: okComp ? 'var(--ok)' : 'var(--err)',
                                        }}
                                      >
                                        {stageLbl}：{okComp ? '取证完整' : '取证未读全'}（{String(ec.pages_fetched ?? 0)}页 / {String(ec.rows_scanned ?? 0)}条）
                                      </span>
                                    )
                                  })}
                                </div>
                              )}
                              {eventCompletenessIssues.map((ci, idx) => (
                                <div
                                  key={`ci-${idx}`}
                                  className="rounded border px-2.5 py-2 text-2xs"
                                  style={{
                                    borderColor: 'color-mix(in srgb, var(--err) 45%, var(--border))',
                                    background: 'color-mix(in srgb, var(--err) 8%, var(--bg-panel))',
                                  }}
                                >
                                  <div className="font-semibold text-[var(--err)]">
                                    [{String(ci.label || '事件取证未读全')}] {String(ci.channel_label || ci.entity_label || '')}
                                  </div>
                                  <div className="mt-0.5 text-fg">{String(ci.reason || '')}</div>
                                  {Boolean(ci.action) && <div className="mt-0.5 text-dim">处理建议：{String(ci.action)}</div>}
                                </div>
                              ))}
                              {partialObservedEvents.map((po, idx) => {
                                const sRows = Array.isArray(po.sample_rows) ? (po.sample_rows as Array<Record<string, unknown>>) : []
                                const sr0 = sRows[0]
                                return (
                                  <div key={`po-l3-${idx}`} className="rounded border bg-panel px-2.5 py-2 text-2xs space-y-1">
                                    <div className="flex flex-wrap items-center justify-between gap-2">
                                      <span>
                                        <b className="mono text-fg">{String(po.event_type || '')}</b> ·{' '}
                                        <span className="text-[var(--warn)]">
                                          {String(po.coverage_status || '') === 'history_baseline_incomplete'
                                            ? '历史基线未读全（保留当期原始记录，不作突发定性）'
                                            : '当期取证未读全（仅截断前已见原始记录，非完整计数）'}
                                        </span>
                                      </span>
                                      {Boolean(po.sample_query_ref || po.stat_query_ref) && (
                                        <button
                                          type="button"
                                          className="mono text-accent hover:underline"
                                          onClick={() => openEvidence(String(po.sample_query_ref || po.stat_query_ref))}
                                        >
                                          证据 {String(po.sample_query_ref || po.stat_query_ref)}
                                        </button>
                                      )}
                                    </div>
                                    {sr0 && (
                                      <div className="flex flex-wrap gap-1.5 text-[10px] text-dim">
                                        {Boolean(sr0.full_object_label || po.full_object_label) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 text-fg">
                                            完整对象：{String(sr0.full_object_label || po.full_object_label)}
                                          </span>
                                        )}
                                        {Boolean(sr0.business_period) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            业务期：{String(sr0.business_period)}
                                          </span>
                                        )}
                                        {Boolean(sr0.event_timestamp) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            原始时间：{String(sr0.event_timestamp)}
                                          </span>
                                        )}
                                        {(Boolean(sr0.source_record_id) || Boolean(sr0.trace_ref)) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono text-accent">
                                            {sr0.source_record_id
                                              ? `记录标识：${String(sr0.source_record_id)}`
                                              : `追溯引用：${String(sr0.trace_ref)}`}
                                          </span>
                                        )}
                                      </div>
                                    )}
                                  </div>
                                )
                              })}
                              {enrichedEvents.length === 0 ? (
                                unverifiableEventBindings.length === 0 &&
                                eventCompletenessIssues.length === 0 &&
                                frozenPolicyIssues.length === 0 ? (
                                  <div className="text-2xs text-faint">当前允许取证窗口内未检出显著富集关联事件</div>
                                ) : null
                              ) : (
                                enrichedEvents.map((ev, idx) => {
                                  const liftVal = typeof ev.lift === 'number' && Number.isFinite(ev.lift) ? ev.lift : null
                                  const ctrlSize = Number(ev.ctrl_cohort_size ?? 0)
                                  const ctrlHits = Number(ev.ctrl_hit_entities ?? 0)
                                  const liftText =
                                    liftVal != null && !(ctrlSize === 0 || (ctrlHits === 0 && liftVal >= 99))
                                      ? `富集 ${liftVal}x`
                                      : String(
                                          ev.lift_note ||
                                            (ctrlSize === 0
                                              ? '无有效对照组，仅展示命中频次（不计算富集倍数）'
                                              : '对照组零命中，不展示虚高倍数'),
                                        )
                                  const sampleRows = Array.isArray(ev.sample_rows) ? (ev.sample_rows as Array<Record<string, unknown>>) : []
                                  const firstSample = sampleRows[0]
                                  const evWin = (ev.event_window as Record<string, unknown> | undefined) ?? null
                                  const sampleDetailTxt = firstSample ? formatSampleDetailFields(firstSample) : ''
                                  return (
                                    <div key={idx} className="rounded border bg-panel px-2.5 py-2 text-2xs space-y-1.5">
                                      <div className="flex flex-wrap items-center justify-between gap-2">
                                        <span>
                                          <b className="mono text-fg">{String(ev.event_type)}</b> · 异动组 {String(ev.anom_hit_entities)}/{String(ev.anom_cohort_size)} vs 对照组 {String(ev.ctrl_hit_entities)}/{String(ev.ctrl_cohort_size)}（{liftText}）
                                        </span>
                                        <div className="flex items-center gap-2">
                                          <span className="rounded bg-hover px-1.5 py-0.5 text-[10px] text-dim">
                                            关联线索 · 待现场核实
                                          </span>
                                          {Boolean(ev.stat_query_ref) && (
                                            <button
                                              type="button"
                                              className="mono text-accent hover:underline"
                                              onClick={() => openEvidence(String(ev.stat_query_ref))}
                                            >
                                              证据 {String(ev.stat_query_ref)}
                                            </button>
                                          )}
                                        </div>
                                      </div>
                                      <div className="flex flex-wrap gap-1.5 text-[10px] text-dim">
                                        {Boolean(firstSample?.full_object_label || ev.full_object_label) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 text-fg">
                                            完整对象：{String(firstSample?.full_object_label || ev.full_object_label)}
                                          </span>
                                        )}
                                        {Boolean(firstSample?.business_period) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            业务期：{String(firstSample?.business_period)}
                                          </span>
                                        )}
                                        {Boolean(firstSample?.event_timestamp) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            原始时间：{String(firstSample?.event_timestamp)} ({String(firstSample?.timezone || ev.timezone || '')})
                                          </span>
                                        )}
                                        {Boolean(firstSample?.applied_tz_basis) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            时间归属：{String(firstSample?.applied_tz_basis)}
                                          </span>
                                        )}
                                        {Boolean(ev.channel_label || firstSample?.channel_label) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            通道：{String(ev.channel_label || firstSample?.channel_label)}
                                          </span>
                                        )}
                                        {(Boolean(firstSample?.source_record_id) || Boolean(firstSample?.trace_ref)) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono text-accent">
                                            {firstSample?.source_record_id
                                              ? `来源标识：${String(firstSample.source_record_id)}`
                                              : `追溯引用：${String(firstSample?.trace_ref)}`}
                                          </span>
                                        )}
                                        {Boolean(firstSample?.trace_degraded) && (
                                          <span className="rounded border border-[var(--warn)]/40 px-1.5 py-0.5 text-[var(--warn)]">
                                            无主键 · 追溯降级
                                          </span>
                                        )}
                                        {evWin && Boolean(evWin.start_period) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            允许窗口：{String(evWin.start_period)}~{String(evWin.end_period)} (lag={String(evWin.lag_periods ?? 0)})
                                          </span>
                                        )}
                                        {Boolean(ev.rule_version) && (
                                          <span className="rounded border bg-elev/50 px-1.5 py-0.5 mono">
                                            规则版本：{String(ev.rule_version)}
                                          </span>
                                        )}
                                      </div>
                                      {Boolean(ev.inclusion_reason) && (
                                        <div className="text-[11px] text-dim">
                                          入选依据：{String(ev.inclusion_reason)}
                                        </div>
                                      )}
                                      {sampleDetailTxt && (
                                        <div className="text-[11px] text-dim break-words">
                                          原始记录摘要：{sampleDetailTxt}
                                        </div>
                                      )}
                                    </div>
                                  )
                                })
                              )}
                              {prunedEvents.map((pr, idx) => (
                                <div key={`pr-${idx}`} className="rounded border border-dashed px-2.5 py-1 text-2xs text-faint">
                                  [已排除背景反例] <span className="mono">{String(pr.event_type)}</span>：{String(pr.reason || '对照组同样高频出现')}
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                </div>

                {/* Reusable Harness AttributionFunnelCard */}
                {showFunnelCard && report.attribution_tree && (
                  <div className="mt-4">
                    <AttributionFunnelCard
                      tree={report.attribution_tree as unknown as TurnAttributionTreeItem}
                      readOnly
                      canOpenDecision={false}
                    />
                  </div>
                )}

                {/* Auditable Autonomous Investigation Trace (Zero Hidden CoT!) */}
                {report.investigation && (
                  <div className="mt-4 rounded-lg border bg-elev/40 p-3.5 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-fg">自主调查执行审计轨迹</span>
                      <div className="flex flex-wrap gap-3 text-2xs text-dim tnum">
                        <span>模式：<b className="mono text-fg">{report.investigation.investigation_mode || report.investigation.planner_mode}</b></span>
                        {report.investigation.total_source_requests != null && (
                          <>
                            <span>数据源总请求 {report.investigation.total_source_requests}/{String(report.investigation.budget?.max_source_requests ?? '不限')}</span>
                            <span>独立核验 {report.investigation.prerequisite_queries_used ?? '—'}</span>
                            <span>证据快照 {report.investigation.query_snapshot_count ?? '—'}</span>
                          </>
                        )}
                        <span>归因查询 {report.investigation.queries_used}/{String(report.investigation.budget?.max_queries ?? '—')}</span>
                        <span>深度 {report.investigation.depth_used}/{String(report.investigation.budget?.max_depth ?? '—')}</span>
                        <span>模型调用 {report.investigation.llm_calls_used}/{String(report.investigation.budget?.max_llm_calls ?? '—')}</span>
                        <span>停止原因：<b className="mono text-fg">{report.investigation.stop_reason}</b></span>
                      </div>
                    </div>
                    {report.status === 'budget_limited' && (
                      <p role="status" className="mt-2 text-warn" data-testid="diagnosis-budget-limited">
                        预算不足，诊断已暂停取证。已核验的信息仍可查看，调整预算后可重新诊断。
                      </p>
                    )}
                    {report.investigation.steps.length > 0 && (
                      <ol className="mt-2 space-y-1.5 text-2xs text-dim">
                        {report.investigation.steps.map((st, idx) => (
                          <li key={idx} className="rounded bg-panel px-2.5 py-1.5 border">
                            <span className="mono text-fg">Step {String(st.step ?? idx + 1)} [{String(st.selected_tool ?? st.status)}]</span>
                            {Boolean(st.hypothesis) && <span className="ml-2 text-fg">{String(st.hypothesis)}</span>}
                            {Boolean(st.hypothesis_status) && (
                              <span className="ml-2 rounded bg-hover px-1.5 py-0.5 text-[10px]">{String(st.hypothesis_status)}</span>
                            )}
                            {Boolean(st.note) && <span className="ml-2">{String(st.note)}</span>}
                          </li>
                        ))}
                      </ol>
                    )}
                  </div>
                )}

                {/* Read-Only Historical Human Review Case Memory */}
                {report.historical_review_references && report.historical_review_references.length > 0 && (
                  <div className="mt-4 rounded-lg border bg-elev/30 p-3.5 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-fg">
                        历史同类异常人工复核参考 ({report.historical_review_references.length})
                      </span>
                      <span className="rounded bg-hover px-1.5 py-0.5 text-[10px] text-dim">
                        仅作只读经验提示 · 不改变本次定量口径与归因结论
                      </span>
                    </div>
                    <div className="mt-2 space-y-2 text-2xs">
                      {report.historical_review_references.map((ref, idx) => (
                        <div key={`${ref.incident_id}-${idx}`} className="rounded border bg-panel px-3 py-2">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-medium text-fg">
                              {ref.scope_label} · {ref.period_range}（复核动作：{ref.action}）
                            </span>
                            <span className="text-[11px] text-faint">
                              {ref.actor} · {formatDateTime(ref.created_at)}
                            </span>
                          </div>
                          {ref.root_cause_note && (
                            <p className="mt-1 text-fg">历史现场核实原因：{ref.root_cause_note}</p>
                          )}
                          {ref.improvement_action && (
                            <p className="mt-0.5 text-accent">历史改善措施：{ref.improvement_action}</p>
                          )}
                          {ref.reason && !ref.root_cause_note && (
                            <p className="mt-1 text-dim">复核说明：{ref.reason}</p>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </section>
            </>
          )}

          {/* G. Contextual Follow-Up Q&A + E/H. Timeline & Human Review */}
          <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
            {/* Contextual Follow-Up Panel */}
            <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <MessageSquarePlus size={15} className="text-accent" />
                  <h2 className="text-sm font-semibold text-fg">上下文追问</h2>
                </div>
                <span className="text-2xs text-faint">自动继承当前指标、范围与证据快照</span>
              </div>

              <div className="flex flex-wrap gap-1.5">
                {quickQuestions.map((q) => (
                  <button
                    key={q}
                    type="button"
                    disabled={askBusy}
                    onClick={() => void handleAsk(q)}
                    className="rounded-full border bg-elev/60 px-2.5 py-1 text-2xs text-dim hover:border-[var(--accent)] hover:text-fg"
                  >
                    {q}
                  </button>
                ))}
              </div>

              <div className="flex gap-2">
                <input
                  className="field flex-1 text-xs"
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) void handleAsk() }}
                  placeholder="输入针对本次异常的追问问题…"
                />
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={askBusy || !question.trim()}
                  onClick={() => void handleAsk()}
                >
                  <Send size={13} />
                  {askBusy ? '分析中…' : '追问'}
                </button>
              </div>

              <label className="inline-flex items-center gap-2 text-2xs text-dim">
                <input
                  type="checkbox"
                  disabled={report?.supersession?.current === false}
                  checked={allowLiveExplore && report?.supersession?.current !== false}
                  onChange={(e) => setAllowLiveExplore(e.target.checked)}
                />
                允许只读实时探索（扩大对象范围横向对比 / 近 90 天历史复发扫描，并与历史正式诊断显式区分）
              </label>

              {qaHistory.length > 0 && (
                <div className="mt-1 flex flex-col gap-3 max-h-96 overflow-y-auto pr-1">
                  {qaHistory.map((qa, idx) => (
                    <div key={idx} className="rounded-lg border bg-elev/40 p-3 text-xs">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-semibold text-fg">问：{qa.question}</span>
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{
                            background: qa.live_exploration_executed
                              ? 'color-mix(in srgb, var(--accent) 14%, transparent)'
                              : 'color-mix(in srgb, var(--ok) 14%, transparent)',
                            color: qa.live_exploration_executed ? 'var(--accent)' : 'var(--ok)',
                          }}
                        >
                          {qa.live_exploration_executed ? '已封存证据 + 新实时探索（已隔离标注）' : '严格基于已封存诊断证据'}
                        </span>
                      </div>
                      <div className="mt-2 leading-relaxed">
                        <Markdown text={qa.answer_markdown} />
                        {qa.live_exploration.map((finding, i) => finding.reference ? (
                          <p className="mt-2 break-all text-2xs text-dim" key={i}>本次追问新增证据 · {String(finding.reference)}</p>
                        ) : null)}
                      </div>
                      {qa.live_exploration_offered && !qa.live_exploration_executed && (
                        <button
                          type="button"
                          className="btn btn-xs mt-2"
                          onClick={() => {
                            setAllowLiveExplore(true)
                            void handleAsk(qa.question, true)
                          }}
                        >
                          开启只读实时探索重新查询 →
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </section>

            {/* Human Review Form + Incident Audit Timeline */}
            <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4">
              {incident ? (
                <>
                  <div>
                    <div className="flex items-center justify-between gap-2">
                      <h2 className="text-sm font-semibold text-fg">人工复核与结构化反馈</h2>
                      <span className="text-2xs text-faint">不自动修改生产公式、监控规则或模型</span>
                    </div>

                    {/* Four decoupled governance dimensions: deduplication, quantified contribution, onsite confirmation, recovery */}
                    <div
                      className="mt-2.5 grid grid-cols-2 gap-2 rounded-lg border bg-elev/40 p-2.5 text-2xs sm:grid-cols-4"
                      data-testid="incident-four-dimensions"
                    >
                      <div>
                        <div className="text-faint">事件聚合去重</div>
                        <div className="mt-0.5 font-medium text-fg tnum">
                          累计 {incident.occurrence_count} 次 · 连续 {incident.consecutive_periods} 期
                        </div>
                      </div>
                      <div>
                        <div className="text-faint">量化峰值偏离</div>
                        <div className="mt-0.5 font-medium text-fg tnum">
                          {incident.peak_delta != null
                            ? `${incident.peak_delta > 0 ? '+' : ''}${incident.peak_delta.toFixed(2)} ${deltaUnit}`
                            : '—'}
                        </div>
                      </div>
                      <div>
                        <div className="text-faint">现场原因确认</div>
                        <div className="mt-0.5 font-medium text-fg" data-testid="incident-resolution-state">
                          {incident.resolution_state === 'confirmed'
                            ? '已现场确认'
                            : incident.resolution_state === 'rejected'
                              ? '已驳回解释'
                              : incident.resolution_state === 'inconclusive'
                                ? '待补充证据'
                                : '待现场确认'}
                        </div>
                      </div>
                      <div>
                        <div className="text-faint">指标恢复状态</div>
                        <div
                          className="mt-0.5 font-medium"
                          data-testid="incident-recovery-state"
                          style={{ color: incident.metric_recovered ? 'var(--ok)' : 'var(--warn)' }}
                        >
                          {incident.state === 'retracted' ? '更正撤销，不计恢复' : incident.metric_recovered ? '指标已恢复' : '尚未恢复'}
                        </div>
                      </div>
                    </div>

                    {incident.state === 'retracted' ? (
                      <p className="mt-3 rounded-lg border bg-elev p-3 text-xs leading-relaxed text-dim" role="status">
                        数据更正后，该事件已无有效异常日。历史证据和复核记录保留，当前无需处置。
                      </p>
                    ) : !reviewAction ? (
                      <p className="mt-3 text-xs text-dim">历史记录仅供追溯，请在当前事件中继续复核。</p>
                    ) : (
                    <div className="mt-3 grid grid-cols-1 gap-2.5 text-xs">
                      {(reviewAction === 'reject' || incident.resolution_state === 'rejected') && (
                        <p role="status" className="text-dim">驳回仅否定本次解释。指标恢复由后续读数判定，结案需单独操作。</p>
                      )}
                      <div className="grid grid-cols-2 gap-2">
                        <div>
                          <label className="mb-1 block text-2xs text-dim">复核动作</label>
                          <select
                            className="field"
                            aria-label="复核动作"
                            value={reviewAction}
                            onChange={(e) => setReviewAction(e.target.value as typeof reviewAction)}
                          >
                            {reviewOptions.map(action => (
                              <option key={action} value={action}>{REVIEW_ACTIONS[action]}</option>
                            ))}
                          </select>
                        </div>
                        <div className="flex items-end pb-1">
                          <label className="inline-flex items-center gap-2 text-xs text-fg">
                            <input
                              type="checkbox"
                              checked={dataIssueFlag}
                              onChange={(e) => setDataIssueFlag(e.target.checked)}
                            />
                            标记为数据质量 / 口径问题
                          </label>
                        </div>
                      </div>

                      <div>
                        <label className="mb-1 block text-2xs text-dim">复核意见说明</label>
                        <input
                          className="field"
                          value={reviewReason}
                          onChange={(e) => setReviewReason(e.target.value)}
                          placeholder="如：现场已核对原始单据与事件记录，确认主要影响因素"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-2xs text-dim">补充现场根因（结构化记录）</label>
                        <input
                          className="field"
                          value={rootCauseNote}
                          onChange={(e) => setRootCauseNote(e.target.value)}
                          placeholder="记录已核实的原因、适用范围和依据"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-2xs text-dim">改善措施与后续跟踪项</label>
                        <input
                          className="field"
                          value={improvementAction}
                          onChange={(e) => setImprovementAction(e.target.value)}
                          placeholder="如：记录后续整改动作、责任人与计划复核时间"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-2xs text-dim">证据引用（逗号或换行分隔，confirm 必填）</label>
                        <input
                          className="field mono"
                          value={evidenceRefsInput}
                          onChange={(e) => setEvidenceRefsInput(e.target.value)}
                          placeholder="如原始单据编号或核验记录编号"
                        />
                      </div>
                      <div className="flex justify-end">
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={reviewBusy}
                          onClick={() => void handleSubmitReview()}
                        >
                          <CheckCircle2 size={13} />
                          {reviewBusy ? '提交中…' : '提交人工复核意见'}
                        </button>
                      </div>
                    </div>
                    )}
                  </div>

                  {/* Append-Only Timeline */}
                  <div className="border-t pt-4">
                    <h3 className="mb-2.5 flex items-center gap-1.5 text-xs font-semibold text-fg">
                      <Clock size={13} />
                      异常事件审计时间线 ({incident.timeline?.length ?? 0})
                    </h3>
                    <div className="max-h-64 space-y-2 overflow-y-auto pr-1 text-2xs">
                      {(incident.timeline ?? []).map((ev) => (
                        <div key={ev.id} className="rounded-lg border bg-elev/40 px-3 py-2">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-semibold text-fg">
                              {ev.action} · {ev.actor}
                              {ev.to_state && <span className="ml-1.5 font-normal text-dim">→ {ev.to_state}</span>}
                            </span>
                            <span className="text-[11px] text-faint">{formatDateTime(ev.created_at)}</span>
                          </div>
                          {ev.reason && <p className="mt-1 text-dim">{ev.reason}</p>}
                          {Boolean(ev.meta?.root_cause_note) && (
                            <p className="mt-0.5 text-fg">现场原因：{String(ev.meta.root_cause_note)}</p>
                          )}
                          {Boolean(ev.meta?.improvement_action) && (
                            <p className="mt-0.5 text-accent">改善措施：{String(ev.meta.improvement_action)}</p>
                          )}
                          {ev.evidence_refs.length > 0 && (
                            <div className="mt-1 flex flex-wrap gap-1">
                              {ev.evidence_refs.map((r) => (
                                <span key={r} className="mono rounded bg-panel px-1.5 py-0.5 text-[10px] border text-dim">
                                  {r}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                </>
              ) : (
                <div className="flex h-full flex-col items-center justify-center py-8 text-center text-xs text-dim">
                  <AlertTriangle size={18} className="mb-2 text-faint" />
                  <p>当前查看的是单次归因运行（未绑定持续监控异常事件）。</p>
                  <Link to="/monitoring/watches?create=1" className="btn btn-sm mt-3">
                    将此指标加入持续监控
                  </Link>
                </div>
              )}
            </section>
          </div>
        </div>
      )}

      {/* Slide-Over Evidence Drawer */}
      {evidenceDrawerOpen && report && (
        <div className="fixed inset-0 z-50 flex justify-end bg-black/45" onClick={() => setEvidenceDrawerOpen(false)}>
          <div
            role="dialog"
            aria-modal="true"
            aria-label="证据与核算依据抽屉"
            className="flex h-full w-full max-w-xl flex-col border-l bg-panel shadow-elev-3"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b px-5 py-3.5">
              <div className="flex items-center gap-2">
                <Database size={16} className="text-accent" />
                <h2 className="text-sm font-semibold text-fg">原始证据与核算依据抽屉</h2>
              </div>
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => setEvidenceDrawerOpen(false)}>
                <X size={15} />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
              {selectedEvidenceRef && (
                <div className="rounded-lg border bg-elev/60 px-3 py-2 text-2xs">
                  已定位引用：<b className="mono text-accent">{selectedEvidenceRef}</b>
                </div>
              )}

              <div className="rounded-lg border bg-elev/40 p-3.5">
                <h3 className="font-semibold text-fg">封存元数据（可审计追溯）</h3>
                <dl className="mt-2 grid grid-cols-[110px_1fr] gap-y-1.5 text-2xs">
                  <dt className="text-faint">原始运行 ID</dt>
                  <dd className="mono break-all text-fg">{report.diagnosis_run_id}</dd>
                  <dt className="text-faint">封存校验哈希</dt>
                  <dd className="mono break-all text-fg">{report.manifest_hash}</dd>
                  <dt className="text-faint">指标版本 / 指纹</dt>
                  <dd className="mono break-all text-fg">v{report.metric_version} · {report.definition_hash.slice(0, 16)}</dd>
                  <dt className="text-faint">时间范围</dt>
                  <dd className="mono text-fg">{report.base_period} → {report.target_period} ({report.time_grain} / {report.timezone})</dd>
                  <dt className="text-faint">锁定过滤范围</dt>
                  <dd className="mono break-all text-fg">{JSON.stringify(report.scope)}</dd>
                  <dt className="text-faint">可信级别</dt>
                  <dd><TrustBadge level={report.trust_level} /></dd>
                </dl>
              </div>

              {report.reconciliation && (
                <div className="rounded-lg border bg-elev/40 p-3.5">
                  <h3 className="font-semibold text-fg">独立复算明细</h3>
                  <pre className="mono mt-2 max-h-60 overflow-auto rounded bg-panel p-2.5 text-[11px] text-dim border">
                    {JSON.stringify(
                      {
                        quality_status: report.reconciliation.quality_status,
                        trust_level: report.reconciliation.trust_level,
                        independently_verified: report.reconciliation.independently_verified,
                        comparability_verdict: report.reconciliation.comparability_verdict,
                        base: report.reconciliation.base,
                        target: report.reconciliation.target,
                        blockers: report.reconciliation.blockers,
                        warnings: report.reconciliation.warnings,
                      },
                      null,
                      2,
                    )}
                  </pre>
                </div>
              )}

              <div className="rounded-lg border bg-elev/40 p-3.5">
                <h3 className="font-semibold text-fg">引用证据编号 ({report.evidence_refs.length})</h3>
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {report.evidence_refs.map((ref) => (
                    <span
                      key={ref}
                      className={clsx(
                        'mono rounded border px-2 py-0.5 text-2xs',
                        selectedEvidenceRef === ref ? 'border-[var(--accent)] text-accent bg-panel' : 'bg-panel text-dim',
                      )}
                    >
                      {ref}
                    </span>
                  ))}
                </div>
                {checkedEventWindows.length > 0 && (
                  <div className="mt-3 border-t pt-2.5 space-y-1 text-2xs text-dim">
                    <div className="font-semibold text-fg">生效事件时间窗口、通道与规则版本</div>
                    {checkedEventWindows.map((w, i) => (
                      <div key={i} className="mono">
                        {Boolean(w.channel_label) && <span>[{String(w.channel_label)}] </span>}
                        {String(w.start_period)} ~ {String(w.end_period)} · lag={String(w.lag_periods ?? 0)} · {String(w.timezone || '')}
                        {Boolean(w.bound_start_iso && w.bound_end_iso) && (
                          <span> · 半开 [{String(w.bound_start_iso)} , {String(w.bound_end_iso)})</span>
                        )}
                        {' · '}{String(w.rule_version || '')}
                      </div>
                    ))}
                  </div>
                )}
                {report.reevaluation_audit && (
                  <div className="mt-3 border-t pt-2.5 space-y-1 text-2xs text-dim">
                    <div className="font-semibold text-accent">历史报告受控重评审计链</div>
                    <div className="mono">
                      原运行 ID：{String(report.reevaluation_audit.original_run_id ?? '')}（原封存报告保持不变）
                    </div>
                    <div>
                      策略：{String(report.reevaluation_audit.policy_mode ?? '')} · 可复现状态：{String(report.reevaluation_audit.reproducibility_status ?? '')} · 变化归因：{String(report.reevaluation_audit.change_attribution ?? '')} · 操作人：{String(report.reevaluation_audit.actor ?? '')}
                    </div>
                    {Boolean(report.reevaluation_audit.execution_basis_label) && (
                      <div className="text-fg">{String(report.reevaluation_audit.execution_basis_label)}</div>
                    )}
                  </div>
                )}
                <div className="mt-3 border-t pt-2.5 flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="btn btn-xs"
                    disabled={reevalBusy}
                    onClick={() => void handleReevaluate(false)}
                  >
                    按原冻结规则重评（保留原件）
                  </button>
                  <button
                    type="button"
                    className="btn btn-xs"
                    disabled={reevalBusy}
                    onClick={() => void handleReevaluate(true)}
                  >
                    按当前已发布规则重评（保留原件）
                  </button>
                </div>
                {report.restricted && (
                  <p className="mt-2 text-2xs text-[var(--warn)]">
                    当前以受限业务角色查看，内部 SQL 模板与物理表/数据源标识已按权限脱敏，仅展示受控追溯引用。
                  </p>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </MonitoringLayout>
  )
}
