import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  Activity,
  Archive,
  CheckCircle2,
  Eye,
  History,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Save,
  ShieldCheck,
  Sparkles,
  Wand2,
} from 'lucide-react'
import clsx from 'clsx'
import { monitoringApi } from '../../api/monitoring'
import { ApiError } from '../../api/http'
import { useWatchSections, WatchSectionStatus } from './WatchDetailSection'
import { periodLabel, scheduleFor, watchExample } from './metricRules'
import { buildDraftConfigFromForm, defaultsFor, hasSecondThreshold, isRange, usesRoster, watchForm, watchFormError, type WatchFormState } from './watchForm'
import { getWatchDefinition, type WatchDefinition } from '../../api/watchDefinition'
import { useAuth, atLeast, loginOn } from '../../store/auth'
import { useWatchCatalog, WatchCatalogNotice } from './WatchCatalog'
import { WatchSchedule } from './WatchSchedule'
import { WatchHistory, WatchQuestion, WatchReview } from './WatchGuide'
import { QuestionObjects } from '../WatchQuestionAction'
import { WatchRecipients } from './WatchRecipients'
import { WatchRosterDialog } from './WatchRosterDialog'
import { WatchAdjustmentPanel } from './WatchAdjustmentPanel'
import { WatchDefaultsPanel } from './WatchDefaultsPanel'
import { baselines, WatchSummary, conditionText } from './WatchSummary'
import type {
  ActivationReview,
  MetricMonitoringContext,
  MonitoringWatch,
  NLWatchParseResult,
  WatchDraftFromCheckResult,
  WatchDraftPreviewResult,
  WatchQuestionDraft,
  WatchHealth,
} from '../../api/monitoring'
import { Modal, Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { MonitoringLayout } from './MonitoringLayout'
import { GateBadge, TrustBadge, WatchStateBadge } from './MonitoringCharts'
import { BusinessScopePicker } from './BusinessScopePicker'

const coverageState = {
  complete: '排期已查完', waiting: '等待首次调度', paused: '已暂停排期', disabled: '未设定时检查',
  pending: '有待补查周期', checking: '正在检查', failed: '排期检查中断', incomplete: '存在未查对象',
}

function ScheduleCoverage({ coverage, busy, onRetry }: {
  coverage: NonNullable<WatchHealth['schedule_coverage']>
  busy: boolean
  onRetry: () => void
}) {
  return (
    <div className="mt-3 border-t pt-2 text-2xs">
      <div className="flex flex-wrap gap-2 text-dim">
        <b className="text-fg">{coverageState[coverage.state]}</b>
        {coverage.last_period && <span>最近检查期 {coverage.last_period}</span>}
        <span>补查 {coverage.backfilled_periods} 期</span>
        <span>日历跳过 {coverage.skipped_periods} 期</span>
        {coverage.missing_records > 0 && <span className="text-[var(--err)]">缺少有效观察 {coverage.missing_records} 条</span>}
      </div>
      {coverage.pending_due_at && (
        <p className="mt-1 text-[var(--err)]">
          最早未完成{coverage.pending_from && `业务期 ${coverage.pending_from}`} · 原计划 {formatDateTime(coverage.pending_due_at)}
          {coverage.error && ` · ${coverage.error}`}
        </p>
      )}
      {coverage.retry_available && (
        <button className="btn btn-xs btn-primary mt-2" type="button" onClick={onRetry} disabled={busy}>
          从 {coverage.pending_from ?? '原排期'} 重新补查
        </button>
      )}
      {coverage.items.length > 0 && (
        <details className="mt-2">
          <summary className="cursor-pointer text-dim">
            v{coverage.version} 应检明细（优先展示缺口，显示 {coverage.items.length} / {coverage.total_records} 条）
          </summary>
          <div className="mt-1 max-h-64 divide-y overflow-auto">
            {coverage.items.map(item => (
              <div key={item.period + item.scope_hash} className="py-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <b>{item.period}</b>
                  <span>{item.scope_label}</span>
                  {item.kind === 'gap_backfill' && <span className="text-dim">事后补查</span>}
                  {item.gate_status && <GateBadge status={item.gate_status} />}
                  {item.reason && <span className={item.kind === 'skipped' ? 'text-dim' : 'text-[var(--err)]'}>{item.reason}</span>}
                </div>
                {item.checked_at && (
                  <div className="text-faint">原计划 {formatDateTime(item.due_at)} · 首次观察 {formatDateTime(item.checked_at)}</div>
                )}
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  )
}

const INV_MODES = [
  { value: 'deterministic', label: '仅按规则核算' },
  { value: 'ai_assisted', label: '按规则核算，由 AI 解读证据' },
  { value: 'autonomous', label: '允许 AI 在限额内规划调查' },
]

type DefinitionSelection = WatchDefinition & {ref: string}

export function MonitoringWatchesPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const me = useAuth(s => s.me)
  const advanced = !loginOn(me) || atLeast(me, 'builder')
  const [searchParams, setSearchParams] = useSearchParams()
  const [watches, setWatches] = useState<MonitoringWatch[]>([])
  const {catalog, loadCatalog} = useWatchCatalog()
  const availableMetrics = catalog.items
  const catalogReady = catalog.status === 'ready' && availableMetrics.length > 0
  const [loading, setLoading] = useState(true)
  const [listFailed, setListFailed] = useState(false)
  const [stateFilter, setStateFilter] = useState<string>('')
  const [selectedWatchId, setSelectedWatchId] = useState<string | null>(searchParams.get('watch'))
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const activeWatch = useRef(selectedWatchId)
  const listSequence = useRef(0)
  const detailSequence = useRef(0)
  const activeFilter = useRef('')

  // Inspector state for selected watch
  const [detail, setDetail] = useState<MonitoringWatch | null>(null)
  const [detailFailure, setDetailFailure] = useState('')
  const sections = useWatchSections(detail)
  const versions = sections.versions.data
  const observations = sections.observations.data
  const health = sections.health.data
  const [detailTab, setDetailTab] = useState<'overview' | 'versions' | 'observations'>('overview')
  // A late suggestion cannot replace a date the operator has already entered or cleared.
  const [enteredPeriod, setEnteredPeriod] = useState<string | null>(null)
  const checkPeriod = enteredPeriod ?? sections.period.data?.date_range?.suggested_target_period ??
    (sections.period.loading || sections.period.failed ? '' : detail?.watermark_period ?? '')
  const [activation, setActivation] = useState<{watch: MonitoringWatch; review: ActivationReview; reason: string}>()
  const [busyAction, setBusyAction] = useState<string | null>(null)

  // Create / Edit Modal state
  const [createOpen, setCreateOpen] = useState(false)
  const [selection, setSelection] = useState<DefinitionSelection | null>(null)
  const metrics = useMemo(() => selection ? availableMetrics.map(m => m.key === selection.metric_key
    ? {...m, name: selection.name, description: selection.caption} : m) : availableMetrics, [availableMetrics, selection])
  const [confirmed, setConfirmed] = useState<number[]>([])
  const [directoryError, setDirectoryError] = useState('')
  const opening = useRef(0)
  const [createTab, setCreateTab] = useState<'nl' | 'form'>('form')
  const [nlPrompt, setNlPrompt] = useState('')
  const [nlResult, setNlResult] = useState<NLWatchParseResult | null>(null)
  const [nlBusy, setNlBusy] = useState(false)
  const [adjusted, setAdjusted] = useState(false)
  const [form, setFormState] = useState<WatchFormState>(defaultsFor)
  const [saving, setSaving] = useState(false)
  const [editingWatch, setEditingWatch] = useState<MonitoringWatch | null>(null)
  const [fromCheckDraft, setFromCheckDraft] = useState<WatchDraftFromCheckResult | null>(null)
  const [question, setQuestion] = useState<WatchQuestionDraft>()
  const [selectedObjects, setSelectedObjects] = useState<string[]>([])
  const [confirmAll, setConfirmAll] = useState(false)
  const [draftPreview, setDraftPreview] = useState<WatchDraftPreviewResult | null>(null)
  const [history, setHistory] = useState<MetricMonitoringContext | null>(null)
  const [rosterOpen, setRosterOpen] = useState(false)
  const [previewBusy, setPreviewBusy] = useState(false)
  const previewSequence = useRef(0)
  const origin = fromCheckDraft?.metric_key === form.metric_key ? fromCheckDraft.from_check_run_id : undefined
  const setForm: typeof setFormState = useCallback((value) => {
    previewSequence.current += 1
    setPreviewBusy(false)
    setDraftPreview(null)
    setRosterOpen(false)
    setConfirmed([])
    setFormState(value)
  }, [])

  const selectWatch = useCallback((id: string | null) => {
    if (activeWatch.current === id) return
    activeWatch.current = id
    ++detailSequence.current
    setSelectedWatchId(id)
    setDetail(null)
    setDetailTab('overview')
    setDetailFailure('')
    setEnteredPeriod(null)
  }, [])

  const loadList = useCallback(async (cursor?: string) => {
    const sequence = ++listSequence.current
    setLoading(true)
    setListFailed(false)
    try {
      const page = await monitoringApi.listWatches({state: activeFilter.current || undefined, cursor})
      if (sequence !== listSequence.current) return
      setWatches(prev => cursor ? Array.from(new Map([...prev, ...page.items].map(w => [w.id, w])).values()) : page.items)
      setNextCursor(page.next_cursor ?? null)
      // A direct link may point beyond the first page. Only the task endpoint
      // decides if a selected watch is available to this user.
      if (!cursor && !activeWatch.current && page.items.length) selectWatch(page.items[0].id)
    } catch (e) {
      if (sequence !== listSequence.current) return
      if (!cursor) {
        setListFailed(true)
        setNextCursor(null)
        setWatches([])
      } else {
        toast.error(e)
      }
    } finally {
      if (sequence === listSequence.current) setLoading(false)
    }
  }, [selectWatch])

  const changeFilter = (state: string) => {
    if (state === activeFilter.current) return
    activeFilter.current = state
    setStateFilter(state)
    if (searchParams.has('watch')) setSearchParams({}, {replace: true})
    selectWatch(null)
    setWatches([])
    setNextCursor(null)
    void loadList()
  }

  const loadDetail = useCallback(async (wid: string) => {
    if (wid !== activeWatch.current) return
    const sequence = ++detailSequence.current
    setDetailFailure('')
    try {
      const d = await monitoringApi.getWatch(wid, {timeoutMs: 15000})
      if (sequence !== detailSequence.current) return
      if (d.id !== wid) throw new Error('监控任务已变化')
      if (activeFilter.current && d.state !== activeFilter.current) {
        selectWatch(null)
        return
      }
      setDetail(d)
      setWatches(rows => rows.map(row => row.id === d.id ? d : row))
    } catch (e) {
      if (sequence !== detailSequence.current) return
      setDetail(null)
      setDetailFailure(e instanceof ApiError && [403, 404].includes(e.status)
        ? '这条监控已不可用或你没有查看权限。' : '暂时无法加载监控详情。')
    }
  }, [selectWatch])

  useEffect(() => {
    void loadList()
    return () => { ++listSequence.current; ++detailSequence.current }
  }, [loadList])

  useEffect(() => {
    if (selectedWatchId) void loadDetail(selectedWatchId)
  }, [selectedWatchId, loadDetail])

  // Keep explicit row choices in browser history. A bare list URL returns to
  // its first row. Loading another page must leave the user's selection alone.
  const linkedWatch = searchParams.get('watch')
  const lastLink = useRef(linkedWatch)
  useEffect(() => {
    if (lastLink.current === linkedWatch) return
    lastLink.current = linkedWatch
    if (linkedWatch && activeFilter.current && !watches.some(w => w.id === linkedWatch)) {
      activeFilter.current = ''
      setStateFilter('')
      void loadList()
    }
    selectWatch(linkedWatch || watches[0]?.id || null)
  }, [linkedWatch, watches, selectWatch, loadList])

  const chooseRow = (id: string) => {
    if (id === activeWatch.current && (detailFailure || sections.unavailable)) void loadDetail(id)
    selectWatch(id)
    if (id !== linkedWatch) setSearchParams({watch: id})
  }

  const resetEditor = useCallback(() => {
    opening.current++
    setDirectoryError('')
    setSelection(null)
    setEditingWatch(null)
    setFromCheckDraft(null)
    setQuestion(undefined)
    setSelectedObjects([])
    setConfirmAll(false)
    setNlResult(null)
    setNlPrompt('')
    setNlBusy(false)
    setAdjusted(false)
    setForm(defaultsFor())
    setHistory(null)
    setCreateTab('form')
  }, [setForm])

  const openCreateModal = () => {
    resetEditor()
    setCreateOpen(true)
  }

  const closeEditor = () => {
    if (saving) return
    opening.current++
    previewSequence.current++
    setRosterOpen(false)
    setCreateOpen(false)
  }

  useEffect(() => {
    const fromCheck = searchParams.get('from_check')
    const turn = searchParams.get('question')
    const ref = searchParams.get('definition')
    const edit = searchParams.get('edit')
    const create = searchParams.get('create') === '1'
    if (!fromCheck && !create && edit === null && turn === null) return
    const next = new URLSearchParams(searchParams)
    for (const field of ['from_check', 'definition', 'create', 'edit', 'question']) next.delete(field)
    setSearchParams(next, { replace: true, state: null })
    resetEditor()
    setCreateOpen(false)
    const requirement = typeof location.state?.requirement === 'string' ? location.state.requirement : ''
    const definitionRef = location.state?.definitionRef
    const requestedRevision = location.state?.watchRevision
    setNlPrompt(requirement)
    if (requirement.trim()) setCreateTab('nl')
    const sequence = opening.current
    const openDraft = async () => {
      if (turn !== null) {
        if (!turn || fromCheck || ref !== null || edit !== null || definitionRef !== undefined) {
          throw new Error('请从一条已核对的问数结果建立监控。')
        }
        const [offer, enabled] = await Promise.all([monitoringApi.getWatchDraftFromQuestion(turn), loadCatalog()])
        if (sequence !== opening.current) return
        const metric = enabled.items.find(m => m.key === offer.metric_key)
        if (!metric || offer.turn_id !== turn) throw new Error('原问数指标已不可用，请返回重新提问。')
        setQuestion(offer)
        setSelection(offer)
        setForm({...defaultsFor({...metric, default_time_grain: offer.grain}),
          name: [...offer.filters, offer.name, '持续跟踪'].join(' ').slice(0, 200), timezone: offer.timezone})
        setCreateTab('form')
        setCreateOpen(true)
        return
      }
      if (edit !== null) {
        if (!edit || create || fromCheck || ref !== null) throw new Error('请只选择一条现有监控进行编辑。')
        const fromQuestion = !!requirement || definitionRef !== undefined || requestedRevision !== undefined
        if (fromQuestion && (typeof definitionRef !== 'string' || !definitionRef || !Number.isSafeInteger(requestedRevision))) {
          throw new Error('缺少问数中选择的口径或监控版本，请返回重新选择。')
        }
        const [watch, enabled, selected] = await Promise.all([
          monitoringApi.getWatch(edit), loadCatalog(),
          fromQuestion ? getWatchDefinition(definitionRef) : undefined,
        ])
        if (sequence !== opening.current) return
        if (enabled.status === 'failed') throw new Error('暂时无法加载监控指标，请稍后重新打开。')
        const metric = enabled.items.find(m => m.key === watch.metric_key)
        if (!metric || watch.id !== edit || watch.state === 'archived') throw new Error('这条监控暂时不可编辑，请重新选择。')
        if (selected) {
          if (watch.revision !== requestedRevision) throw new Error('监控已变更，请返回问数重新选择并核对。')
          if (selected.metric_key !== watch.metric_key || (watch.latest_version_detail &&
            watch.latest_version_detail.metric_version !== selected.edition)) {
            throw new Error('问数选择的口径与这条监控不一致，请重新核对。')
          }
          setSelection({...selected, ref: definitionRef})
        }
        if (activeFilter.current && activeFilter.current !== watch.state) {
          activeFilter.current = ''
          setStateFilter('')
          void loadList()
        }
        selectWatch(watch.id)
        setEditingWatch(watch)
        setForm(watchForm(watch, metric.unit, true))
        setCreateTab('form')
        setCreateOpen(true)
        return
      }
      if (definitionRef !== undefined && ref !== definitionRef) throw new Error('问数选择的口径与当前链接不一致，请重新核对。')
      if (fromCheck && ref !== null) throw new Error('请从检查单或已选口径中的一处发起跟踪。')
      if (fromCheck) {
        const res = await monitoringApi.getWatchDraftFromCheck(fromCheck)
        if (sequence !== opening.current) return
        setFromCheckDraft(res)
        setForm(watchForm(res, res.unit))
        setCreateTab('form')
      } else if (ref !== null) {
        const item = await getWatchDefinition(ref)
        if (sequence !== opening.current) return
        const available = await loadCatalog()
        if (sequence !== opening.current) return
        if (available.status === 'failed') throw new Error('暂时无法加载监控指标，请稍后重新打开。')
        const metric = available.items.find(m => m.key === item.metric_key)
        if (!metric) throw new Error('该指标已不可用，请返回目录重新选择。')
        setSelection({...item, ref})
        setForm({...defaultsFor(metric), name: item.name + ' 持续跟踪'})
        setCreateTab(requirement.trim() ? 'nl' : 'form')
      }
      setCreateOpen(true)
    }
    void openDraft().catch(e => {
      if (sequence === opening.current) setDirectoryError(e instanceof Error ? e.message : '暂时无法获取跟踪对象。')
    })
  }, [location.state, searchParams, setSearchParams, resetEditor, setForm, loadList, selectWatch, loadCatalog])

  const openEditModal = (watch: MonitoringWatch) => {
    resetEditor()
    setEditingWatch(watch)
    setForm(watchForm(watch, metrics.find(m => m.key === watch.metric_key)?.unit, true))
    setCreateTab('form')
    setCreateOpen(true)
  }

  const handleParseNL = async () => {
    if (!nlPrompt.trim()) return
    const sequence = ++opening.current
    setNlBusy(true)
    try {
      const res = await monitoringApi.parseNLWatch(nlPrompt.trim(), selection?.metric_key, selection?.ref)
      if (sequence !== opening.current) return
      const ambiguous = !selection && res.ambiguities.some(a => a.field === 'metric_key')
      if (selection && res.metric_key !== selection.metric_key) {
        toast.warn('所选口径无法匹配，请回目录重新核对。')
        return
      }
      setNlResult(res)
      setFromCheckDraft(null)
      const metric = metrics.find(m => m.key === res.metric_key)
      if (!metric || ambiguous) {
        // A tied parser result may already contain the first candidate's settings.
        // Discard all of them, including the name, split dimensions and calendar.
        setForm(defaultsFor())
        return
      }
      const next = watchForm(res, metric.unit)
      if (selection) next.name = selection.name + ' 持续跟踪'
      if (res.ambiguities.some(a => a.field === 'scope') || ('scope_valid' in res && res.scope_valid === false)) {
        next.scope = {}
        next.monitoringTarget = defaultsFor().monitoringTarget
      }
      if (res.ambiguities.some(a => a.field === 'rule.threshold' || (a.field === 'rule.change_unit' && 'blocking' in a && a.blocking))) {
        next.threshold = ''
      }
      setForm(next)
    } catch (e) {
      if (sequence === opening.current) toast.error(e)
    } finally {
      if (sequence === opening.current) setNlBusy(false)
    }
  }

  const metricFor = (w: MonitoringWatch) => metrics.find(m => m.key === (w.active_version_detail?.metric_key ?? w.metric_key))
  const selectedMetricObj = metrics.find(m => m.key === form.metric_key)
  const pending = (nlResult?.ambiguities ?? []).filter(a => a.field !== 'scope' && (selection || a.field !== 'metric_key'))
  const needsConfirmation = (createTab === 'nl' && !nlResult) ||
    (!!nlResult && (!selectedMetricObj || pending.some((_, i) => !confirmed.includes(i)) || !confirmed.includes(-1)))
  const needsAll = !!question && !question.filters.length && !question.objects.length
  const inheritedRange = question && [
    ...question.filters, question.objects.length ? '逐个检查已选的 ' + selectedObjects.length + ' 个对象'
      : needsAll ? (confirmAll ? '全部已授权对象' : '范围待确认') : '按原范围汇总',
  ].join(' · ')
  const error = (question && question.timezone !== form.timezone && '请沿用问数指标的业务时区 ' + question.timezone) ||
    (question?.objects.length && !selectedObjects.length && '请勾选要检查的对象。') ||
    (needsAll && !confirmAll && '请确认跟踪全部已授权对象。') ||
    watchFormError(form, !!question) || (!selectedMetricObj ? '该指标不可用，请重新选择。' : '')
  const managedByOthers = !advanced && form.notifications.length > 0
  const draftConfig = () => {
    const config = buildDraftConfigFromForm(form)
    if (question) {
      // Only server-issued choices travel back. Never copy display names into the filters.
      for (const k of ['scope', 'monitoring_target', 'explicit_all_scope']) delete config[k]
      config.from_question = {turn_id: question.turn_id, objects: selectedObjects, confirm_all: confirmAll}
    }
    return {...config, ...(selection && {definition_ref: selection.ref}),
      ...(managedByOthers && {notifications: undefined})}
  }

  const checkDraft = async (config: Record<string, unknown>, showRoster = false) => {
    if (error) {
      toast.warn(error)
      return false
    }
    const sequence = ++previewSequence.current
    setPreviewBusy(true)
    setDraftPreview(null)
    try {
      const res = editingWatch
        ? await monitoringApi.validateWatch(editingWatch.id, config)
        : await monitoringApi.previewWatchDraft(config, origin)
      if (sequence !== previewSequence.current) return false
      setDraftPreview(res)
      if (!res.valid) toast.warn(res.issues[0]?.message || '请先处理阻止保存的问题。')
      if (res.valid && usesRoster(form)) {
        if (!res.target_preview?.snapshot_objects) {
          toast.warn('暂时无法核对跟踪名单，请稍后重试。')
          return false
        }
        if (showRoster || res.target_preview.roster_missing) {
          setRosterOpen(true)
          return false
        }
        if (res.target_preview.truncated) {
          toast.warn('跟踪名单超过可检查的数量，请调整后再保存。')
          return false
        }
      }
      return res.valid
    } catch (e) {
      if (sequence === previewSequence.current) toast.error(e)
      return false
    } finally {
      if (sequence === previewSequence.current) setPreviewBusy(false)
    }
  }

  const handleSaveWatch = async (saveImmutableVersion: boolean) => {
    if (needsConfirmation || saving || nlBusy || (saveImmutableVersion && managedByOthers)) return
    if (!form.name.trim() || form.name.trim().length > 200) {
      toast.warn('请填写 1 至 200 字的监控名称。')
      return
    }
    setSaving(true)
    try {
      // Validate before either write. A failed version check must not create a stray watch.
      const draft_config = draftConfig()
      if (!await checkDraft(draft_config)) return
      const info = {name: form.name.trim(), description: form.description.trim(), draft_config}
      const saved = editingWatch
        ? await monitoringApi.patchWatch(editingWatch.id, {...info, expected_revision: editingWatch.revision})
        : await monitoringApi.createWatch({...info, metric_key: form.metric_key, from_check_run_id: origin})
      if (saveImmutableVersion) {
        try {
          const previous = form.original?.form.notifications ?? []
          const changed = JSON.stringify(previous) !== JSON.stringify(form.notifications)
          const note = question ? '沿用已核对的问数结果建立跟踪' : adjusted ? '核对 AI 建议后手动调整规则' : editingWatch ? '调整跟踪规则' : origin ? '从检查单建立跟踪' :
            nlResult ? '核对自然语言建议后建立跟踪' : '首次建立跟踪'
          const recipients = changed ? '，调整提醒渠道（' + previous.length + ' 个 → ' + form.notifications.length + ' 个）' : ''
          const roster = form.roster ? '，核对跟踪名单（共 ' + form.roster.objects.length + ' 个）' : ''
          const v = await monitoringApi.createWatchVersion(saved.id, {
            expected_revision: saved.revision,
            config: draft_config,
            note: note + recipients + roster,
          })
          toast.ok(`已保存 v${v.version}，请回放核对后再切换。当前生效版本保持不变。`)
        } catch (e) {
          // Creating the draft succeeded. A retry should resume that draft.
          toast.warn('草稿已保存，未生成新版本，请重新打开核对。')
          toast.error(e)
        }
      } else toast.ok('草稿已保存，未切换生效版本。')
      setCreateOpen(false)
      const outsideFilter = activeFilter.current && activeFilter.current !== saved.state
      if (outsideFilter) {
        activeFilter.current = ''
        setStateFilter('')
      }
      const reloading = activeWatch.current === saved.id
      selectWatch(saved.id)
      if (linkedWatch !== saved.id) setSearchParams({watch: saved.id}, {replace: true})
      setDetailTab('overview')
      // Updating a loaded row must not move an older watch off the user's page.
      if (outsideFilter || !watches.some(w => w.id === saved.id)) await loadList()
      if (reloading) await loadDetail(saved.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setSaving(false)
    }
  }

  const handleStateTransition = async (
    w: MonitoringWatch,
    targetState: MonitoringWatch['state'],
    reason: string,
    explicitVersion?: number,
    receipt?: string,
  ) => {
    setBusyAction(`state:${targetState}`)
    try {
      const version = explicitVersion ?? w.active_version ?? (w.latest_version || undefined)
      if (targetState === 'active' && version && (w.state !== 'active' || w.active_version !== version) && !receipt) {
        const review = await monitoringApi.previewActivation(w.id, version)
        if (review.revision !== w.revision) throw new Error('配置已变化，请刷新后重新检查。')
        if (activeWatch.current === w.id) setActivation({watch: w, review, reason})
        return
      }
      setActivation(undefined)
      await monitoringApi.transitionWatchState(w.id, {
        activation_receipt: receipt,
        expected_revision: w.revision,
        state: targetState,
        version,
        reason,
      })
      toast.ok(targetState === w.state && !explicitVersion
        ? '已保留原排期，下次调度将从未完成期开始补查'
        : `监控状态已切换为「${targetState}」${explicitVersion ? `（生效版本 v${explicitVersion}）` : ''}`)
      await loadList()
      await loadDetail(w.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusyAction(null)
    }
  }

  const handleRollback = async (w: MonitoringWatch, targetVersion: number) => {
    setBusyAction(`rb:${targetVersion}`)
    try {
      const v = await monitoringApi.rollbackWatchVersion(w.id, {
        expected_revision: w.revision,
        target_version: targetVersion,
        reason: `回退至历史版本 v${targetVersion}`,
      })
      toast.ok(`已基于 v${targetVersion} 生成新不可变版本 v${v.version}`)
      await loadList()
      await loadDetail(w.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusyAction(null)
    }
  }

  const handleManualCheck = async (w: MonitoringWatch) => {
    setBusyAction('check')
    try {
      const res = await monitoringApi.runWatchCheck(w.id, {
        target_period: checkPeriod.trim() || null,
        run_diagnosis_inline: true,
      })
      toast.ok(`检查完成（状态：${String(res.status ?? 'ok')}）`)
      await loadDetail(w.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusyAction(null)
    }
  }


  return (
    <MonitoringLayout
      title="我的监控"
      subtitle="查看检查到哪一期、异常条件和提醒状态。修改后先用历史数据验证，再切换生效。"
      hasDemoData={watches.some((w) => w.name.startsWith('[合成演示]'))}
      onRefresh={() => {
        void loadCatalog()
        void loadList()
        if (activeWatch.current) void loadDetail(activeWatch.current)
      }}
      actions={
        <button type="button" className="btn btn-sm btn-primary" onClick={openCreateModal}>
          <Plus size={13} />
          新建指标跟踪
        </button>
      }
    >
      {directoryError && <p role="alert" className="mb-3 rounded-lg border p-3 text-sm text-warn">{directoryError}</p>}
      {!createOpen && !catalogReady && catalog.status !== 'loading' && (
        <div className="mb-3"><WatchCatalogNotice status={catalog.status} retry={() => void loadCatalog()} /></div>
      )}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-[360px_minmax(0,1fr)]">
        {/* Left Watch List */}
        <section className="flex flex-col gap-3">
          <div className="flex items-center gap-1.5 overflow-x-auto">
            {[
              { k: '', l: '全部' },
              { k: 'shadow', l: '静默观察' },
              { k: 'active', l: '已启用' },
              { k: 'draft', l: '草稿' },
              { k: 'paused', l: '已暂停' },
            ].map((f) => (
              <button
                key={f.k}
                type="button"
                className={clsx(
                  'rounded-md px-2.5 py-1 text-2xs font-medium transition-colors',
                  stateFilter === f.k ? 'bg-accent text-white' : 'border bg-panel text-dim hover:text-fg',
                )}
                onClick={() => changeFilter(f.k)}
              >
                {f.l}
              </button>
            ))}
          </div>

          <div role="region" aria-label="监控清单"
            className="max-h-[40dvh] divide-y overflow-y-auto rounded-xl border bg-panel lg:max-h-[calc(100dvh-15rem)]">
            {loading && !watches.length ? (
              <div className="flex items-center justify-center gap-2 p-8 text-xs text-dim">
                <Spinner size={14} />
                加载监控任务…
              </div>
            ) : listFailed ? (
              <div role="alert" className="flex flex-wrap items-center gap-2 p-4 text-xs">
                暂时无法加载监控清单。
                <button type="button" className="btn btn-sm" onClick={() => void loadList()}>重新加载清单</button>
              </div>
            ) : watches.length === 0 ? (
              <div className="p-6 text-center text-xs text-dim">
                {stateFilter ? '没有符合条件的监控。' : catalogReady ? '暂无监控任务，点击右上角「新建指标跟踪」创建。' : '暂无监控任务。'}
              </div>
            ) : (
              watches.map((w) => (
                <button
                  key={w.id}
                  type="button"
                  aria-pressed={selectedWatchId === w.id}
                  onClick={() => chooseRow(w.id)}
                  className={clsx(
                    'block w-full px-4 py-3 text-left transition-colors',
                    selectedWatchId === w.id ? 'bg-accent-soft shadow-[inset_3px_0_var(--accent)]' : 'hover:bg-hover/40',
                  )}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-xs font-semibold text-fg">{w.name}</span>
                    <WatchStateBadge state={w.state} />
                  </div>
                  <div className="mt-1 flex flex-wrap items-center gap-2 text-2xs text-dim">
                    <span>{metricFor(w)?.name || (advanced ? w.metric_key : '指标暂不可用')}</span>
                    <span>v{w.active_version ?? w.latest_version}</span>
                    {w.watermark_period && <span className="tnum">已检查至 {w.watermark_period}</span>}
                  </div>
                </button>
              ))
            )}
            {nextCursor && <button type="button" className="btn btn-sm w-full" disabled={loading}
              onClick={() => void loadList(nextCursor)}>{loading ? '加载中…' : '加载更多监控'}</button>}
          </div>
        </section>

        {/* Right Detail Inspector */}
        <section className="min-w-0">
          {selectedWatchId && (detailFailure || sections.unavailable) ? (
            <div role="alert" className="flex flex-wrap items-center gap-3 rounded-xl border bg-panel p-5 text-sm">
              {detailFailure || '这条监控已不可用或你没有查看权限。'}
              <button type="button" className="btn btn-sm" onClick={() => void loadDetail(selectedWatchId)}>重新加载详情</button>
            </div>
          ) : selectedWatchId && (!detail || detail.id !== selectedWatchId) ? (
            <div role="status" className="flex items-center gap-2 rounded-xl border bg-panel p-5 text-sm text-dim">
              <Spinner size={14}/>正在加载监控详情…
            </div>
          ) : !detail ? (
            <div className="flex h-64 items-center justify-center rounded-xl border bg-panel text-xs text-faint">
              请选择左侧监控任务查看配置、健康状态、历史版本与观察记录
            </div>
          ) : (
            <div className="rounded-xl border bg-panel">
              {/* Watch Inspector Header */}
              <div className="border-b px-5 py-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-base font-semibold text-fg">{detail.name}</h2>
                      <WatchStateBadge state={detail.state} />
                      {health && (
                        <span
                          className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-2xs font-medium"
                          style={{
                            background: health.healthy
                              ? 'color-mix(in srgb, var(--ok) 14%, transparent)'
                              : 'color-mix(in srgb, var(--err) 14%, transparent)',
                            color: health.healthy ? 'var(--ok)' : 'var(--err)',
                          }}
                        >
                          <Activity size={11} />
                          {health.definition_drifted ? '口径已改，需复核'
                            : health.schedule_coverage?.pending_due_at || health.schedule_coverage?.missing_records
                              ? coverageState[health.schedule_coverage.state]
                              : health.healthy ? '运行健康' : '存在异常'}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-xs text-dim">{detail.description || '未填写说明'}</p>
                    <div className="mt-2 flex flex-wrap items-center gap-3 text-2xs text-faint tnum">
                      <span>指标 <b className="text-fg">{metricFor(detail)?.name || (advanced ? detail.metric_key : '暂不可用')}</b></span>
                      <span>生效版本 {detail.active_version ? 'v' + detail.active_version : '未启用'} / 最新 v{detail.latest_version}</span>
                      <span>已检查至 {detail.watermark_period ?? '尚无'}</span>
                      {detail.next_check_at && <span>下次计划：{formatDateTime(detail.next_check_at)}</span>}
                    </div>
                  </div>

                  {/* Lifecycle Actions */}
                  <div className="flex flex-wrap items-center gap-2">
                    {detail.latest_version > 0 && (
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={() => navigate(`/monitoring/watches/${detail.id}/replay?version=${detail.latest_version}`)}
                      >
                        <History size={13} />
                        历史回放验证 v{detail.latest_version}{detail.active_version && detail.active_version !== detail.latest_version ? '（未生效）' : ''}
                      </button>
                    )}
                    {detail.state !== 'archived' && (
                      <button type="button" className="btn btn-sm" disabled={!catalogReady} onClick={() => openEditModal(detail)}>
                        编辑配置
                      </button>
                    )}
                    {(detail.state === 'draft' || detail.state === 'paused') && detail.latest_version > 0 && (
                      <button
                        type="button"
                        className="btn btn-sm"
                        data-testid="enter-shadow-btn"
                        disabled={!!busyAction}
                        onClick={() =>
                          void handleStateTransition(
                            detail,
                            'shadow',
                            detail.state === 'paused' ? '恢复静默观察' : '进入静默观察',
                          )
                        }
                      >
                        <Eye size={13} />
                        {detail.state === 'paused' ? '恢复静默观察' : '进入静默观察'}
                      </button>
                    )}
                    {(detail.state === 'shadow' || detail.state === 'paused') && (
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={!!busyAction}
                        onClick={() => void handleStateTransition(detail, 'active', '正式启用监控')}
                      >
                        <Play size={13} />
                        正式启用
                      </button>
                    )}
                    {(detail.state === 'shadow' || detail.state === 'active') && (
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        disabled={!!busyAction}
                        onClick={() => void handleStateTransition(detail, 'paused', '人工暂停监控')}
                      >
                        <Pause size={13} />
                        暂停
                      </button>
                    )}
                    {detail.state !== 'archived' && (
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        disabled={!!busyAction}
                        onClick={() => void handleStateTransition(detail, 'archived', '归档监控任务')}
                      >
                        <Archive size={13} />
                        归档
                      </button>
                    )}
                  </div>
                </div>

                {/* Manual Check Bar */}
                {detail.latest_version > 0 && detail.state !== 'archived' && (
                  <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border bg-elev/60 px-3 py-2 text-xs">
                    <span className="text-dim">手动检查周期（{periodLabel((detail.active_version_detail ?? detail.latest_version_detail)?.grain)}）</span>
                    <input
                      type="text"
                      className="field h-7 w-36 text-xs mono"
                      value={checkPeriod}
                      aria-label="手动检查周期"
                      onChange={(e) => setEnteredPeriod(e.target.value)}
                      placeholder={periodLabel((detail.active_version_detail ?? detail.latest_version_detail)?.grain)}
                    />
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={busyAction === 'check' || ((sections.period.loading || sections.period.failed) && !checkPeriod.trim())}
                      onClick={() => void handleManualCheck(detail)}
                    >
                      {busyAction === 'check' ? '检查中…' : '立即检查并归因'}
                    </button>
                    <WatchSectionStatus title="建议检查周期" section={sections.period}/>
                    <span className="text-2xs text-faint">{detail.state !== 'active' ? '当前状态不发送外部通知。' :
                      detail.active_version_detail?.notifications?.length ? '已配置通知渠道，实际送达取决于通知服务。' : '未配置外部通知渠道，请在「待处理」中查看。'}</span>
                  </div>
                )}
              </div>

              {/* Tabs */}
              <div className="flex gap-1 border-b px-5">
                {[
                  { k: 'overview', l: '生效规则与健康状态' },
                  { k: 'versions', l: `版本记录 (${versions?.length ?? (sections.versions.failed ? '读取失败' : '…')})` },
                  { k: 'observations', l: `历史观察记录 (${observations?.length ?? (sections.observations.failed ? '读取失败' : '…')})` },
                ].map((t) => (
                  <button
                    key={t.k}
                    type="button"
                    onClick={() => setDetailTab(t.k as typeof detailTab)}
                    className={clsx(
                      'border-b-2 px-3 py-2.5 text-xs font-medium transition-colors',
                      detailTab === t.k ? 'border-[var(--accent)] text-fg' : 'border-transparent text-dim hover:text-fg',
                    )}
                  >
                    {t.l}
                  </button>
                ))}
              </div>

              {/* Tab Content */}
              <div className="p-5">
                {detailTab === 'overview' && (
                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    <WatchSummary watch={detail} metric={metricFor(detail)} advanced={advanced} />
                    <WatchSectionStatus title="健康状态" section={sections.health}/>

                    {health && (
                      <div className="rounded-lg border bg-elev/40 p-3.5 text-xs">
                        <h3 className="font-semibold text-fg">检查进展</h3>
                        <dl className="mt-2.5 grid grid-cols-[120px_1fr] gap-y-1.5 text-2xs tnum">
                          <dt className="text-faint">累计有效观察</dt>
                          <dd className="text-fg">{health.total_observations} 条</dd>
                          <dt className="text-faint">数据质量阻断</dt>
                          <dd className="text-fg">{health.quality_blocked_count} 条</dd>
                          <dt className="text-faint">尚在跟踪的异常</dt>
                          <dd className="text-fg">{health.open_incident_count} 条</dd>
                          <dt className="text-faint">待处理事项</dt>
                          <dd className="text-fg">{health.followup_count} 条，其中待复核 {health.pending_review_count} 条</dd>
                          <dt className="text-faint">口径变更</dt>
                          <dd className={health.definition_drifted ? 'text-[var(--err)] font-medium' : 'text-[var(--ok)]'}>
                            {health.definition_drifted ? '有变更，请复核新版本' : '无变更'}
                          </dd>
                          <dt className="text-faint">判定分布</dt>
                          <dd className="flex flex-wrap gap-2 text-dim">{Object.keys(health.by_gate_status).length ?
                            Object.entries(health.by_gate_status).map(([label, count]) =>
                              <span key={label}><GateBadge status={label} /> {count} 条</span>) : '暂无记录'}</dd>
                          <dt className="text-faint">可信度分布</dt>
                          <dd className="flex flex-wrap gap-2 text-dim">{Object.keys(health.by_trust_level).length ?
                            Object.entries(health.by_trust_level).map(([label, count]) =>
                              <span key={label}><TrustBadge level={label} compact /> {count} 条</span>) : '暂无记录'}</dd>
                        </dl>
                        {health.schedule_coverage && (
                          <ScheduleCoverage
                            coverage={health.schedule_coverage}
                            busy={!!busyAction}
                            onRetry={() => void handleStateTransition(detail, detail.state, `从 ${health.schedule_coverage?.pending_from ?? '原排期'} 重新补查`)}
                          />
                        )}
                      </div>
                    )}
                  </div>
                )}

                {detailTab === 'versions' && (
                  <div className="flex flex-col gap-2.5">
                    {!versions ? <WatchSectionStatus title="版本记录" section={sections.versions}/> : versions.length === 0 ? (
                      <div className="py-8 text-center text-xs text-faint">尚未保存过配置版本</div>
                    ) : (
                      versions.map((v) => (
                        <div key={v.id} className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-elev/40 px-4 py-3 text-xs">
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="font-semibold text-fg">v{v.version}</span>
                              {detail.active_version === v.version && (
                                <span className="rounded px-1.5 py-0.5 text-2xs font-medium text-[var(--ok)]" style={{ background: 'color-mix(in srgb, var(--ok) 14%, transparent)' }}>
                                  当前生效
                                </span>
                              )}
                              {v.rolled_back_from_version && (
                                <span className="text-2xs text-dim">回退自 v{v.rolled_back_from_version}</span>
                              )}
                              <span className="text-2xs text-faint">
                                {v.created_by} · {formatDateTime(v.created_at)}
                              </span>
                            </div>
                            <p className="mt-1 text-2xs text-dim">{v.note || '无版本备注'}</p>
                            <div className="mt-1 mono text-[11px] text-faint">
                              {conditionText(watchForm({...detail, draft_config: {...v}}, metricFor(detail)?.unit), metricFor(detail)?.unit ?? '')}
                              {advanced && <details className="mt-1">
                                <summary className="cursor-pointer">查看规则原文</summary>
                                <p>口径指纹 {v.definition_hash.slice(0, 12)} · 规则 {JSON.stringify(v.rule)}</p>
                              </details>}
                            </div>
                          </div>
                          <div className="flex items-center gap-2">
                            <Link
                              to={`/monitoring/watches/${detail.id}/replay?version=${v.version}`}
                              className="btn btn-xs"
                            >
                              回放 v{v.version}
                            </Link>
                            {(detail.state === 'shadow' || detail.state === 'active') && detail.active_version !== v.version && (
                              <button
                                type="button"
                                className="btn btn-xs"
                                data-testid={`activate-version-${v.version}`}
                                disabled={!!busyAction}
                                onClick={() =>
                                  void handleStateTransition(
                                    detail,
                                    detail.state,
                                    `切换生效版本至 v${v.version}`,
                                    v.version,
                                  )
                                }
                              >
                                切换生效 v{v.version}
                              </button>
                            )}
                            {detail.latest_version !== v.version && detail.state !== 'archived' && (
                              <button
                                type="button"
                                className="btn btn-xs btn-ghost"
                                disabled={!!busyAction}
                                onClick={() => void handleRollback(detail, v.version)}
                              >
                                <RotateCcw size={12} />
                                回退到此版本
                              </button>
                            )}
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                )}

                {detailTab === 'observations' && (
                  <div className="overflow-x-auto">
                    {!observations ? <WatchSectionStatus title="历史观察记录" section={sections.observations}/> : observations.length === 0 ? (
                      <div className="py-8 text-center text-xs text-faint">尚无检查观察记录</div>
                    ) : (
                      <table className="w-full border-collapse text-left text-xs tnum">
                        <thead>
                          <tr className="border-b text-2xs text-faint">
                            <th className="py-2 pr-3 font-medium">统计期</th>
                            <th className="py-2 pr-3 font-medium">实际值</th>
                            <th className="py-2 pr-3 font-medium">基准 / 对比期</th>
                            <th className="py-2 pr-3 font-medium">偏离</th>
                            <th className="py-2 pr-3 font-medium">判定状态</th>
                            <th className="py-2 pr-3 font-medium">可信等级</th>
                            <th className="py-2 pr-3 font-medium">连续计数</th>
                            <th className="py-2 font-medium">归因</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y">
                          {observations.map((o) => (
                            <tr key={o.id} className="hover:bg-hover/40">
                              <td className="py-2 pr-3 mono">
                                {o.period_end}
                                <div className="text-2xs text-faint">{Object.values(o.scope).join(' / ')}</div>
                                {o.trigger_kind === 'gap_backfill' && (
                                  <div className="text-2xs text-dim">事后补查 {o.observed_at && formatDateTime(o.observed_at)}</div>
                                )}
                              </td>
                              <td className="py-2 pr-3 font-medium">
                                {o.metric_value != null ? `${o.metric_value.toFixed(2)}${o.unit}` : '缺失'}
                              </td>
                              <td className="py-2 pr-3 text-dim">
                                {o.expected_value != null ? `${o.expected_value.toFixed(2)}${o.unit}` : '—'}
                                {o.base_period && <span className="ml-1 mono text-2xs text-faint">({o.base_period})</span>}
                              </td>
                              <td
                                className="py-2 pr-3 font-medium"
                                style={{
                                  color:
                                    o.delta_vs_expected != null && o.delta_vs_expected < 0
                                      ? 'var(--err)'
                                      : o.delta_vs_expected != null && o.delta_vs_expected > 0
                                        ? 'var(--ok)'
                                        : 'var(--text-dim)',
                                }}
                              >
                                {o.delta_vs_expected != null
                                  ? `${o.delta_vs_expected > 0 ? '+' : ''}${o.delta_vs_expected.toFixed(2)}`
                                  : '—'}
                              </td>
                              <td className="py-2 pr-3"><GateBadge status={o.gate_status} /></td>
                              <td className="py-2 pr-3"><TrustBadge level={o.trust_level} compact /></td>
                              <td className="py-2 pr-3 text-2xs text-dim">
                                异常 {o.consecutive_breach_count} / 恢复 {o.consecutive_recover_count}
                              </td>
                              <td className="py-2">
                                {o.diagnosis_run_id ? (
                                  <Link
                                    to={`/monitoring/checks/${o.diagnosis_run_id}`}
                                    className="text-2xs font-medium text-accent hover:underline"
                                  >
                                    {o.diagnosis_status === 'skipped_budget' ? '预算不足 · 查看记录' : '查看归因'}
                                  </Link>
                                ) : (
                                  <span className="text-2xs text-faint">{o.diagnosis_status}</span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>
                )}
              </div>
            </div>
          )}
        </section>
      </div>

      {activation && (
        <Modal open title="启用前核对" width={520} onClose={() => setActivation(undefined)}
          footer={<>
            <button type="button" className="btn btn-sm" onClick={() => setActivation(undefined)}>保持原状态</button>
            <Link className="btn btn-sm" to={`/monitoring/watches/${activation.watch.id}/replay?version=${activation.review.version}`}>检查更多周期</Link>
            {activation.review.allowed && <button type="button" className="btn btn-sm btn-primary" disabled={!!busyAction}
              onClick={() => void handleStateTransition(activation.watch, 'active', activation.reason, activation.review.version, activation.review.receipt)}>确认启用</button>}
          </>}>
          <div className="space-y-2 text-sm" data-testid="activation-preview">
            <p>{activation.watch.name} · v{activation.review.version}</p>
            <p>最近已结束的周期 {activation.review.period} · 可判断 {activation.review.evidence.usable}/{activation.review.evidence.checks} 次 ·
              触发 {activation.review.triggered} 次 · 独立核验通过 {activation.review.evidence.verified} 次</p>
            <p className={activation.review.allowed ? 'text-fg' : 'text-warn'}>{activation.review.message}</p>
            {advanced && !!activation.review.eligible_channels?.length &&
              <p>已核对可用渠道 · {activation.review.eligible_channels.join('、')}</p>}
            <p className="text-xs text-dim">已配置 {activation.review.recipients} 个通知目标。本次检查不发送通知，也不补发过去的提醒。</p>
          </div>
        </Modal>
      )}

      {/* Create / Edit Watch Modal with NL + Form Tabs */}
      <Modal
        open={createOpen}
        onClose={closeEditor}
        title={editingWatch ? `编辑监控配置 · ${editingWatch.name}` : '新建指标跟踪'}
        width={720}
        footer={!catalogReady ? (
          <button type="button" className="btn btn-sm" onClick={closeEditor}>取消</button>
        ) : (
          <div className="flex w-full flex-wrap items-center justify-end gap-2">
            {error && (createTab === 'form' || nlResult) && <span role="alert" className="mr-auto w-full text-xs text-warn sm:w-auto">{error}</span>}
            <button type="button" className="btn btn-sm" onClick={closeEditor} disabled={saving}>
              取消
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={saving || previewBusy || nlBusy || needsConfirmation || !!error || !form.name.trim()}
              onClick={() => void handleSaveWatch(false)}
            >
              仅存草稿
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={saving || previewBusy || nlBusy || managedByOthers || needsConfirmation || !!error || !form.name.trim()}
              onClick={() => void handleSaveWatch(true)}
            >
              <Save size={13} />
              {saving ? '保存中…' : '保存新版本并准备回放'}
            </button>
          </div>
        )}
      >
        {!catalogReady ? <WatchCatalogNotice status={catalog.status} retry={() => void loadCatalog()} /> :
        <fieldset disabled={saving || nlBusy} className="flex min-w-0 flex-col gap-4">
          {editingWatch && (
            <WatchAdjustmentPanel key={editingWatch.id} watch={editingWatch} form={form}
              requirement={nlPrompt} definitionRef={selection?.ref} unit={selectedMetricObj?.unit ?? ''} onBusy={setNlBusy}
              onApply={next => { setAdjusted(true); setForm(next) }} />
          )}
          {!editingWatch && !origin && !question && (
            <div className="flex gap-2 border-b pb-2">
              <button
                type="button"
                className={clsx(
                  'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium',
                  createTab === 'nl' ? 'bg-accent text-white' : 'bg-elev text-dim hover:text-fg',
                )}
                onClick={() => setCreateTab('nl')}
              >
                <Wand2 size={13} />
                自然语言起草
              </button>
              <button
                type="button"
                className={clsx(
                  'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium',
                  createTab === 'form' ? 'bg-accent text-white' : 'bg-elev text-dim hover:text-fg',
                )}
                onClick={() => setCreateTab('form')}
              >
                <ShieldCheck size={13} />
                逐项填写
              </button>
            </div>
          )}

          {selection && !question && <p className="text-xs">{editingWatch ? '已核对问数选择的口径' : '已从口径目录选择'} {selection.name} · {selection.caption} · 版本 {selection.edition}。请确认跟踪范围和规则。</p>}
          {createTab === 'nl' && !editingWatch && !origin && !question && (
            <div className="flex flex-col gap-3 rounded-lg border bg-elev/50 p-3.5">
              <label className="text-xs font-medium text-fg">
                描述业务监控需求。重新起草会替换表单内容，不会自动启用监控或通知。
              </label>
              <textarea
                className="field min-h-20 text-xs"
                aria-label="业务监控需求"
                value={nlPrompt}
                disabled={nlBusy || saving}
                onChange={(e) => {
                  setNlPrompt(e.target.value)
                  if (nlResult) {
                    setNlResult(null)
                    setForm(defaultsFor(selectedMetricObj && selection ? selectedMetricObj : undefined))
                  }
                }}
                placeholder={selectedMetricObj ? watchExample(selectedMetricObj) : '说明检查周期、指标、业务范围和触发条件，可从下方模板开始。'}
              />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap gap-1.5">
                  {(selection ? metrics.filter(m => m.key === selection.metric_key) : metrics.slice(0, 2)).map((m) => {
                    const ex = watchExample(m)
                    return (
                      <button
                        key={m.key}
                        type="button"
                        className="rounded-full border bg-panel px-2.5 py-1 text-[11px] text-dim hover:border-[var(--accent)] hover:text-fg"
                        disabled={nlBusy || saving}
                        onClick={() => {
                          setNlPrompt(ex)
                          setNlResult(null)
                          setForm(defaultsFor(selection ? m : undefined))
                        }}
                      >
                        快速模板：{m.name}
                      </button>
                    )
                  })}
                </div>
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={nlBusy || saving}
                  onClick={() => void handleParseNL()}
                >
                  <Sparkles size={13} />
                  {nlBusy ? '解析中…' : 'AI 生成结构化草稿'}
                </button>
              </div>

              {nlResult && (
                <div className="mt-1 flex flex-col gap-2 rounded-lg border bg-panel p-3 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="inline-flex items-center gap-1 font-semibold text-[var(--ok)]">
                      <CheckCircle2 size={13} />
                      {form.metric_key ? '请核对草稿和待确认项。' : '无法确定指标，请手动选择后填写规则。'}
                    </span>
                    <button
                      type="button"
                      className="text-2xs font-medium text-accent hover:underline"
                      onClick={() => setCreateTab('form')}
                    >
                      切到表单精细调整 →
                    </button>
                  </div>
                  <p className="text-2xs text-faint">{nlResult.safety_notice}</p>
                </div>
              )}
            </div>
          )}

          {nlResult && <div data-testid="watch-confirm" className="space-y-2 rounded-lg border bg-panel p-3 text-xs">
            {nlResult.ambiguities.filter(a => a.field === 'scope' || (!selection && a.field === 'metric_key')).map((a, i) =>
              <p className="text-warn" key={i}>{a.question}</p>)}
            {selectedMetricObj && <>
              <p>请先调整下方规则，再逐项确认。修改后需要重新核对。</p>
              {[null, ...pending].map((a, i) => <label key={i} className="flex items-start gap-2">
                <input type="checkbox" checked={confirmed.includes(i - 1)}
                  onChange={e => setConfirmed(e.target.checked ? [...confirmed, i - 1] : confirmed.filter(k => k !== i - 1))} />
                <span>{a ? a.question : '确认跟踪指标为「' + selectedMetricObj.name + '」，已核对范围与检查规则。'}</span>
              </label>)}</>}
          </div>}
          {/* Source check provenance banner when created from a check sheet */}
          {fromCheckDraft && !editingWatch && (
            <div
              className="rounded-lg border px-3.5 py-2.5 text-xs"
              data-testid="from-check-banner"
              style={{
                background: 'color-mix(in srgb, var(--accent) 8%, var(--bg-panel))',
                borderColor: 'color-mix(in srgb, var(--accent) 30%, var(--border))',
              }}
            >
              <div className="font-semibold text-fg">
                已从检查单 <span className="mono">{fromCheckDraft.from_check_run_id.slice(0, 10)}</span> 自动带入配置草稿
              </div>
              <div className="mt-1 text-2xs text-dim">
                原检查范围：{fromCheckDraft.source_check.scope_label} · 对比期 {fromCheckDraft.source_check.base_period} →{' '}
                {fromCheckDraft.source_check.target_period} · 默认停留在草稿态且外部通知关闭，请确认参数并预览受影响对象后再保存。
              </div>
            </div>
          )}

          {(createTab === 'form' || nlResult) && (
            <div className="grid grid-cols-1 gap-x-3 gap-y-5 sm:grid-cols-2 text-xs">
              <WatchQuestion number={1} title="想跟踪什么指标？">
                <div>
                  <label htmlFor="watch-name" className="mb-1 block text-xs font-medium text-dim">跟踪目的或名称</label>
                  <input
                    id="watch-name"
                    className="field"
                    value={form.name}
                    onChange={(e) => setForm({ ...form, name: e.target.value })}
                    placeholder="请输入业务监控名称"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-2xs font-medium text-dim">
                    跟踪指标 *{selectedMetricObj ? ` · 单位 ${selectedMetricObj.unit || '无'} · ${form.grain === 'month' ? '按月' : form.grain === 'week' ? '按周' : '按日'}` : ''}
                  </label>
                  <select
                    className="field"
                    aria-label="监控指标"
                    disabled={!!editingWatch || !!selection || !!origin}
                    value={form.metric_key}
                    onChange={(e) => {
                      setFromCheckDraft(null)
                      setHistory(null)
                      const chosen = metrics.find(m => m.key === e.target.value)
                      const defaults = defaultsFor(chosen)
                      const autoName = !form.name.trim() || form.name === selectedMetricObj?.name + ' 持续跟踪'
                      setForm({
                        ...defaults, name: autoName ? chosen ? chosen.name + ' 持续跟踪' : '' : form.name,
                        description: form.description,
                        cron: form.cron === scheduleFor(form.grain) ? defaults.cron : form.cron,
                        timezone: form.timezoneChosen ? form.timezone : defaults.timezone, timezoneChosen: form.timezoneChosen,
                        on_data_update: form.on_data_update,
                      })
                    }}
                  >
                    <option value="">请选择指标…</option>
                    {metrics.map((m) => (
                      <option key={m.key} value={m.key}>
                        {m.name}{m.unit && ' · ' + m.unit}{advanced ? ' (' + m.key + ')' : m.description ? ' · ' + m.description : ''}
                      </option>
                    ))}
                  </select>
                </div>
              </WatchQuestion>
              <WatchQuestion number={2} title="要看哪些业务对象？">
                <div className="sm:col-span-2">
                  {question ? <QuestionObjects draft={question} selected={selectedObjects} confirmAll={confirmAll}
                    update={(refs, all) => { setSelectedObjects(refs); setConfirmAll(all); setForm(form) }}
                    open={id => { closeEditor(); setSearchParams({watch: id}, {replace: true}) }} /> :
                  <BusinessScopePicker
                    onContextLoaded={context => {
                      setHistory(context)
                      const zone = context.published_timezone
                      if (!editingWatch && !origin && !nlResult && zone && !form.timezoneChosen && form.timezone !== zone) {
                        setForm(prev => prev.metric_key === context.metric_key && !prev.timezoneChosen
                          ? {...prev, timezone: zone} : prev)
                      }
                    }}
                    key={form.metric_key}
                    requireExplicitAll
                    metricKey={form.metric_key}
                    scope={form.scope}
                    explicitAllScope={form.explicitAllScope}
                    monitoringTarget={form.monitoringTarget}
                    allowAdvancedJson={advanced}
                    onChange={({ scope, explicitAllScope, monitoringTarget, scopeError }) =>
                      setForm((prev) => ({
                        ...prev,
                        scope,
                        explicitAllScope,
                        monitoringTarget,
                        roster: undefined,
                        scopeError,
                      }))
                    }
                  />}
                </div>
                {usesRoster(form) && <div className="sm:col-span-2 flex flex-wrap items-center gap-2">
                  <button type="button" className="btn btn-sm" disabled={!!error || previewBusy || saving}
                    onClick={() => void checkDraft(draftConfig(), true)}>核对跟踪名单</button>
                  <span className="text-dim">{form.roster
                    ? '本次已选 ' + form.roster.objects.length + ' 个对象，新增 ' + form.roster.added + ' 个，移除 ' + form.roster.removed + ' 个。'
                    : '仅跟踪确认过的对象。可在这里添加或移除。'}</span>
                </div>}
              </WatchQuestion>
              <WatchQuestion number={3} title="什么变化算异常？">
                <WatchHistory form={form} context={history} update={setForm} />
                <div>
                  <label className="mb-1 block text-xs font-medium text-dim">与什么比较</label>
                  <select
                    className="field"
                    aria-label="对比基准模型"
                    value={form.baseline_kind}
                    onChange={(e) => {
                      const fixed = e.target.value === 'fixed_threshold'
                      setForm({...form, baseline_kind: e.target.value,
                        op: fixed ? (form.direction === 'up' ? 'gt' : 'lt') : form.op,
                        direction: fixed && form.direction === 'both' ? 'down' : form.direction})
                    }}
                  >
                    {baselines.filter(o => o.value !== 'rolling_median_mad' || form.baseline_kind === o.value).filter(o =>
                      form.grain === 'day' || !o.value.startsWith('same_weekday') || o.value === form.baseline_kind,
                    ).map((o) => (
                      <option key={o.value} value={o.value === 'period_over_period' && form.baseline_kind === 'previous_period' ? 'previous_period' : o.value}>
                        {o.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  {form.baseline_kind === 'fixed_threshold' ? <label className="block text-2xs font-medium text-dim">
                    固定阈值条件（{selectedMetricObj?.unit || '指标单位'}）
                    <select className="field mt-1" aria-label="固定阈值条件" value={form.op}
                      onChange={e => {
                        const op = e.target.value
                        setForm({...form, op, direction: op.startsWith('l') ? 'down' : op.startsWith('g') ? 'up' : 'both'})
                      }}>
                      <option value="lt">低于</option><option value="lte">低于或等于</option>
                      <option value="gt">高于</option><option value="gte">高于或等于</option>
                      <option value="between">区间以内（含边界）</option><option value="outside">区间以外（不含边界）</option>
                    </select>
                  </label> : <>
                  <label className="mb-1 block text-2xs font-medium text-dim">异常方向与变化单位</label>
                  <div className="flex gap-2">
                    <select
                      className="field flex-1"
                      aria-label="异常方向"
                      value={form.direction}
                      onChange={(e) => setForm({ ...form, direction: e.target.value as WatchFormState['direction'] })}
                    >
                      <option value="down">下降异常</option>
                      <option value="up">上升异常</option>
                      <option value="both">双向偏离</option>
                    </select>
                    <select
                      className="field flex-1"
                      aria-label="变化单位"
                      value={form.change_unit}
                      onChange={(e) => setForm({ ...form, change_unit: e.target.value as WatchFormState['change_unit'] })}
                    >
                      {(selectedMetricObj?.unit?.includes('%') || form.change_unit === 'pp') && <option value="pp">个百分点 (pp)</option>}
                      <option value="pct">相对百分比 (%)</option>
                      <option value="abs">绝对数值（{selectedMetricObj?.unit || '指标单位'}）</option>
                    </select>
                  </div></>}
                </div>
                <div className="grid grid-cols-2 gap-2">
                  <div>
                    <label className="mb-1 block text-2xs font-medium text-dim">{isRange(form) ? '下限' : hasSecondThreshold(form) ? '下降阈值' : '异常阈值'}</label>
                    <input
                      type="number"
                      step="0.1"
                      className="field tnum"
                      aria-label={isRange(form) ? '下限' : hasSecondThreshold(form) ? '下降阈值' : '异常阈值'}
                      placeholder={form.original?.form.threshold === '' ? '沿用评分条件' : '请填写阈值'}
                      value={form.threshold}
                      onChange={(e) => setForm({ ...form, threshold: e.target.value === '' ? '' : Number(e.target.value) })}
                    />
                  </div>
                  {hasSecondThreshold(form) && <label className="text-2xs font-medium text-dim">
                    {isRange(form) ? '上限' : '上升阈值'}
                    <input type="number" step="any" className="field tnum mt-1"
                      value={form.upper}
                      onChange={e => setForm({...form, upper: e.target.value === '' ? '' : Number(e.target.value)})} />
                  </label>}
                  <div>
                    <label className="mb-1 block text-2xs font-medium text-dim">连续期数</label>
                    <input
                      type="number"
                      min={1}
                      max={30}
                      className="field tnum"
                      aria-label="连续期数"
                      value={form.consecutive}
                      onChange={(e) => setForm({ ...form, consecutive: e.target.value === '' ? '' : Number(e.target.value) })}
                    />
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-2">
                  {!isRange(form) && <div>
                    <label className="mb-1 block text-2xs font-medium text-dim">恢复阈值</label>
                    <input
                      type="number"
                      step="0.1"
                      className="field tnum"
                      aria-label="恢复阈值"
                      placeholder="沿用原恢复规则"
                      value={form.recover_threshold}
                      onChange={(e) => setForm({ ...form, recover_threshold: e.target.value === '' ? '' : Number(e.target.value) })}
                    />
                  </div>}
                  <div>
                    <label className="mb-1 block text-2xs font-medium text-dim">持续恢复期数</label>
                    <input
                      type="number"
                      min={1}
                      max={30}
                      className="field tnum"
                      value={form.recover_periods}
                      onChange={(e) => setForm({ ...form, recover_periods: e.target.value === '' ? '' : Number(e.target.value) })}
                    />
                  </div>
                </div>
              </WatchQuestion>
              <WatchQuestion number={4} title="何时检查？">
                <WatchSchedule form={form} update={setForm} />
                {history?.metric_key === form.metric_key && !!history.published_timezone && history.published_timezone !== form.timezone &&
                  <p className="sm:col-span-2 text-warn">指标按 {history.published_timezone} 确定业务日期，当前检查使用 {form.timezone}，请核对。</p>}
                {!editingWatch && selectedMetricObj && (
                  <WatchDefaultsPanel key={form.metric_key} form={form} update={setForm} />
                )}
              </WatchQuestion>
              <WatchQuestion number={5} title="谁能看到提醒？">
                <WatchRecipients form={form} update={setForm} canManage={advanced} />
              </WatchQuestion>
              <details className="sm:col-span-2 rounded-lg border p-3" data-testid="watch-advanced">
              <summary className="cursor-pointer font-medium">高级设置 · 调查、核验和资源限额</summary>
              <div className="mt-3 grid gap-3 sm:grid-cols-2">
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">调度 Cron（{form.timezone}）</label>
                <input
                  className="field mono"
                  aria-label="调度 Cron"
                  value={form.cron}
                  onChange={(e) => setForm({ ...form, cron: e.target.value, frequency: undefined })}
                />
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">异常调查方式</label>
                <select
                  className="field"
                  value={form.investigation_mode}
                  onChange={(e) =>
                    setForm({ ...form, investigation_mode: e.target.value as WatchFormState['investigation_mode'] })
                  }
                >
                  {INV_MODES.map((m) => (
                    <option key={m.value} value={m.value}>
                      {m.label}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">异常事件回溯时间窗（期）</label>
                <select
                  className="field"
                  data-testid="watch-event-window-select"
                  value={form.event_window_lag_periods}
                  onChange={(e) => setForm({ ...form, event_window_lag_periods: e.target.value })}
                >
                  <option value="">沿用已发布事件绑定默认规则</option>
                  <option value="0">0 期（仅查异常当期）</option>
                  <option value="1">1 期（异常当期及前 1 期）</option>
                  {Array.from({ length: 13 }, (_, i) => i + 2).map(n => (
                    <option key={n} value={n}>{n} 期（异常当期及前 {n} 期）</option>
                  ))}
                </select>
              </div>
              <div className="sm:col-span-2 grid grid-cols-2 gap-2 sm:grid-cols-3">
                <label>
                  <span className="mb-1 block text-2xs text-dim">诊断总请求上限（含核验）</span>
                  <input
                    type="number" min={0} step={1} className="field tnum" placeholder="不额外限制"
                    data-testid="watch-max-source-requests"
                    value={form.max_source_requests}
                    onChange={(e) => setForm({ ...form, max_source_requests: e.target.value === '' ? '' : Number(e.target.value) })}
                  />
                </label>
                <div>
                  <label className="mb-1 block text-2xs text-dim">归因查询上限</label>
                  <input type="number" min={1} className="field tnum" value={form.max_queries} onChange={(e) => setForm({ ...form, max_queries: e.target.value === '' ? '' : Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">最大调查深度</label>
                  <input type="number" min={0} className="field tnum" value={form.max_depth} onChange={(e) => setForm({ ...form, max_depth: e.target.value === '' ? '' : Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">最多跨对象层数</label>
                  <input type="number" min={0} max={3} className="field tnum" value={form.max_hops} onChange={(e) => setForm({ ...form, max_hops: e.target.value === '' ? '' : Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">诊断时限（秒）</label>
                  <input type="number" min={5} max={300} className="field tnum" value={form.max_seconds} onChange={(e) => setForm({ ...form, max_seconds: e.target.value === '' ? '' : Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">模型调用上限</label>
                  <input type="number" min={0} className="field tnum" value={form.max_llm_calls} onChange={(e) => setForm({ ...form, max_llm_calls: e.target.value === '' ? '' : Number(e.target.value) })} />
                </div>
              </div>
              <p className="sm:col-span-2 text-2xs leading-relaxed text-dim">
                每次诊断单独计量。总请求包括独立核验、归因取数和分页，触发诊断的监控检查另计。
                总上限填 0 将阻止诊断取数，证据快照不重复计次。
              </p>
              <div className="sm:col-span-2 flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-elev/40 px-3 py-2.5">
                <div className="flex flex-wrap items-center gap-4">
                  <label className="inline-flex items-center gap-2 text-xs text-fg">
                    <input
                      type="checkbox"
                      checked={form.require_verified_trust}
                      onChange={(e) => setForm({ ...form, require_verified_trust: e.target.checked })}
                    />
                    强制要求独立复算可信
                  </label>
                </div>
              </div>
              </div>
              </details>
              {selectedMetricObj && <WatchReview form={form} name={selectedMetricObj.name} unit={selectedMetricObj.unit}
                inheritedRange={inheritedRange} />}
              <div className="sm:col-span-2 flex flex-wrap items-center justify-end gap-2">
                <button
                  type="button"
                  className="btn btn-xs"
                  data-testid="preview-watch-draft-btn"
                  disabled={previewBusy || saving || !!error}
                  onClick={() => void checkDraft(draftConfig())}
                >
                  {previewBusy ? '预览中…' : '预览检查范围和时间'}
                </button>
              </div>
              {draftPreview && (
                <div
                  className="sm:col-span-2 rounded-lg border bg-elev/50 p-3 text-2xs space-y-1.5"
                  data-testid="watch-draft-preview-card"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className={clsx('font-semibold', draftPreview.valid ? 'text-[var(--ok)]' : 'text-[var(--err)]')}>
                      {draftPreview.valid ? '配置校验通过 · 受影响对象预览' : `配置存在 ${draftPreview.issues.length} 项阻断问题`}
                    </span>
                    <span className="text-faint">预览不发送外部提醒</span>
                  </div>
                  {draftPreview.has_reconcile_spec != null && (
                    <div className="flex flex-wrap gap-3 text-2xs text-dim" data-testid="watch-rule-origin">
                      <span>{draftPreview.has_reconcile_spec ? '已绑定独立复算规范' : '仅观察读数'}</span>
                      <span>业务日历 · {draftPreview.calendar_ref || '默认'}</span>
                      {origin && <span>沿用检查单 {origin.slice(0, 10)}</span>}
                    </div>
                  )}
                  {draftPreview.target_preview && (
                    <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-3 text-fg">
                      <div>
                        命中对象数：<b className="tnum">{draftPreview.target_preview.object_count}</b>（{draftPreview.target_preview.mode === 'overall' ? '整体' : draftPreview.target_preview.mode === 'both' ? '整体和逐个对象' : '逐个对象'}）
                      </div>
                      <div>
                        单次预计检查：<b className="tnum">{draftPreview.target_preview.estimated_checks_per_run}</b> 项
                      </div>
                      <div>
                        下次预计触发：<span className="mono">{draftPreview.next_check_at_preview ? formatDateTime(draftPreview.next_check_at_preview) : '按事件/手动触发'}</span>
                      </div>
                    </div>
                  )}
                  {!!draftPreview.target_preview?.pending_new_objects?.length &&
                    <p className="text-warn">另有 {draftPreview.target_preview.pending_new_objects.length} 个新对象尚未纳入跟踪。</p>}
                  {draftPreview.target_preview?.truncated &&
                    <p className="text-warn">当前名单已达到数量上限，仅检查其中一部分对象。请缩小范围后核对。</p>}
                  {draftPreview.target_preview && draftPreview.target_preview.sample_labels.length > 0 && (
                    <div className="text-dim">
                      受影响对象示例：{draftPreview.target_preview.sample_labels.slice(0, 6).join('、')}
                      {draftPreview.target_preview.object_count > 6 ? ` 等共 ${draftPreview.target_preview.object_count} 个` : ''}
                    </div>
                  )}
                  {draftPreview.issues.length > 0 && (
                    <ul className="list-disc pl-4 text-[var(--err)] space-y-0.5">
                      {draftPreview.issues.map((is, idx) => (
                        <li key={idx}>{is.message}</li>
                      ))}
                    </ul>
                  )}
                  {draftPreview.warnings.length > 0 && (
                    <ul className="list-disc pl-4 text-[var(--warn)] space-y-0.5">
                      {draftPreview.warnings.slice(0, 3).map((w, idx) => (
                        <li key={idx}>{w.message}</li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          )}
        </fieldset>}
      </Modal>
      {rosterOpen && draftPreview?.target_preview && <WatchRosterDialog
        preview={draftPreview.target_preview}
        limit={draftPreview.monitoring_target?.max_objects ?? form.monitoringTarget.max_objects ?? 100}
        onClose={() => setRosterOpen(false)}
        onApply={roster => setForm({...form, roster})}
      />}
    </MonitoringLayout>
  )
}
