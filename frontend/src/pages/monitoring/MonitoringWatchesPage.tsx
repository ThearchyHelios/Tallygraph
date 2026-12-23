import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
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
import { changeUnit, periodLabel, scheduleFor, watchExample } from './metricRules'
import type {
  MonitoringObservation,
  MonitoringTargetConfig,
  MonitoringWatch,
  MonitoringWatchVersion,
  NLWatchParseResult,
  SemanticMetricSummary,
  WatchDraftFromCheckResult,
  WatchDraftPreviewResult,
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

const BASELINE_OPTIONS = [
  { value: 'same_weekday_prev_week', label: '上周同日比较（lag=7）' },
  { value: 'same_weekday_median', label: '历史同星期中位数（抗噪）' },
  { value: 'period_over_period', label: '环比上期变化' },
  { value: 'rolling_baseline', label: '滚动中位数 + MAD 稳健基准' },
  { value: 'yoy_same_period', label: '同比去年同期' },
  { value: 'fixed_threshold', label: '固定绝对阈值' },
]

const INV_MODES = [
  { value: 'deterministic', label: 'Deterministic（纯确定性 · 0 模型调用）' },
  { value: 'ai_assisted', label: 'AI Assisted（确定性核算 + AI 证据解读）' },
  { value: 'autonomous', label: 'Autonomous（受控预算 AI 自主规划调查）' },
]

interface WatchFormState {
  name: string
  description: string
  metric_key: string
  grain: string
  timezone: string
  scope: Record<string, unknown>
  explicitAllScope: boolean
  scopeError: string | null
  monitoringTarget: MonitoringTargetConfig
  cron: string
  on_data_update: boolean
  baseline_kind: string
  direction: 'down' | 'up' | 'both'
  change_unit: 'pp' | 'pct' | 'abs'
  threshold: number
  consecutive: number
  recover_threshold: number
  recover_periods: number
  event_window_lag_periods: string
  require_verified_trust: boolean
  investigation_mode: 'deterministic' | 'ai_assisted' | 'autonomous'
  max_queries: number
  max_source_requests: number | ''
  max_depth: number
  max_hops: number
  max_seconds: number
  max_llm_calls: number
}

const DEFAULT_FORM: WatchFormState = {
  name: '',
  description: '',
  metric_key: '',
  grain: 'day',
  timezone: 'Asia/Shanghai',
  scope: {},
  explicitAllScope: false,
  scopeError: null,
  monitoringTarget: {
    mode: 'overall',
    split_by: [],
    include_parent_dims: true,
    new_object_policy: 'auto_include_authorized',
  },
  cron: '0 8 * * *',
  on_data_update: false,
  baseline_kind: 'same_weekday_prev_week',
  direction: 'down',
  change_unit: 'pp',
  threshold: 3.0,
  consecutive: 2,
  recover_threshold: 1.0,
  recover_periods: 2,
  event_window_lag_periods: '',
  require_verified_trust: false,
  investigation_mode: 'ai_assisted',
  max_queries: 12,
  max_source_requests: '',
  max_depth: 2,
  max_hops: 1,
  max_seconds: 60,
  max_llm_calls: 3,
}

function defaultsFor(metric?: SemanticMetricSummary): WatchFormState {
  const grain = metric?.default_time_grain || 'day'
  return {
    ...DEFAULT_FORM, metric_key: metric?.key || '', grain,
    change_unit: changeUnit({}, metric?.unit),
    baseline_kind: ['week', 'month'].includes(grain) ? 'previous_period' : 'same_weekday_prev_week',
    cron: scheduleFor(grain),
  }
}

function readThresholds(rule: Record<string, unknown>, baseline: Record<string, unknown>, metricUnit?: string):
  Pick<WatchFormState, 'change_unit' | 'threshold' | 'recover_threshold'> {
  const unit = changeUnit(rule, metricUnit)
  if (baseline.kind === 'fixed_threshold') {
    return { change_unit: unit, threshold: Number(rule.threshold ?? 3), recover_threshold: Number(rule.recover_value ?? 1) }
  }
  const primary = rule.direction === 'up' ? 'rise' : 'drop'
  return {
    change_unit: unit,
    threshold: Number(rule[`${primary}_${unit}`] ?? rule.threshold_delta ?? 3),
    recover_threshold: Number(rule[`recover_${unit}`] ?? rule.recover_abs ?? 1),
  }
}

function buildDraftConfigFromForm(f: WatchFormState): Record<string, unknown> {
  const scope: Record<string, unknown> = { ...(f.scope || {}) }
  const rule: Record<string, unknown> = {
    direction: f.direction,
    change_unit: f.change_unit,
    consecutive: f.consecutive,
    recover_periods: f.recover_periods,
    event_window_lag_periods: null,
  }
  if (f.event_window_lag_periods.trim() !== '') {
    const parsedLag = Number(f.event_window_lag_periods.trim())
    if (Number.isInteger(parsedLag) && parsedLag >= 0 && parsedLag <= 14) {
      rule.event_window_lag_periods = parsedLag
    }
  }
  if (f.baseline_kind === 'fixed_threshold') {
    rule.op = f.direction === 'up' ? 'gt' : 'lt'
    rule.threshold = f.threshold
    rule.recover_value = f.recover_threshold
  } else if (f.change_unit === 'pct') {
    if (f.direction !== 'up') rule.drop_pct = f.threshold
    if (f.direction !== 'down') rule.rise_pct = f.threshold
    rule.recover_pct = f.recover_threshold
  } else if (f.change_unit === 'pp') {
    if (f.direction !== 'up') rule.drop_pp = f.threshold
    if (f.direction !== 'down') rule.rise_pp = f.threshold
    rule.recover_pp = f.recover_threshold
  } else {
    rule.threshold_delta = f.threshold
    rule.recover_abs = f.recover_threshold
  }

  const baseline: Record<string, unknown> = { kind: f.baseline_kind }
  if (f.baseline_kind === 'same_weekday_median') {
    baseline.lookback_weeks = 8
    baseline.min_points = 4
  } else if (f.baseline_kind === 'rolling_baseline') {
    baseline.lookback_periods = 14
    baseline.min_points = 7
  }

  return {
    metric_key: f.metric_key,
    grain: f.grain,
    timezone: f.timezone,
    scope,
    explicit_all_scope: f.explicitAllScope,
    monitoring_target: f.monitoringTarget,
    baseline,
    rule,
    budget: {
      max_queries: f.max_queries,
      max_source_requests: f.max_source_requests === '' ? null : f.max_source_requests,
      max_depth: f.max_depth,
      max_hops: f.max_hops,
      max_seconds: f.max_seconds,
      max_llm_calls: f.investigation_mode === 'deterministic' ? 0 : f.max_llm_calls,
      investigation_mode: f.investigation_mode,
    },
    schedule: { cron: f.cron, on_data_update: f.on_data_update },
    notifications: [],
    require_verified_trust: f.require_verified_trust,
  }
}

export function MonitoringWatchesPage() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const [watches, setWatches] = useState<MonitoringWatch[]>([])
  const [metrics, setMetrics] = useState<SemanticMetricSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [stateFilter, setStateFilter] = useState<string>('')
  const [selectedWatchId, setSelectedWatchId] = useState<string | null>(searchParams.get('watch'))

  // Inspector state for selected watch
  const [detail, setDetail] = useState<MonitoringWatch | null>(null)
  const [versions, setVersions] = useState<MonitoringWatchVersion[]>([])
  const [observations, setObservations] = useState<MonitoringObservation[]>([])
  const [health, setHealth] = useState<WatchHealth | null>(null)
  const [detailTab, setDetailTab] = useState<'overview' | 'versions' | 'observations'>('overview')
  const [checkPeriod, setCheckPeriod] = useState('')
  const [busyAction, setBusyAction] = useState<string | null>(null)

  // Create / Edit Modal state
  const [createOpen, setCreateOpen] = useState(searchParams.get('create') === '1')
  const [createTab, setCreateTab] = useState<'nl' | 'form'>('nl')
  const [nlPrompt, setNlPrompt] = useState('')
  const [nlResult, setNlResult] = useState<NLWatchParseResult | null>(null)
  const [nlBusy, setNlBusy] = useState(false)
  const [form, setFormState] = useState<WatchFormState>(DEFAULT_FORM)
  const [saving, setSaving] = useState(false)
  const [editingWatch, setEditingWatch] = useState<MonitoringWatch | null>(null)
  const [fromCheckDraft, setFromCheckDraft] = useState<WatchDraftFromCheckResult | null>(null)
  const [draftPreview, setDraftPreview] = useState<WatchDraftPreviewResult | null>(null)
  const [previewBusy, setPreviewBusy] = useState(false)
  const previewSequence = useRef(0)
  const origin = fromCheckDraft?.metric_key === form.metric_key ? fromCheckDraft.from_check_run_id : undefined
  const setForm: typeof setFormState = useCallback((value) => {
    previewSequence.current += 1
    setPreviewBusy(false)
    setDraftPreview(null)
    setFormState(value)
  }, [])

  const loadList = useCallback(async () => {
    setLoading(true)
    try {
      const [wRes, mRes] = await Promise.all([
        monitoringApi.listWatches(stateFilter ? { state: stateFilter } : undefined),
        monitoringApi.listEnabledMetrics().catch(() => ({ items: [], total: 0 })),
      ])
      setWatches(wRes.items)
      setMetrics(mRes.items)
      if (!selectedWatchId && wRes.items.length > 0) {
        setSelectedWatchId(wRes.items[0].id)
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setLoading(false)
    }
  }, [stateFilter, selectedWatchId])

  const loadDetail = useCallback(async (wid: string) => {
    try {
      const [d, v, o, h, ctx] = await Promise.all([
        monitoringApi.getWatch(wid),
        monitoringApi.listWatchVersions(wid),
        monitoringApi.listWatchObservations(wid, { limit: 40 }),
        monitoringApi.getWatchHealth(wid),
        monitoringApi.getWatchContext(wid).catch(() => null),
      ])
      setDetail(d)
      setVersions(v.items)
      setObservations(o.items)
      setHealth(h)
      if (ctx?.date_range?.suggested_target_period) {
        setCheckPeriod(ctx.date_range.suggested_target_period)
      } else if (d.watermark_period) {
        setCheckPeriod(d.watermark_period)
      } else {
        setCheckPeriod('')
      }
    } catch (e) {
      toast.error(e)
    }
  }, [])

  useEffect(() => {
    void loadList()
  }, [loadList])

  useEffect(() => {
    if (selectedWatchId) void loadDetail(selectedWatchId)
  }, [selectedWatchId, loadDetail])

  useEffect(() => {
    const fromCheck = searchParams.get('from_check')
    if (fromCheck) {
      const next = new URLSearchParams(searchParams)
      next.delete('from_check')
      setSearchParams(next, { replace: true })
      void monitoringApi
        .getWatchDraftFromCheck(fromCheck)
        .then((res) => {
          const dc = res.draft_config || {}
          const rule = (dc.rule ?? {}) as Record<string, unknown>
          const base = (dc.baseline ?? {}) as Record<string, unknown>
          const bud = (dc.budget ?? {}) as Record<string, unknown>
          const sched = (dc.schedule ?? {}) as Record<string, unknown>
          const sc = (dc.scope && typeof dc.scope === 'object' && !Array.isArray(dc.scope) ? dc.scope : {}) as Record<string, unknown>
          const tgt = (dc.monitoring_target || {
            mode: 'overall',
            split_by: [],
            include_parent_dims: true,
            new_object_policy: 'auto_include_authorized',
          }) as MonitoringTargetConfig
          setEditingWatch(null)
          setNlResult(null)
          setFromCheckDraft(res)
          setDraftPreview(
            res.validation
              ? {
                  ...res.validation,
                  target_preview: res.target_preview ?? undefined,
                  next_check_at_preview: res.next_check_at_preview ?? null,
                }
              : null,
          )
          setFormState({
            name: res.name,
            description: res.description,
            metric_key: res.metric_key,
            grain: String(dc.grain ?? 'day'),
            timezone: String(dc.timezone ?? 'Asia/Shanghai'),
            scope: sc,
            explicitAllScope: Object.keys(sc).length === 0,
            scopeError: null,
            monitoringTarget: tgt,
            cron: String(sched.cron ?? '0 8 * * *'),
            on_data_update: Boolean(sched.on_data_update),
            baseline_kind: String(base.kind ?? 'same_weekday_prev_week'),
            direction: (String(rule.direction ?? 'down') as 'down' | 'up' | 'both'),
            ...readThresholds(rule, base, metrics.find(m => m.key === res.metric_key)?.unit),
            consecutive: Number(rule.consecutive ?? 2),
            recover_periods: Number(rule.recover_periods ?? 2),
            event_window_lag_periods: rule.event_window_lag_periods != null ? String(rule.event_window_lag_periods) : '',
            require_verified_trust: Boolean(dc.require_verified_trust),
            investigation_mode: (String(bud.investigation_mode ?? 'ai_assisted') as WatchFormState['investigation_mode']),
            max_queries: Number(bud.max_queries ?? 12),
            max_source_requests: bud.max_source_requests == null ? '' : Number(bud.max_source_requests),
            max_depth: bud.max_depth != null ? Number(bud.max_depth) : 2,
            max_hops: bud.max_hops != null ? Number(bud.max_hops) : 1,
            max_seconds: bud.max_seconds != null ? Number(bud.max_seconds) : 60,
            max_llm_calls: bud.max_llm_calls != null ? Number(bud.max_llm_calls) : 3,
          })
          setCreateTab('form')
          setCreateOpen(true)
          toast.ok('已从检查单带入范围、基准、时间窗与预算草稿，请核对并预览受影响对象后再保存')
        })
        .catch((e) => toast.error(e))
      return
    }
    if (searchParams.get('create') === '1') {
      setCreateOpen(true)
      const next = new URLSearchParams(searchParams)
      next.delete('create')
      setSearchParams(next, { replace: true })
    }
  }, [searchParams, setSearchParams, metrics])

  const openCreateModal = () => {
    setEditingWatch(null)
    setNlResult(null)
    setFromCheckDraft(null)
    setDraftPreview(null)
    setForm(defaultsFor(metrics[0]))
    setCreateTab('nl')
    setCreateOpen(true)
  }

  const handlePreviewDraft = async () => {
    if (!form.metric_key.trim()) {
      toast.warn('请先选择受管语义指标')
      return
    }
    const sequence = ++previewSequence.current
    setPreviewBusy(true)
    setDraftPreview(null)
    try {
      const config = buildDraftConfigFromForm(form)
      const res = editingWatch
        ? await monitoringApi.validateWatch(editingWatch.id, config)
        : await monitoringApi.previewWatchDraft(config, origin)
      if (sequence !== previewSequence.current) return
      setDraftPreview(res)
      if (!res.valid && res.issues.length > 0) {
        toast.warn(`配置存在 ${res.issues.length} 项阻断问题，请按提示调整`)
      } else {
        toast.ok(`预览完成：预计命中 ${res.target_preview?.object_count ?? 1} 个对象，每次检查 ${res.target_preview?.estimated_checks_per_run ?? 1} 项`)
      }
    } catch (e) {
      if (sequence === previewSequence.current) toast.error(e)
    } finally {
      if (sequence === previewSequence.current) setPreviewBusy(false)
    }
  }

  const openEditModal = (w: MonitoringWatch) => {
    const cfg = (w.draft_config && Object.keys(w.draft_config).length ? w.draft_config : w.latest_version_detail ?? {}) as Record<string, unknown>
    const rule = (cfg.rule ?? {}) as Record<string, unknown>
    const base = (cfg.baseline ?? {}) as Record<string, unknown>
    const bud = (cfg.budget ?? {}) as Record<string, unknown>
    const sched = (cfg.schedule ?? {}) as Record<string, unknown>
    const cfgScope = (cfg.scope && typeof cfg.scope === 'object' && !Array.isArray(cfg.scope) ? cfg.scope : {}) as Record<string, unknown>
    const cfgTarget = ((cfg.monitoring_target ?? rule.monitoring_target) || {
      mode: 'overall',
      split_by: [],
      include_parent_dims: true,
      new_object_policy: 'auto_include_authorized',
    }) as MonitoringTargetConfig
    setEditingWatch(w)
    setNlResult(null)
    setFromCheckDraft(null)
    setDraftPreview(null)
    setForm({
      name: w.name,
      description: w.description,
      metric_key: w.metric_key,
      grain: String(cfg.grain ?? 'day'),
      timezone: String(cfg.timezone ?? 'Asia/Shanghai'),
      scope: cfgScope,
      explicitAllScope: Object.keys(cfgScope).length === 0,
      scopeError: null,
      monitoringTarget: cfgTarget,
      cron: String(sched.cron ?? '0 8 * * *'),
      on_data_update: Boolean(sched.on_data_update),
      baseline_kind: String(base.kind ?? 'same_weekday_prev_week'),
      direction: (String(rule.direction ?? 'down') as 'down' | 'up' | 'both'),
      ...readThresholds(rule, base, metrics.find(m => m.key === w.metric_key)?.unit),
      consecutive: Number(rule.consecutive ?? 2),
      recover_periods: Number(rule.recover_periods ?? 2),
      event_window_lag_periods: rule.event_window_lag_periods != null ? String(rule.event_window_lag_periods) : '',
      require_verified_trust: Boolean(cfg.require_verified_trust),
      investigation_mode: (String(bud.investigation_mode ?? 'ai_assisted') as WatchFormState['investigation_mode']),
      max_queries: Number(bud.max_queries ?? 12),
      max_source_requests: bud.max_source_requests == null ? '' : Number(bud.max_source_requests),
      max_depth: bud.max_depth != null ? Number(bud.max_depth) : 2,
      max_hops: bud.max_hops != null ? Number(bud.max_hops) : 1,
      max_seconds: bud.max_seconds != null ? Number(bud.max_seconds) : 60,
      max_llm_calls: bud.max_llm_calls != null ? Number(bud.max_llm_calls) : 3,
    })
    setCreateTab('form')
    setCreateOpen(true)
  }

  const handleParseNL = async () => {
    if (!nlPrompt.trim()) return
    setNlBusy(true)
    try {
      const res = await monitoringApi.parseNLWatch(nlPrompt.trim())
      setNlResult(res)
      setFromCheckDraft(null)
      const dc = res.draft_config || {}
      const rule = (dc.rule ?? {}) as Record<string, unknown>
      const base = (dc.baseline ?? {}) as Record<string, unknown>
      const bud = (dc.budget ?? {}) as Record<string, unknown>
      const sched = (dc.schedule ?? {}) as Record<string, unknown>
      const parsedScope = (dc.scope && typeof dc.scope === 'object' && !Array.isArray(dc.scope) ? dc.scope : {}) as Record<string, unknown>
      const parsedTarget = (dc.monitoring_target || {
        mode: 'overall',
        split_by: [],
        include_parent_dims: true,
        new_object_policy: 'auto_include_authorized',
      }) as MonitoringTargetConfig
      setForm({
        name: res.name,
        description: res.description,
        metric_key: res.metric_key || metrics[0]?.key || '',
        grain: String(dc.grain ?? 'day'),
        timezone: String(dc.timezone ?? 'Asia/Shanghai'),
        scope: parsedScope,
        explicitAllScope: Object.keys(parsedScope).length === 0 && Boolean((res as unknown as Record<string, unknown>).scope_valid !== false),
        scopeError: (res as unknown as Record<string, unknown>).scope_valid === false ? '检测到未解析或存在歧义的业务对象编码，请核对业务范围后再保存' : null,
        monitoringTarget: parsedTarget,
        cron: String(sched.cron ?? '0 8 * * *'),
        on_data_update: Boolean(sched.on_data_update),
        baseline_kind: String(base.kind ?? 'same_weekday_prev_week'),
        direction: (String(rule.direction ?? 'down') as 'down' | 'up' | 'both'),
        ...readThresholds(rule, base, metrics.find(m => m.key === res.metric_key)?.unit),
        consecutive: Number(rule.consecutive ?? 2),
        recover_periods: Number(rule.recover_periods ?? 2),
        event_window_lag_periods: rule.event_window_lag_periods != null ? String(rule.event_window_lag_periods) : '',
        require_verified_trust: Boolean(dc.require_verified_trust),
        investigation_mode: (String(bud.investigation_mode ?? 'ai_assisted') as WatchFormState['investigation_mode']),
        max_queries: Number(bud.max_queries ?? 12),
        max_source_requests: bud.max_source_requests == null ? '' : Number(bud.max_source_requests),
        max_depth: bud.max_depth != null ? Number(bud.max_depth) : 2,
        max_hops: bud.max_hops != null ? Number(bud.max_hops) : 1,
        max_seconds: bud.max_seconds != null ? Number(bud.max_seconds) : 60,
        max_llm_calls: bud.max_llm_calls != null ? Number(bud.max_llm_calls) : 3,
      })
      toast.ok('已将自然语言转换为结构化配置草稿，请核对待确认项后再保存')
    } catch (e) {
      toast.error(e)
    } finally {
      setNlBusy(false)
    }
  }

  const handleSaveWatch = async (saveImmutableVersion: boolean) => {
    if (!form.name.trim() || !form.metric_key.trim()) {
      toast.warn('请填写监控名称并选择目标语义指标')
      return
    }
    if (form.scopeError) {
      toast.warn(form.scopeError)
      return
    }
    if (!editingWatch && Object.keys(form.scope || {}).length === 0 && !form.explicitAllScope) {
      toast.warn('请先选择具体业务对象，或主动勾选「设为全量范围」以防止误建全量监控')
      return
    }
    if (form.monitoringTarget.mode !== 'overall' && form.monitoringTarget.split_by.length === 0) {
      toast.warn('启用逐对象或并行监控时请选择对象拆分维度')
      return
    }
    setSaving(true)
    try {
      const draftCfg = buildDraftConfigFromForm(form)
      if (editingWatch) {
        const patched = await monitoringApi.patchWatch(editingWatch.id, {
          expected_revision: editingWatch.revision,
          name: form.name.trim(),
          description: form.description.trim(),
          draft_config: draftCfg,
        })
        if (saveImmutableVersion) {
          const v = await monitoringApi.createWatchVersion(patched.id, {
            expected_revision: patched.revision,
            config: draftCfg,
            note: '表单编辑更新版本',
          })
          toast.ok(`已保存新不可变版本 v${v.version}（历史版本完整保留）`)
        } else {
          toast.ok('已更新监控草稿')
        }
        setCreateOpen(false)
        await loadList()
        await loadDetail(patched.id)
      } else {
        const created = await monitoringApi.createWatch({
          name: form.name.trim(),
          metric_key: form.metric_key.trim(),
          description: form.description.trim(),
          draft_config: draftCfg,
          from_check_run_id: origin,
        })
        if (saveImmutableVersion) {
          const v = await monitoringApi.createWatchVersion(created.id, {
            expected_revision: created.revision,
            config: draftCfg,
            note: origin
              ? `由检查单 ${origin.slice(0, 10)} 建立并冻结 v1`
              : nlResult
                ? '由自然语言起草并人工核对后保存 v1'
                : '初始配置版本 v1',
          })
          toast.ok(`监控已创建并冻结版本 v${v.version}（仍处于草稿态，可先执行历史回放）`)
        } else {
          toast.ok('监控草稿已创建（未自动启用，未开启外部通知）')
        }
        setFromCheckDraft(null)
        setDraftPreview(null)
        setCreateOpen(false)
        setSelectedWatchId(created.id)
        await loadList()
        await loadDetail(created.id)
      }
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
  ) => {
    setBusyAction(`state:${targetState}`)
    try {
      await monitoringApi.transitionWatchState(w.id, {
        expected_revision: w.revision,
        state: targetState,
        version: explicitVersion ?? w.active_version ?? (w.latest_version || undefined),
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

  const selectedMetricObj = metrics.find((m) => m.key === form.metric_key)

  return (
    <MonitoringLayout
      title="智能监控 · 指标跟踪管理"
      subtitle="版本化配置管理 · 支持自然语言起草、表单配置、历史回放验证、静默观察与版本回退"
      hasDemoData={watches.some((w) => w.name.startsWith('[合成演示]'))}
      onRefresh={() => void loadList()}
      actions={
        <button type="button" className="btn btn-sm btn-primary" onClick={openCreateModal}>
          <Plus size={13} />
          新建指标跟踪
        </button>
      }
    >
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
                onClick={() => setStateFilter(f.k)}
              >
                {f.l}
              </button>
            ))}
          </div>

          <div className="rounded-xl border bg-panel divide-y">
            {loading && !watches.length ? (
              <div className="flex items-center justify-center gap-2 p-8 text-xs text-dim">
                <Spinner size={14} />
                加载监控任务…
              </div>
            ) : watches.length === 0 ? (
              <div className="p-6 text-center text-xs text-dim">
                暂无监控任务，点击右上角「新建指标跟踪」创建。
              </div>
            ) : (
              watches.map((w) => (
                <button
                  key={w.id}
                  type="button"
                  onClick={() => setSelectedWatchId(w.id)}
                  className={clsx(
                    'block w-full px-4 py-3 text-left transition-colors',
                    selectedWatchId === w.id ? 'bg-hover/80' : 'hover:bg-hover/40',
                  )}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-xs font-semibold text-fg">{w.name}</span>
                    <WatchStateBadge state={w.state} />
                  </div>
                  <div className="mt-1 flex flex-wrap items-center gap-2 text-2xs text-dim">
                    <span className="mono">{w.metric_key}</span>
                    <span>v{w.active_version ?? w.latest_version}</span>
                    {w.watermark_period && <span className="tnum">水位 {w.watermark_period}</span>}
                  </div>
                </button>
              ))
            )}
          </div>
        </section>

        {/* Right Detail Inspector */}
        <section className="min-w-0">
          {!detail ? (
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
                          {health.definition_drifted ? '口径已漂移'
                            : health.schedule_coverage?.pending_due_at || health.schedule_coverage?.missing_records
                              ? coverageState[health.schedule_coverage.state]
                              : health.healthy ? '运行健康' : '存在异常'}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-xs text-dim">{detail.description || '未填写说明'}</p>
                    <div className="mt-2 flex flex-wrap items-center gap-3 text-2xs text-faint tnum">
                      <span>指标：<b className="mono text-fg">{detail.metric_key}</b></span>
                      <span>生效版本：v{detail.active_version ?? '未激活'} / 最新 v{detail.latest_version}</span>
                      <span>最新水位：{detail.watermark_period ?? '尚无'}</span>
                      {detail.next_check_at && <span>下次计划：{formatDateTime(detail.next_check_at)}</span>}
                    </div>
                  </div>

                  {/* Lifecycle Actions */}
                  <div className="flex flex-wrap items-center gap-2">
                    {detail.latest_version > 0 && (
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={() => navigate(`/monitoring/watches/${detail.id}/replay`)}
                      >
                        <History size={13} />
                        历史回放验证
                      </button>
                    )}
                    {detail.state !== 'archived' && (
                      <button type="button" className="btn btn-sm" onClick={() => openEditModal(detail)}>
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
                      onChange={(e) => setCheckPeriod(e.target.value)}
                      placeholder={periodLabel((detail.active_version_detail ?? detail.latest_version_detail)?.grain)}
                    />
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={busyAction === 'check'}
                      onClick={() => void handleManualCheck(detail)}
                    >
                      {busyAction === 'check' ? '检查中…' : '立即检查并归因'}
                    </button>
                    <span className="text-2xs text-faint">静默观察状态下不会发送任何外部通知</span>
                  </div>
                )}
              </div>

              {/* Tabs */}
              <div className="flex gap-1 border-b px-5">
                {[
                  { k: 'overview', l: '生效规则与健康状态' },
                  { k: 'versions', l: `不可变版本历史 (${versions.length})` },
                  { k: 'observations', l: `历史观察记录 (${observations.length})` },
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
                    <div className="rounded-lg border bg-elev/40 p-3.5 text-xs">
                      <h3 className="font-semibold text-fg">当前规则与预算快照</h3>
                      <dl className="mt-2.5 grid grid-cols-[96px_minmax(0,1fr)] gap-y-1.5 text-2xs">
                        <dt className="text-faint">作用范围</dt>
                        <dd className="mono break-all text-fg">
                          {JSON.stringify((detail.active_version_detail ?? detail.latest_version_detail)?.scope ?? detail.draft_config?.scope ?? {})}
                        </dd>
                        <dt className="text-faint">基准模型</dt>
                        <dd className="mono break-all text-fg">
                          {JSON.stringify((detail.active_version_detail ?? detail.latest_version_detail)?.baseline ?? detail.draft_config?.baseline ?? {})}
                        </dd>
                        <dt className="text-faint">触发规则</dt>
                        <dd className="mono break-all text-fg">
                          {JSON.stringify((detail.active_version_detail ?? detail.latest_version_detail)?.rule ?? detail.draft_config?.rule ?? {})}
                        </dd>
                        <dt className="text-faint">调查模式与预算</dt>
                        <dd className="mono break-all text-fg">
                          {JSON.stringify((detail.active_version_detail ?? detail.latest_version_detail)?.budget ?? detail.draft_config?.budget ?? {})}
                        </dd>
                        <dt className="text-faint">调度计划</dt>
                        <dd className="mono break-all text-fg">
                          {JSON.stringify((detail.active_version_detail ?? detail.latest_version_detail)?.schedule ?? detail.draft_config?.schedule ?? {})}
                        </dd>
                        <dt className="text-faint">独立核验要求</dt>
                        <dd className="text-fg">
                          {(detail.active_version_detail ?? detail.latest_version_detail)?.require_verified_trust ? '强制要求独立复算可信' : '允许观测级记录'}
                        </dd>
                      </dl>
                    </div>

                    {health && (
                      <div className="rounded-lg border bg-elev/40 p-3.5 text-xs">
                        <h3 className="font-semibold text-fg">监控运行健康指标</h3>
                        <dl className="mt-2.5 grid grid-cols-[120px_1fr] gap-y-1.5 text-2xs tnum">
                          <dt className="text-faint">累计有效观察</dt>
                          <dd className="text-fg">{health.total_observations} 条</dd>
                          <dt className="text-faint">数据质量阻断</dt>
                          <dd className="text-fg">{health.quality_blocked_count} 条</dd>
                          <dt className="text-faint">尚在跟踪的异常</dt>
                          <dd className="text-fg">{health.open_incident_count} 条</dd>
                          <dt className="text-faint">待闭环事项</dt>
                          <dd className="text-fg">{health.followup_count} 条，其中待复核 {health.pending_review_count} 条</dd>
                          <dt className="text-faint">口径指纹漂移</dt>
                          <dd className={health.definition_drifted ? 'text-[var(--err)] font-medium' : 'text-[var(--ok)]'}>
                            {health.definition_drifted ? '已漂移（须重新核准版本）' : '一致（无漂移）'}
                          </dd>
                          <dt className="text-faint">判定分布</dt>
                          <dd className="mono text-dim">{JSON.stringify(health.by_gate_status)}</dd>
                          <dt className="text-faint">可信度分布</dt>
                          <dd className="mono text-dim">{JSON.stringify(health.by_trust_level)}</dd>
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
                    {versions.length === 0 ? (
                      <div className="py-8 text-center text-xs text-faint">尚未冻结任何不可变版本</div>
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
                              口径指纹 {v.definition_hash.slice(0, 12)} · 规则 {JSON.stringify(v.rule)}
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
                    {observations.length === 0 ? (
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

      {/* Create / Edit Watch Modal with NL + Form Tabs */}
      <Modal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title={editingWatch ? `编辑监控配置 · ${editingWatch.name}` : '新建指标持续跟踪任务'}
        width={720}
        footer={
          <>
            <button type="button" className="btn btn-sm" onClick={() => setCreateOpen(false)}>
              取消
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={saving}
              onClick={() => void handleSaveWatch(false)}
            >
              仅存草稿
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={saving}
              onClick={() => void handleSaveWatch(true)}
            >
              <Save size={13} />
              {saving ? '保存中…' : '保存不可变版本（准备回放）'}
            </button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          {!editingWatch && (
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
                结构化表单配置
              </button>
            </div>
          )}

          {createTab === 'nl' && !editingWatch && (
            <div className="flex flex-col gap-3 rounded-lg border bg-elev/50 p-3.5">
              <label className="text-xs font-medium text-fg">
                描述您的业务监控需求（AI 将转换为结构化草稿，不会自动启用监控或开启通知）：
              </label>
              <textarea
                className="field min-h-20 text-xs"
                value={nlPrompt}
                onChange={(e) => setNlPrompt(e.target.value)}
                placeholder={selectedMetricObj ? watchExample(selectedMetricObj) : '说明检查周期、指标、业务范围和触发条件，可从下方模板开始。'}
              />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap gap-1.5">
                  {metrics.slice(0, 2).map((m) => {
                    const ex = watchExample(m)
                    return (
                      <button
                        key={m.key}
                        type="button"
                        className="rounded-full border bg-panel px-2.5 py-1 text-[11px] text-dim hover:border-[var(--accent)] hover:text-fg"
                        onClick={() => setNlPrompt(ex)}
                      >
                        快速模板：{m.name}
                      </button>
                    )
                  })}
                </div>
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={nlBusy}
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
                      已生成配置草稿（下方表单已自动填充，可随时修改）
                    </span>
                    <button
                      type="button"
                      className="text-2xs font-medium text-accent hover:underline"
                      onClick={() => setCreateTab('form')}
                    >
                      切到表单精细调整 →
                    </button>
                  </div>
                  {nlResult.ambiguities.length > 0 && (
                    <div
                      className="rounded-md border px-3 py-2 text-2xs"
                      style={{
                        background: 'color-mix(in srgb, var(--warn) 10%, transparent)',
                        borderColor: 'color-mix(in srgb, var(--warn) 30%, var(--border))',
                      }}
                    >
                      <div className="font-semibold text-[var(--warn)]">检测到 {nlResult.ambiguities.length} 项待确认事项：</div>
                      <ul className="mt-1 list-disc pl-4 space-y-1 text-fg">
                        {nlResult.ambiguities.map((a, idx) => (
                          <li key={idx}>
                            <span className="mono text-dim">[{a.field}]</span> {a.question}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  <p className="text-2xs text-faint">{nlResult.safety_notice}</p>
                </div>
              )}
            </div>
          )}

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

          {/* Structured Form (always visible in form tab or right below NL result!) */}
          {(createTab === 'form' || nlResult) && (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">监控任务名称 *</label>
                <input
                  className="field"
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="请输入业务监控名称"
                />
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">
                  受管语义指标 *{selectedMetricObj ? ` · 单位 ${selectedMetricObj.unit || '无'} · ${form.grain === 'month' ? '按月' : form.grain === 'week' ? '按周' : '按日'}` : ''}
                </label>
                <select
                  className="field"
                  aria-label="监控指标"
                  value={form.metric_key}
                  onChange={(e) => {
                    setFromCheckDraft(null)
                    setNlResult(null)
                    const defaults = defaultsFor(metrics.find(m => m.key === e.target.value))
                    setForm({
                      ...defaults, name: form.name, description: form.description,
                      cron: form.cron === scheduleFor(form.grain) ? defaults.cron : form.cron,
                      timezone: form.timezone, on_data_update: form.on_data_update,
                    })
                  }}
                >
                  <option value="">请选择指标…</option>
                  {metrics.map((m) => (
                    <option key={m.key} value={m.key}>
                      {m.name} ({m.key})
                    </option>
                  ))}
                </select>
              </div>
              <div className="sm:col-span-2">
                <BusinessScopePicker
                  metricKey={form.metric_key}
                  scope={form.scope}
                  explicitAllScope={form.explicitAllScope}
                  monitoringTarget={form.monitoringTarget}
                  allowAdvancedJson={true}
                  onChange={({ scope, explicitAllScope, monitoringTarget, scopeError }) =>
                    setForm((prev) => ({
                      ...prev,
                      scope,
                      explicitAllScope,
                      monitoringTarget,
                      scopeError,
                    }))
                  }
                />
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">对比基准模型</label>
                <select
                  className="field"
                  aria-label="对比基准模型"
                  value={form.baseline_kind}
                  onChange={(e) => setForm({ ...form, baseline_kind: e.target.value })}
                >
                  {BASELINE_OPTIONS.filter(o =>
                    form.grain === 'day' || !o.value.startsWith('same_weekday') || o.value === form.baseline_kind,
                  ).map((o) => (
                    <option key={o.value} value={o.value === 'period_over_period' && form.baseline_kind === 'previous_period' ? 'previous_period' : o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">调度 Cron（{form.timezone}）</label>
                <input
                  className="field mono"
                  aria-label="调度 Cron"
                  value={form.cron}
                  onChange={(e) => setForm({ ...form, cron: e.target.value })}
                />
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">异常方向与变化单位</label>
                <div className="flex gap-2">
                  <select
                    className="field flex-1"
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
                </div>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="mb-1 block text-2xs font-medium text-dim">异常阈值</label>
                  <input
                    type="number"
                    step="0.1"
                    className="field tnum"
                    value={form.threshold}
                    onChange={(e) => setForm({ ...form, threshold: Number(e.target.value) })}
                  />
                </div>
                <div>
                  <label className="mb-1 block text-2xs font-medium text-dim">连续期数</label>
                  <input
                    type="number"
                    min={1}
                    max={30}
                    className="field tnum"
                    value={form.consecutive}
                    onChange={(e) => setForm({ ...form, consecutive: Number(e.target.value) })}
                  />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="mb-1 block text-2xs font-medium text-dim">恢复阈值</label>
                  <input
                    type="number"
                    step="0.1"
                    className="field tnum"
                    value={form.recover_threshold}
                    onChange={(e) => setForm({ ...form, recover_threshold: Number(e.target.value) })}
                  />
                </div>
                <div>
                  <label className="mb-1 block text-2xs font-medium text-dim">持续恢复期数</label>
                  <input
                    type="number"
                    min={1}
                    max={30}
                    className="field tnum"
                    value={form.recover_periods}
                    onChange={(e) => setForm({ ...form, recover_periods: Number(e.target.value) })}
                  />
                </div>
              </div>
              <div>
                <label className="mb-1 block text-2xs font-medium text-dim">AI 自主调查模式</label>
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
                  <input type="number" min={1} className="field tnum" value={form.max_queries} onChange={(e) => setForm({ ...form, max_queries: Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">最大调查深度</label>
                  <input type="number" min={0} className="field tnum" value={form.max_depth} onChange={(e) => setForm({ ...form, max_depth: Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">最多跨对象层数</label>
                  <input type="number" min={0} max={3} className="field tnum" value={form.max_hops} onChange={(e) => setForm({ ...form, max_hops: Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">诊断时限（秒）</label>
                  <input type="number" min={5} max={300} className="field tnum" value={form.max_seconds} onChange={(e) => setForm({ ...form, max_seconds: Number(e.target.value) })} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">模型调用上限</label>
                  <input type="number" min={0} className="field tnum" value={form.max_llm_calls} onChange={(e) => setForm({ ...form, max_llm_calls: Number(e.target.value) })} />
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
                  <label className="inline-flex items-center gap-2 text-xs text-fg">
                    <input
                      type="checkbox"
                      checked={form.on_data_update}
                      onChange={(e) => setForm({ ...form, on_data_update: e.target.checked })}
                    />
                    数据更新/补传事件自动触发检查
                  </label>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  data-testid="preview-watch-draft-btn"
                  disabled={previewBusy}
                  onClick={() => void handlePreviewDraft()}
                >
                  {previewBusy ? '预览中…' : '预览受影响对象与触发计划'}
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
                    <span className="text-faint">外部通知默认关闭（静默观察）</span>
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
                        命中对象数：<b className="tnum">{draftPreview.target_preview.object_count}</b>（模式 {draftPreview.target_preview.mode}）
                      </div>
                      <div>
                        单次预计检查：<b className="tnum">{draftPreview.target_preview.estimated_checks_per_run}</b> 项
                      </div>
                      <div>
                        下次预计触发：<span className="mono">{draftPreview.next_check_at_preview ? formatDateTime(draftPreview.next_check_at_preview) : '按事件/手动触发'}</span>
                      </div>
                    </div>
                  )}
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
        </div>
      </Modal>
    </MonitoringLayout>
  )
}
