/**
 * 企业决策智能产品工作台（/decisions 与 /decisions/:decisionId）。
 *
 * 产品化核心特性：
 * - 统一采用 AgentLab 标准 PageHeader + Tabs（URL ?tab= 同步）+ 顶部高管 KPI 统计条；
 * - 所有耗时评估（evaluate）、历史策略回放（replay）与事件触发（trigger_fire）均以服务端后台解耦作业运行，
 *   页面刷新或切走后自动重连进度，不再因断连中止求解；
 * - 全面消除默认裸 JSON 输入：按求解方法声明的 fact_schema / policy_schema / ui_schema 动态渲染带单位的
 *   业务表单（保留可折叠「开发者 JSON」模式）、结构化 Stage 7 实际结果回填表单与可视化触发条件构建器；
 * - 支持普通审批人（user 角色）通过待办直链打开单笔决策审批与证据视图。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  CheckCircle2,
  Code2,
  Database,
  ExternalLink,
  Layers,
  MessageSquare,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Scale,
  Search,
  Send,
  Sparkles,
  Square,
  Trash2,
  UserCheck,
} from 'lucide-react'
import clsx from 'clsx'
import { api } from '../api/client'
import type {
  AutonomyLevel,
  DecisionStatus,
  HarnessCalibrationProposal,
  HarnessCounterfactualFix,
  HarnessDecisionBlueprint,
  HarnessDecisionDraftResult,
  HarnessDecisionEditableFact,
  HarnessDecisionEditableOption,
  HarnessDecisionEditablePolicy,
  HarnessDecisionExecutionResult,
  HarnessDecisionFactField,
  HarnessDecisionJob,
  HarnessDecisionLogRecord,
  HarnessDecisionMethod,
  HarnessDecisionOutput,
  HarnessDecisionReservation,
  HarnessDecisionTrigger,
  HarnessDecisionTurnContext,
  HarnessPolicyReplayReport,
  OverrideReasonCode,
} from '../api/harness'
import { EmptyState, ErrorState, PageHeader, Skeleton, Spinner, Tabs, confirmDialog, toast } from '../components/ui'
import { formatDateTime, formatRelative } from '../lib/format'
import { atLeast, useAuth } from '../store/auth'
import { useBackgroundTasks } from '../store/backgroundTasks'
import { useOnReconnect } from '../store/catalog'
import {
  DECISION_STATUS_META,
  DecisionStageStepper,
  EXECUTION_STATE_META,
  OVERRIDE_REASONS,
  formatDecisionMetric,
  formatTtlCountdown,
  resolveMetricSpecs,
} from '../decision/DecisionPrimitives'
import { DecisionDraftCard } from '../decision/DecisionDraftCard'
import { DecisionFramingCard } from '../decision/DecisionFramingCard'
import { DecisionSurface, type DecisionRoleProfile, type DecisionSurfaceMode } from '../decision/DecisionSurface'

type PageTab = 'workbench' | 'approval' | 'audit' | 'ops'
type LogFilter = 'all' | 'pending' | 'recommended' | 'needs_input' | 'refused' | 'needs_outcome' | 'drifted'
type EntryMode = 'problem' | 'data' | 'template'

const MC_TRIAL_OPTIONS = [
  { value: 1000, label: '1,000 次（快速）' },
  { value: 10000, label: '10,000 次（标准）' },
  { value: 100000, label: '100,000 次（十万级深度）' },
  { value: 250000, label: '250,000 次（二十五万级极限）' },
]

const PROBLEM_EXAMPLES = [
  { label: '园区/门店客流提升', text: '近期周末日均客流较上周有所回落，应该投入预算做主题快闪活动、小范围夜间延时试点，还是维持常规运营？' },
  { label: 'SaaS 续费定价折扣', text: 'SaaS 续费季我们要不要给年付客户打 85 折换现金流，还是采取分层优惠或微幅提价？' },
  { label: '营销预算 100 万分配', text: 'Q4 营销预算 100 万，应该如何在核心搜索增长、老客复购运营与新渠道探索三个方向进行预算分配？' },
  { label: '客服/算力扩容与 SLA', text: '大促旺季工单峰值翻倍，要不要一步到位扩招固定人力，还是采用核心扩容叠加弹性外包降低 SLA 违约风险？' },
]

interface ScenarioPreset {
  id: string
  label: string
  hint: string
  method_id: string
  decision_domain: string
  autonomy_level?: AutonomyLevel
  trigger_event: string
  facts: Record<string, unknown>
  policy_overrides?: Record<string, unknown>
  shadow?: boolean
}

const SCENARIO_PRESETS: ScenarioPreset[] = [
  {
    id: 'universal-alloc-100w',
    label: '跨行业预算分配（100 万多方向）',
    hint: '基于边际收益递减曲线求取多渠道/多团队最优配置、风险平价与等权基线',
    method_id: 'universal-resource-allocation@1.0.0',
    decision_domain: 'general.resource_allocation',
    autonomy_level: 'L2',
    trigger_event: 'Q4 增长与运营预算 100 万元在三大业务方向的最优分配权衡',
    facts: {
      total_budget_cny: 1000000,
      bucket_a_name: '核心搜索与内容增长',
      bucket_a_roi: 3.2,
      bucket_b_name: '老客留存与复购运营',
      bucket_b_roi: 2.6,
      bucket_c_name: '新渠道探索与孵化',
      bucket_c_roi: 2.1,
    },
  },
  {
    id: 'universal-general-roi',
    label: '通用增长项目投入（跨行业情景）',
    hint: '对比全面投入、分阶段灰度验证与维持现状基线，支持十万级需求与成本波动仿真',
    method_id: 'universal-scenario-decision@1.0.0',
    decision_domain: 'general.scenario_decision',
    autonomy_level: 'L2',
    trigger_event: '评估新业务增长专项 18 万投入在全面推进与分阶段灰度之间的净价值与风险权衡',
    facts: {
      base_revenue: 2000000,
      base_cost: 1350000,
      investment_cny: 180000,
      expected_uplift_pct: 0.16,
      churn_risk_pct: 0.03,
      cost_delta_pct: 0.04,
    },
  },
  {
    id: 'sales-promo-tier',
    label: '渠道促销梯度与动态定价',
    hint: '受促销预算与净贡献毛利率红线约束，对比大促冲量与分层阶梯促销',
    method_id: 'sales-promo-pricing@1.0.0',
    decision_domain: 'commercial.channel_promotion',
    autonomy_level: 'L2',
    trigger_event: '双节渠道促销定价：对比全渠道 78 折冲量与核心渠道 92 折阶梯促销',
    facts: {
      base_price_cny: 500,
      unit_cost_cny: 250,
      baseline_volume: 1200,
      available_stock_qty: 1800,
      promo_budget_cny: 100000,
    },
  },
  {
    id: 'mfg-spec-ok',
    label: '制造业急单（标准推荐）',
    hint: '500 套急单目标价 420 元，推荐分批提价方案 OPT-2 并给出 OPT-1 最小修复值',
    method_id: 'mfg-order-quote-gate@1.0.0',
    decision_domain: 'manufacturing.order_acceptance',
    autonomy_level: 'L2',
    trigger_event: '大客户请求在 7 天内紧急加单 500 套 A 型组件，目标单价 420 元',
    facts: {
      order_qty: 500,
      target_unit_price: 420,
      unit_bom_cost: 300,
      line_available_hours: 42,
      hours_per_unit: 0.12,
      material_safety_stock: 300,
    },
  },
  {
    id: 'mfg-missing',
    label: '缺数拒猜演示（NEEDS_INPUT）',
    hint: '缺少安全库存与产线可用工时，演示待补齐关键数据表单',
    method_id: 'mfg-order-quote-gate@1.0.0',
    decision_domain: 'manufacturing.order_acceptance',
    autonomy_level: 'L2',
    trigger_event: '客户发起紧急询价但实时工时与安全库存尚未回传',
    facts: {
      order_qty: 500,
      target_unit_price: 420,
      unit_bom_cost: 300,
      hours_per_unit: 0.12,
    },
  },
  {
    id: 'inv-l3',
    label: '呆滞料处置（L3 护栏）',
    hint: '验证 L3 护栏内自动执行或超减值红线自动升级人工审批',
    method_id: 'inv-slow-moving-disposal@1.0.0',
    decision_domain: 'inventory.slow_moving_disposal',
    autonomy_level: 'L3',
    trigger_event: '季度库龄巡检发现 400 件超过 180 天呆滞物料需分级处置',
    facts: {
      sku: 'SKU-M104',
      stock_qty: 400,
      unit_book_cost: 120,
      salvage_unit_price: 68,
      internal_substitute_qty: 160,
    },
  },
  {
    id: 'proc-alloc-lp',
    label: '采购份额分配（LP 护栏最优）',
    hint: '单源断供上限 70% 与现金缓冲天数约束下，求取双源采购最低总成本份额',
    method_id: 'proc-supplier-allocation@1.0.0',
    decision_domain: 'procurement.supplier_allocation',
    autonomy_level: 'L2',
    trigger_event: 'Q4 核心组件采购 2000 件，需在 A/B 两家供货商间均衡分配份额与账期',
    facts: {
      demand_qty: 2000,
      partner_a_unit_cost: 115,
      partner_b_unit_cost: 124,
      partner_a_payment_days: 30,
      partner_b_payment_days: 60,
      cash_reserve_cny: 1000000,
    },
  },
]

const RESERVATION_STATUS_LABEL: Record<string, { label: string; color: string; bg: string }> = {
  active: { label: '活跃预占', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
  committed: { label: '已落账执行', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  released: { label: '已释放', color: 'var(--text-faint)', bg: 'var(--st-idle-soft)' },
  expired: { label: '已过期', color: 'var(--text-faint)', bg: 'var(--st-idle-soft)' },
}

function defaultFactValuesFor(method: HarnessDecisionMethod | null): Record<string, string> {
  const out: Record<string, string> = {}
  if (!method) return out
  if (method.fact_schema && method.fact_schema.length > 0) {
    for (const f of method.fact_schema) {
      if (f.default !== undefined && f.default !== null) out[f.key] = String(f.default)
      else out[f.key] = ''
    }
    return out
  }
  const sample = method.golden_cases?.[0]?.facts ?? {}
  for (const k of method.required_facts ?? []) {
    out[k] = sample[k] !== undefined ? String(sample[k]) : ''
  }
  return out
}

function factsMapToPayload(
  values: Record<string, string>,
  schema: HarnessDecisionFactField[],
): Record<string, unknown> {
  const byKey = new Map(schema.map((f) => [f.key, f]))
  const out: Record<string, unknown> = {}
  for (const [k, raw] of Object.entries(values)) {
    const trimmed = raw.trim()
    if (trimmed === '') continue
    const field = byKey.get(k)
    if (field?.type === 'string') {
      out[k] = trimmed
    } else if (field?.type === 'integer') {
      const n = Number(trimmed)
      out[k] = Number.isFinite(n) ? Math.round(n) : trimmed
    } else {
      const n = Number(trimmed)
      out[k] = Number.isFinite(n) ? n : trimmed
    }
  }
  return out
}

export function DecisionsPage() {
  const { decisionId: routeDecisionId } = useParams<{ decisionId?: string }>()
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const me = useAuth((s) => s.me)
  const isBuilder = atLeast(me, 'builder')
  const upsertBgJob = useBackgroundTasks((s) => s.upsertDecisionJob)
  const refreshBgTasks = useBackgroundTasks((s) => s.refresh)

  const tabParam = searchParams.get('tab') as PageTab | null
  const tab: PageTab = !isBuilder
    ? 'approval'
    : tabParam && ['workbench', 'approval', 'audit', 'ops'].includes(tabParam)
      ? tabParam
      : 'workbench'

  const setTab = useCallback(
    (next: PageTab) => {
      if (!isBuilder) return
      const params = new URLSearchParams(searchParams)
      if (next === 'workbench') params.delete('tab')
      else params.set('tab', next)
      setSearchParams(params, { replace: true })
      if (next === 'workbench') setSurfaceMode('workbench')
      if (next === 'approval') setSurfaceMode('approval')
      if (next === 'audit') setSurfaceMode('audit')
    },
    [isBuilder, searchParams, setSearchParams],
  )

  const [surfaceMode, setSurfaceMode] = useState<DecisionSurfaceMode>(() => {
    if (!isBuilder) return 'approval'
    if (tab === 'approval') return 'approval'
    if (tab === 'audit') return 'audit'
    return 'workbench'
  })
  const [roleProfile, setRoleProfile] = useState<DecisionRoleProfile>(isBuilder ? 'planner' : 'sales_vp')

  // 方法清单
  const [methods, setMethods] = useState<HarnessDecisionMethod[]>([])
  const [methodsLoading, setMethodsLoading] = useState(true)
  const [methodsErr, setMethodsErr] = useState<unknown>(null)

  // Workbench 入口模式（问题驱动 / 数据驱动 / 模板表单）与十万级仿真配置
  const modeParam = searchParams.get('mode') as EntryMode | null
  const turnIdParam = searchParams.get('turnId')?.trim() || ''
  const metricParam = searchParams.get('metric')?.trim() || ''
  const [entryMode, setEntryMode] = useState<EntryMode>(() => {
    if (modeParam === 'data' || turnIdParam) return 'data'
    if (modeParam === 'template') return 'template'
    return 'problem'
  })
  const [problemPrompt, setProblemPrompt] = useState(
    () => searchParams.get('trigger')?.trim() || '',
  )
  const [mcTrials, setMcTrials] = useState<number>(100000)
  const [draftBusy, setDraftBusy] = useState(false)
  const [pendingFraming, setPendingFraming] = useState<HarnessDecisionDraftResult | null>(null)
  const [pendingDraft, setPendingDraft] = useState<HarnessDecisionDraftResult | null>(null)
  const [draftAssumptionsAttested, setDraftAssumptionsAttested] = useState(false)
  const [draftAllowNegativeRoi, setDraftAllowNegativeRoi] = useState(false)
  const [busySolidify, setBusySolidify] = useState(false)
  const [blueprints, setBlueprints] = useState<HarnessDecisionBlueprint[]>([])
  const [draftEditableFacts, setDraftEditableFacts] = useState<HarnessDecisionEditableFact[]>([])
  const [draftEditablePolicy, setDraftEditablePolicy] = useState<HarnessDecisionEditablePolicy[]>([])
  const [draftEditableOptions, setDraftEditableOptions] = useState<HarnessDecisionEditableOption[]>([])
  const [draftModifiedFactKeys, setDraftModifiedFactKeys] = useState<string[]>([])
  const [turnContext, setTurnContext] = useState<HarnessDecisionTurnContext | null>(null)
  const [metricSearch, setMetricSearch] = useState('')
  const [draftSummary, setDraftSummary] = useState<{
    archetypeLabel: string
    notes: string[]
    customRequest: Record<string, unknown> | null
    discoveredMetrics: Array<{ key: string; name: string; unit?: string }>
    discoveredEntities: Array<{ key: string; label: string; constraint_count: number; action_count: number }>
  } | null>(null)
  const [groundCatalog, setGroundCatalog] = useState<{
    metrics: Array<{
      key: string
      name: string
      unit?: string
      description?: string
      source_id: string
      uri: string
      decision_role?: 'outcome_kpi' | 'control_lever' | 'observability'
      decision_role_label?: string
      actionable?: boolean
      dimension?: string
    }>
    entities: Array<{ key: string; label: string; description?: string; constraint_count: number; action_count: number; uri: string }>
    datasources: Array<{ id: string; name: string; kind: string; description?: string; tables: Array<{ name: string; has_catalog: boolean; columns: string[] }> }>
    caliber_workflows: Array<{ workflow_id: string; name: string; published_version: number; uri: string }>
  }>({ metrics: [], entities: [], datasources: [], caliber_workflows: [] })
  const [dataPickMetrics, setDataPickMetrics] = useState<string[]>([])
  const [dataPickEntities, setDataPickEntities] = useState<string[]>([])
  const [dataPickDs, setDataPickDs] = useState('')
  const [dataPickTable, setDataPickTable] = useState('')
  const [bindMetricKey, setBindMetricKey] = useState('')
  const [bindFactTarget, setBindFactTarget] = useState('')
  const [bindEntityKey, setBindEntityKey] = useState('')
  const [bindCaliberId, setBindCaliberId] = useState('')
  const [lastCatalogDiags, setLastCatalogDiags] = useState<Array<{ severity: string; code: string; message: string }>>([])

  // Workbench 结构化表单状态（默认隐藏裸 JSON，提供开发者模式切换）
  const [selectedMethodId, setSelectedMethodId] = useState('universal-resource-allocation@1.0.0')
  const [triggerEvent, setTriggerEvent] = useState(
    () => searchParams.get('trigger')?.trim() || SCENARIO_PRESETS[0].trigger_event,
  )
  const [autonomyOverride, setAutonomyOverride] = useState<AutonomyLevel | ''>('L2')
  const [factValues, setFactValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(SCENARIO_PRESETS[0].facts).map(([k, v]) => [k, String(v)])),
  )
  const [policyValues, setPolicyValues] = useState<Record<string, string>>({})
  const [devJsonMode, setDevJsonMode] = useState(false)
  const [factsJson, setFactsJson] = useState(JSON.stringify(SCENARIO_PRESETS[0].facts, null, 2))
  const [policyJson, setPolicyJson] = useState('{}')
  const [exploreSpace, setExploreSpace] = useState(false)
  const [shadowMode, setShadowMode] = useState(false)
  const [contextRefsText, setContextRefsText] = useState('')
  const [groundingBusy, setGroundingBusy] = useState(false)

  // 后台解耦作业（evaluate / replay / trigger_fire）与断连重连
  const [activeEvalJob, setActiveEvalJob] = useState<HarnessDecisionJob | null>(null)
  const [activeReplayJob, setActiveReplayJob] = useState<HarnessDecisionJob | null>(null)
  const [output, setOutput] = useState<HarnessDecisionOutput | null>(null)
  const [baselineOutput, setBaselineOutput] = useState<HarnessDecisionOutput | null>(null)
  const [currentTriggerTitle, setCurrentTriggerTitle] = useState<string>(SCENARIO_PRESETS[0].trigger_event)
  const [persistedDecisionId, setPersistedDecisionId] = useState<string | null>(null)
  const [isSimulatedPreview, setIsSimulatedPreview] = useState(false)
  const [simOverrides, setSimOverrides] = useState<{
    assumptions_override?: Record<string, number>
    policy_overrides?: Record<string, number>
  } | null>(null)
  const [execResult, setExecResult] = useState<HarnessDecisionExecutionResult | null>(null)
  const [busySimulate, setBusySimulate] = useState(false)
  const [busyExecute, setBusyExecute] = useState(false)
  const [busySaveSim, setBusySaveSim] = useState(false)
  const evalStreamDetachRef = useRef<(() => void) | null>(null)
  const replayStreamDetachRef = useRef<(() => void) | null>(null)
  const fireStreamDetachRef = useRef<(() => void) | null>(null)

  // 台账 / 搜索筛选 / 校准 / 回放 / 占坑 / 触发器
  const [logs, setLogs] = useState<HarnessDecisionLogRecord[]>([])
  const [logsLoading, setLogsLoading] = useState(true)
  const [logSearch, setLogSearch] = useState('')
  const [logFilter, setLogFilter] = useState<LogFilter>('all')
  const [activeLog, setActiveLog] = useState<HarnessDecisionLogRecord | null>(null)
  const [calibration, setCalibration] = useState<{
    total_decisions?: number
    total_executed?: number
    total_overridden?: number
    override_rate?: number
    total_drifted?: number
    proposals: HarnessCalibrationProposal[]
    override_breakdown?: Record<string, number>
    analyzed_decisions?: number
  } | null>(null)

  // Stage 7 结构化实际结果回填表单
  const [outcomeFields, setOutcomeFields] = useState<Record<string, string>>({})
  const [outcomeNote, setOutcomeNote] = useState('')
  const [outcomeBusy, setOutcomeBusy] = useState(false)

  // 策略回放沙箱（按当前方法动态生成策略项）与版本化策略发布
  const [replayPolicyInputs, setReplayPolicyInputs] = useState<Record<string, string>>({ min_margin: '20' })
  const [replayReport, setReplayReport] = useState<HarnessPolicyReplayReport | null>(null)
  const [policyVersions, setPolicyVersions] = useState<
    Array<{
      policy_version: string
      method_id: string
      policy_overrides: Record<string, unknown>
      published_by: string
      published_at: string
      note?: string
      active: boolean
    }>
  >([])
  const [publishingPolicy, setPublishingPolicy] = useState(false)

  // 占坑与可视化触发器
  const [reservations, setReservations] = useState<HarnessDecisionReservation[]>([])
  const [showAllReservations, setShowAllReservations] = useState(false)
  const [triggers, setTriggers] = useState<HarnessDecisionTrigger[]>([])
  const [opsLoading, setOpsLoading] = useState(false)
  const [trgName, setTrgName] = useState('业务指标异动自动推演')
  const [trgEventType, setTrgEventType] = useState('metric.anomaly_detected')
  const [trgCondField, setTrgCondField] = useState('baseline_metric')
  const [trgCondOp, setTrgCondOp] = useState('>=')
  const [trgCondVal, setTrgCondVal] = useState('1000')
  const [trgRawCondMode, setTrgRawCondMode] = useState(false)
  const [trgRawCond, setTrgRawCond] = useState('baseline_metric >= 1000')
  const [trgMethodId, setTrgMethodId] = useState('universal-scenario-decision@1.0.0')
  const [trgCooldown, setTrgCooldown] = useState('60')
  const [trgShadow, setTrgShadow] = useState(true)
  const [trgBusy, setTrgBusy] = useState(false)
  const [fireBusy, setFireBusy] = useState(false)
  const [fireResult, setFireResult] = useState<{
    event_type: string
    matched_count: number
    triggered: Array<{ trigger_id: string; trigger_name: string; decision_id?: string; status?: string }>
    skipped: Array<{ trigger_id: string; trigger_name: string; reason?: string }>
  } | null>(null)

  const selectedMethod = useMemo(
    () => methods.find((m) => m.method_id === selectedMethodId) ?? methods[0] ?? null,
    [methods, selectedMethodId],
  )
  const methodById = useMemo(() => new Map(methods.map((m) => [m.method_id, m])), [methods])
  const activeOutputMethod = useMemo(() => {
    const mid = output?.method_used?.method_id
    return (mid ? methodById.get(mid) : null) ?? selectedMethod
  }, [output?.method_used?.method_id, methodById, selectedMethod])

  const loadMethods = useCallback(async () => {
    setMethodsLoading(true)
    setMethodsErr(null)
    try {
      const res = await api.harness.listDecisionMethods()
      setMethods(res.methods ?? [])
      if (res.methods?.length && !res.methods.some((m) => m.method_id === selectedMethodId)) {
        setSelectedMethodId(res.methods[0].method_id)
      }
    } catch (e) {
      setMethodsErr(e)
    } finally {
      setMethodsLoading(false)
    }
  }, [selectedMethodId])

  const loadLogsAndCalibration = useCallback(async () => {
    setLogsLoading(true)
    try {
      const [logRes, calRes] = await Promise.all([
        api.harness.listDecisionLogs(80),
        api.harness.getDecisionCalibration(),
      ])
      setLogs(logRes.logs ?? [])
      setCalibration(calRes)
      void api.harness.listDecisionPolicies().then((p) => setPolicyVersions(p.policies ?? []), () => {})
    } catch (e) {
      toast.error(e)
    } finally {
      setLogsLoading(false)
    }
  }, [])

  const loadOps = useCallback(async (allRes = showAllReservations) => {
    setOpsLoading(true)
    try {
      const [rRes, tRes] = await Promise.all([
        api.harness.listDecisionReservations(!allRes),
        api.harness.listDecisionTriggers(),
      ])
      setReservations(rRes.reservations ?? [])
      setTriggers(tRes.triggers ?? [])
    } catch (e) {
      toast.error(e)
    } finally {
      setOpsLoading(false)
    }
  }, [showAllReservations])

  // 订阅单个后台评估作业（注意：卸载组件仅断开监听，绝不取消后端作业）
  const attachEvalJobStream = useCallback(
    (job: HarnessDecisionJob) => {
      evalStreamDetachRef.current?.()
      setActiveEvalJob(job)
      upsertBgJob(job)

      const finishWithJob = (finalJob: HarnessDecisionJob) => {
        setActiveEvalJob(finalJob)
        upsertBgJob(finalJob)
        if (finalJob.status === 'succeeded' && finalJob.result) {
          const out = finalJob.result as unknown as HarnessDecisionOutput
          setOutput(out)
          setBaselineOutput(out)
          setPersistedDecisionId(out.decision_id)
          setIsSimulatedPreview(false)
          setSimOverrides(null)
          setCurrentTriggerTitle(finalJob.title)
          void loadLogsAndCalibration()
          if (out.decision_id && routeDecisionId !== out.decision_id) {
            navigate(`/decisions/${encodeURIComponent(out.decision_id)}`, { replace: true })
          }
          toast.ok(`后台决策评估完成：${DECISION_STATUS_META[out.status]?.label ?? out.status}`)
        } else if (finalJob.status === 'failed') {
          toast.error(finalJob.error || '后台决策评估失败')
        } else if (finalJob.status === 'cancelled') {
          toast.info('已取消后台决策评估')
        }
      }

      if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(finalJobStatus(job))) {
        finishWithJob(job)
        return
      }

      evalStreamDetachRef.current = api.harness.streamDecisionJobEvents(
        job.job_id,
        0,
        (ev) => {
          const inner = (ev.data.data && typeof ev.data.data === 'object' ? ev.data.data : ev.data) as Record<string, unknown>
          if (inner.job && typeof inner.job === 'object') {
            const nextJob = inner.job as unknown as HarnessDecisionJob
            setActiveEvalJob(nextJob)
            upsertBgJob(nextJob)
          }
        },
        (end) => {
          if (end.aborted) return
          if (end.job && ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(end.job.status)) {
            finishWithJob(end.job)
            return
          }
          // SSE 异常断连时自动回退轮询直至终态
          let alive = true
          const prevDetach = evalStreamDetachRef.current
          evalStreamDetachRef.current = () => {
            alive = false
            prevDetach?.()
          }
          void (async () => {
            while (alive) {
              try {
                const cur = await api.harness.getDecisionJob(job.job_id)
                if (!alive) return
                setActiveEvalJob(cur)
                upsertBgJob(cur)
                if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(cur.status)) {
                  finishWithJob(cur)
                  return
                }
              } catch {
                /* 忽略短暂波动 */
              }
              if (!alive) return
              await new Promise((r) => window.setTimeout(r, 1500))
            }
          })()
        },
      )
    },
    [loadLogsAndCalibration, navigate, routeDecisionId, upsertBgJob],
  )

  const attachReplayJobStream = useCallback(
    (job: HarnessDecisionJob) => {
      replayStreamDetachRef.current?.()
      setActiveReplayJob(job)
      upsertBgJob(job)

      const finishReplay = (finalJob: HarnessDecisionJob) => {
        setActiveReplayJob(finalJob)
        upsertBgJob(finalJob)
        if (finalJob.status === 'succeeded' && finalJob.result) {
          const rep = finalJob.result as unknown as HarnessPolicyReplayReport
          setReplayReport(rep)
          toast.ok(`后台策略回放完成：共复算 ${rep.cases_evaluated} 笔，翻转 ${rep.cases_changed} 笔`)
        } else if (finalJob.status === 'failed') {
          toast.error(finalJob.error || '策略回放失败')
        }
      }

      if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(finalJobStatus(job))) {
        finishReplay(job)
        return
      }

      replayStreamDetachRef.current = api.harness.streamDecisionJobEvents(
        job.job_id,
        0,
        (ev) => {
          const inner = (ev.data.data && typeof ev.data.data === 'object' ? ev.data.data : ev.data) as Record<string, unknown>
          if (inner.job && typeof inner.job === 'object') {
            const nextJob = inner.job as unknown as HarnessDecisionJob
            setActiveReplayJob(nextJob)
            upsertBgJob(nextJob)
          }
        },
        (end) => {
          if (end.aborted) return
          if (end.job && ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(end.job.status)) {
            finishReplay(end.job)
            return
          }
          let alive = true
          const prevDetach = replayStreamDetachRef.current
          replayStreamDetachRef.current = () => {
            alive = false
            prevDetach?.()
          }
          void (async () => {
            while (alive) {
              try {
                const cur = await api.harness.getDecisionJob(job.job_id)
                if (!alive) return
                setActiveReplayJob(cur)
                upsertBgJob(cur)
                if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(cur.status)) {
                  finishReplay(cur)
                  return
                }
              } catch {
                /* 忽略短暂波动 */
              }
              if (!alive) return
              await new Promise((r) => window.setTimeout(r, 1500))
            }
          })()
        },
      )
    },
    [upsertBgJob],
  )

  // 初始化加载 + 自动恢复仍在后台运行的决策、回放与事件触发任务（非 builder 审批人绝不调用管理接口，避免 403）
  const didMountTabRef = useRef(false)
  const replayJobParam = searchParams.get('replayJob')
  const triggerParam = searchParams.get('trigger')?.trim() || ''

  // 同步外部导航带来的 ?tab= 变化到 surfaceMode
  useEffect(() => {
    if (!isBuilder) {
      setSurfaceMode('approval')
      return
    }
    if (tab === 'workbench' || tab === 'approval' || tab === 'audit') {
      setSurfaceMode(tab)
    }
  }, [isBuilder, tab])

  // 同步外部导航带来的 ?trigger= / ?mode= / ?turnId= 参数（如从问数或异动归因卡跳转）
  useEffect(() => {
    if (triggerParam) {
      setTriggerEvent(triggerParam)
      setProblemPrompt(triggerParam)
    }
    if (modeParam === 'data' || turnIdParam) setEntryMode('data')
    else if (modeParam === 'template') setEntryMode('template')
    else if (modeParam === 'problem') setEntryMode('problem')
  }, [triggerParam, modeParam, turnIdParam])

  // 同步外部导航带来的 ?replayJob= 参数（含已在 /decisions 页面内点击后台任务中心跳转）
  useEffect(() => {
    if (!isBuilder || !replayJobParam) return
    let alive = true
    void api.harness
      .getDecisionJob(replayJobParam)
      .then((job) => {
        if (alive) attachReplayJobStream(job)
      })
      .catch(() => {})
    return () => {
      alive = false
    }
  }, [isBuilder, replayJobParam, attachReplayJobStream])

  useEffect(() => {
    if (!isBuilder) {
      setMethodsLoading(false)
      setLogsLoading(false)
      return () => {
        evalStreamDetachRef.current?.()
        replayStreamDetachRef.current?.()
        fireStreamDetachRef.current?.()
      }
    }
    let alive = true
    void loadMethods()
    void loadLogsAndCalibration()
    void api.harness
      .getDecisionGroundingCatalog(turnIdParam || undefined)
      .then((cat) => {
        if (!alive || !cat) return
        setGroundCatalog({
          metrics: cat.metrics ?? [],
          entities: cat.entities ?? [],
          datasources: cat.datasources ?? [],
          caliber_workflows: cat.caliber_workflows ?? [],
        })
        if (Array.isArray(cat.blueprints)) setBlueprints(cat.blueprints)
        const tc = cat.turn_context ?? null
        setTurnContext(tc)
        const metricByKey = new Map((cat.metrics ?? []).map((m) => [m.key, m]))
        const preMetrics: string[] = []
        if (metricParam && metricByKey.get(metricParam)?.actionable !== false && metricByKey.has(metricParam)) {
          preMetrics.push(metricParam)
        }
        if (tc?.suggestions?.metric_keys?.length) {
          for (const mk of tc.suggestions.metric_keys) {
            if (metricByKey.has(mk) && metricByKey.get(mk)?.actionable !== false && !preMetrics.includes(mk)) {
              preMetrics.push(mk)
            }
          }
        }
        if (preMetrics.length > 0) setDataPickMetrics(preMetrics)
        if (tc?.suggestions?.datasource) {
          setDataPickDs(tc.suggestions.datasource)
          if (tc.suggestions.table) setDataPickTable(tc.suggestions.table)
        }
        if (tc?.suggestions?.entity_keys?.length) {
          setDataPickEntities(tc.suggestions.entity_keys)
        }
        if (!triggerParam && tc?.suggestions?.problem_hint) {
          setProblemPrompt(tc.suggestions.problem_hint)
        }
      })
      .catch(() => {})
    if (tab === 'ops') void loadOps(false)
    void api.harness
      .listDecisionJobs({ activeOnly: true, limit: 10 })
      .then((res) => {
        if (!alive) return
        const runningEval = res.jobs.find((j) => j.kind === 'evaluate')
        const runningReplay = res.jobs.find((j) => j.kind === 'replay')
        const runningFire = res.jobs.find((j) => j.kind === 'trigger_fire')
        if (runningEval) attachEvalJobStream(runningEval)
        if (runningReplay && runningReplay.job_id !== replayJobParam) attachReplayJobStream(runningReplay)
        if (runningFire) {
          setFireBusy(true)
          fireStreamDetachRef.current?.()
          fireStreamDetachRef.current = api.harness.streamDecisionJobEvents(
            runningFire.job_id,
            0,
            (ev) => {
              if (!alive) return
              const inner = (ev.data.data && typeof ev.data.data === 'object' ? ev.data.data : ev.data) as Record<string, unknown>
              if (inner.job && typeof inner.job === 'object') upsertBgJob(inner.job as unknown as HarnessDecisionJob)
            },
            (end) => {
              if (!alive || end.aborted) return
              setFireBusy(false)
              void loadOps()
              void loadLogsAndCalibration()
            },
          )
        }
      })
      .catch(() => {})
    return () => {
      alive = false
      // 仅释放 SSE 前端读流，后端后台任务不受影响
      evalStreamDetachRef.current?.()
      replayStreamDetachRef.current?.()
      fireStreamDetachRef.current?.()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isBuilder])

  // 当 URL 携带新的 turnId 或 metric 参数跳转时，实时同步问数上下文并自动预选对应表与口径
  useEffect(() => {
    if (!isBuilder || (!turnIdParam && !metricParam)) return
    let alive = true
    void api.harness
      .getDecisionGroundingCatalog(turnIdParam || undefined)
      .then((cat) => {
        if (!alive || !cat) return
        setGroundCatalog({
          metrics: cat.metrics ?? [],
          entities: cat.entities ?? [],
          datasources: cat.datasources ?? [],
          caliber_workflows: cat.caliber_workflows ?? [],
        })
        if (Array.isArray(cat.blueprints)) setBlueprints(cat.blueprints)
        const tc = cat.turn_context ?? null
        setTurnContext(tc)
        const metricByKey = new Map((cat.metrics ?? []).map((m) => [m.key, m]))
        const preMetrics: string[] = []
        if (metricParam && metricByKey.get(metricParam)?.actionable !== false && metricByKey.has(metricParam)) {
          preMetrics.push(metricParam)
        }
        if (tc?.suggestions?.metric_keys?.length) {
          for (const mk of tc.suggestions.metric_keys) {
            if (metricByKey.has(mk) && metricByKey.get(mk)?.actionable !== false && !preMetrics.includes(mk)) {
              preMetrics.push(mk)
            }
          }
        }
        if (preMetrics.length > 0) setDataPickMetrics(preMetrics)
        if (tc?.suggestions?.datasource) {
          setDataPickDs(tc.suggestions.datasource)
          if (tc.suggestions.table) setDataPickTable(tc.suggestions.table)
        }
        if (tc?.suggestions?.entity_keys?.length) setDataPickEntities(tc.suggestions.entity_keys)
        if (!triggerParam && tc?.suggestions?.problem_hint) {
          setProblemPrompt(tc.suggestions.problem_hint)
        }
      })
      .catch(() => {})
    return () => {
      alive = false
    }
  }, [isBuilder, turnIdParam, metricParam, triggerParam])

  useOnReconnect(() => {
    if (isBuilder) {
      void loadMethods()
      void loadLogsAndCalibration()
      if (tab === 'ops') void loadOps()
    }
    void refreshBgTasks()
  })

  // 路由携带 decisionId 时自动加载该笔决策详情
  useEffect(() => {
    if (!routeDecisionId) return
    if (activeLog?.decision_id === routeDecisionId && output?.decision_id === routeDecisionId) return
    let alive = true
    void api.harness
      .getDecision(routeDecisionId)
      .then((rec) => {
        if (!alive) return
        setActiveLog(rec)
        if (rec.output) {
          setOutput(rec.output)
          setBaselineOutput(rec.output)
          setPersistedDecisionId(rec.decision_id)
          setIsSimulatedPreview(false)
          setSimOverrides(null)
          setExecResult(rec.execution ?? null)
          setCurrentTriggerTitle(rec.trigger_event || String(rec.request?.trigger_event || ''))
          prefillOutcomeForm(rec)
        }
      })
      .catch((e) => {
        if (alive) toast.error(e)
      })
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [routeDecisionId])

  useEffect(() => {
    if (!isBuilder) return
    if (!didMountTabRef.current) {
      didMountTabRef.current = true
      return
    }
    if (tab === 'approval' || tab === 'audit') {
      void loadLogsAndCalibration()
    } else if (tab === 'ops') {
      void loadOps()
    }
  }, [isBuilder, tab, loadLogsAndCalibration, loadOps])

  const prefillOutcomeForm = (rec: HarnessDecisionLogRecord) => {
    if (!rec.output) return
    const specs = resolveMetricSpecs(rec.output)
    const opt = rec.output.options?.find((o) => o.option_id === (rec.selected_option_id || rec.output?.recommended_option_id))
    const next: Record<string, string> = {}
    for (const m of specs) {
      const val = opt?.projected_metrics?.[m.key]
      if (val != null) {
        next[m.key] = m.format === 'percent' ? (Number(val) * 100).toFixed(1) : String(val)
      } else {
        next[m.key] = ''
      }
    }
    setOutcomeFields(next)
  }

  const switchMethod = (methodId: string) => {
    setSelectedMethodId(methodId)
    const m = methods.find((x) => x.method_id === methodId) ?? null
    const nextFacts = defaultFactValuesFor(m)
    setFactValues(nextFacts)
    setPolicyValues({})
    setFactsJson(JSON.stringify(factsMapToPayload(nextFacts, m?.fact_schema ?? []), null, 2))
    setPolicyJson('{}')
  }

  const applyPreset = (preset: ScenarioPreset) => {
    setSelectedMethodId(preset.method_id)
    setTriggerEvent(preset.trigger_event)
    setAutonomyOverride(preset.autonomy_level ?? '')
    const strFacts = Object.fromEntries(Object.entries(preset.facts).map(([k, v]) => [k, String(v)]))
    setFactValues(strFacts)
    setFactsJson(JSON.stringify(preset.facts, null, 2))
    const pOv = preset.policy_overrides ?? {}
    setPolicyJson(JSON.stringify(pOv, null, 2))
    setPolicyValues(
      Object.fromEntries(
        Object.entries(pOv).map(([k, v]) => [k, k.includes('margin') || k.includes('rate') ? String(Number(v) * 100) : String(v)]),
      ),
    )
    setShadowMode(Boolean(preset.shadow))
    toast.info(`已载入场景「${preset.label}」`)
  }

  const buildRequestBody = (extraFacts?: Record<string, unknown>, extraPolicy?: Record<string, unknown>) => {
    let facts: Record<string, unknown>
    let policyOverrides: Record<string, unknown>
    const m = methods.find((x) => x.method_id === selectedMethodId) ?? null

    if (devJsonMode) {
      try {
        facts = JSON.parse(factsJson || '{}')
      } catch {
        throw new Error('输入事实 JSON 格式不合法，请检查大括号与引号')
      }
      try {
        policyOverrides = JSON.parse(policyJson || '{}')
      } catch {
        throw new Error('策略覆盖 JSON 格式不合法')
      }
    } else {
      facts = factsMapToPayload(factValues, m?.fact_schema ?? [])
      policyOverrides = {}
      for (const pf of m?.policy_schema ?? []) {
        const raw = (policyValues[pf.key] ?? '').trim()
        if (raw !== '' && Number.isFinite(Number(raw))) {
          policyOverrides[pf.key] = pf.type === 'percent' ? Number(raw) / 100 : Number(raw)
        }
      }
    }

    const mergedFacts = { ...facts, ...(extraFacts ?? {}) }
    const mergedPolicy = { ...policyOverrides, ...(extraPolicy ?? {}) }
    const hardConstraints: string[] = []
    if (typeof mergedPolicy.min_margin === 'number' && m?.decision_domain.startsWith('manufacturing')) {
      hardConstraints.push(`gross_margin_rate >= ${mergedPolicy.min_margin}`)
      hardConstraints.push('existing_vip_orders_delay_days == 0')
    }
    const parsedRefs = contextRefsText
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean)
    return {
      method_id: selectedMethodId || undefined,
      decision_domain: m?.decision_domain || 'general.scenario_decision',
      ...(autonomyOverride ? { autonomy_level: autonomyOverride } : {}),
      trigger_event: triggerEvent.trim() || `${m?.title || '企业决策'}推演评估`,
      facts: mergedFacts,
      ...(parsedRefs.length ? { context_refs: parsedRefs } : {}),
      policy_overrides: mergedPolicy,
      ...(hardConstraints.length ? { hard_constraints: hardConstraints } : {}),
      simulation_config: {
        mode: exploreSpace ? 'lhs' : 'monte_carlo',
        explore_action_space: exploreSpace,
        mc_trials: mcTrials,
        run_monte_carlo: mcTrials > 0,
      },
      shadow: shadowMode,
    }
  }

  const runDraftAndEvaluate = async (
    kind: 'problem' | 'data',
    executeImmediately: boolean,
    opts?: { problemOverride?: string; blueprintId?: string; forceDraft?: boolean },
  ) => {
    const effProblem = (opts?.problemOverride ?? problemPrompt).trim()
    if (!opts?.blueprintId) {
      if (kind === 'problem' && !effProblem) {
        toast.warn('请先描述要权衡的业务决策问题')
        return
      }
      if (kind === 'data' && !turnIdParam && dataPickMetrics.length === 0 && !dataPickTable && dataPickEntities.length === 0) {
        toast.warn('请至少勾选一项受管口径、数据表或业务实体作为决策数据起点')
        return
      }
    }
    setDraftBusy(true)
    try {
      const res = await api.harness.draftDecision({
        mode: kind === 'data' && turnIdParam ? 'turn' : kind,
        problem: effProblem,
        datasource: dataPickDs || undefined,
        table: dataPickTable || undefined,
        metric_keys: dataPickMetrics,
        entity_keys: dataPickEntities,
        turn_id: turnIdParam || undefined,
        mc_trials: mcTrials,
        blueprint_id: opts?.blueprintId,
        force_draft: opts?.forceDraft,
      })
      if (res.status === 'needs_framing' || !res.decision_request) {
        setPendingFraming(res)
        setPendingDraft(null)
        setOutput(null)
        if (res.turn_context) setTurnContext(res.turn_context)
        toast.info('阶段 1 决策定界闸门已暂停：请先明确要权衡的业务行动或直接选用企业蓝图')
        return
      }
      if (opts?.problemOverride) setProblemPrompt(opts.problemOverride)
      setPendingFraming(null)
      setDraftAssumptionsAttested(false)
      setDraftAllowNegativeRoi(false)
      const req = res.decision_request
      const mid = String(req.method_id || 'universal-scenario-decision@1.0.0')
      const archLabel = res.archetype_label || '企业决策模型'
      setSelectedMethodId(mid)
      setTriggerEvent(String(req.trigger_event || effProblem))
      const reqFacts = (req.facts as Record<string, unknown>) ?? {}
      const reqPolicy = (req.policy_overrides as Record<string, unknown>) ?? {}
      setFactsJson(JSON.stringify(reqFacts, null, 2))
      setPolicyJson(JSON.stringify(reqPolicy, null, 2))
      setFactValues(
        Object.fromEntries(
          Object.entries(reqFacts)
            .filter(([, v]) => typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean')
            .map(([k, v]) => [k, String(v)]),
        ),
      )
      const refs = Array.isArray(req.context_refs) ? (req.context_refs as string[]) : []
      setContextRefsText(refs.join('\n'))
      setPendingDraft(res)
      setDraftEditableFacts(res.editable_facts ?? [])
      setDraftEditablePolicy(res.editable_policy ?? [])
      setDraftEditableOptions(res.editable_options ?? [])
      setDraftModifiedFactKeys([])
      if (res.turn_context) setTurnContext(res.turn_context)
      setDraftSummary({
        archetypeLabel: archLabel,
        notes: res.notes ?? [],
        customRequest: req,
        discoveredMetrics: res.discovered_metrics ?? [],
        discoveredEntities: res.discovered_entities ?? [],
      })
      if (executeImmediately) {
        setExecResult(null)
        const evalPayload = {
          ...req,
          ...(autonomyOverride ? { autonomy_level: autonomyOverride } : {}),
          shadow: shadowMode,
          assumptions_attested: false,
          simulation_config: {
            ...((req.simulation_config as Record<string, unknown>) ?? {}),
            explore_action_space: exploreSpace,
            mc_trials: mcTrials,
            run_monte_carlo: mcTrials > 0,
          },
        }
        const job = await api.harness.createDecisionJob({ kind: 'evaluate', request: evalPayload })
        attachEvalJobStream(job)
        toast.ok(`已按「${archLabel}」完成建模并启动 ${mcTrials.toLocaleString('zh-CN')} 次向量化仿真`)
      } else {
        setOutput(null)
        toast.ok(`已生成「${archLabel}」决策模型草案，请在右侧核对参数后执行推演`)
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setDraftBusy(false)
    }
  }

  const updateDraftFactValue = (key: string, value: number) => {
    setDraftEditableFacts((prev) => prev.map((f) => (f.key === key ? { ...f, value } : f)))
    setDraftModifiedFactKeys((prev) => (prev.includes(key) ? prev : [...prev, key]))
    // 若用户调高了计划预算且超过默认预算红线上限，同步抬升红线上限，避免隐藏上限误判不可行
    if ((key === 'action_budget_cny' || key === 'investment_cny') && value > 0) {
      setDraftEditablePolicy((prev) =>
        prev.map((ep) =>
          ep.key === 'max_investment_cny' && value > ep.value
            ? { ...ep, value: Math.ceil(value * 1.25) }
            : ep,
        ),
      )
    }
  }

  const updateDraftPolicyValue = (key: string, value: number) => {
    setDraftEditablePolicy((prev) => prev.map((p) => (p.key === key ? { ...p, value } : p)))
  }

  const updateDraftOptionSummary = (optionId: string, summary: string) => {
    setDraftEditableOptions((prev) => prev.map((o) => (o.option_id === optionId ? { ...o, summary } : o)))
  }

  const confirmAndRunDraft = async () => {
    if (!pendingDraft) return
    const baseReq = pendingDraft.decision_request ?? {}
    const baseFacts = { ...((baseReq.facts as Record<string, unknown>) ?? {}) }
    for (const ef of draftEditableFacts) {
      baseFacts[ef.key] = ef.value
    }
    const basePolicy: Record<string, unknown> = { ...((baseReq.policy_overrides as Record<string, unknown>) ?? {}) }
    for (const ep of draftEditablePolicy) {
      basePolicy[ep.key] = ep.value
    }
    if (draftAllowNegativeRoi) {
      basePolicy.allow_negative_roi_subsidy = true
    } else {
      delete basePolicy.allow_negative_roi_subsidy
    }
    if (Array.isArray(baseFacts.options_spec) && draftEditableOptions.length > 0) {
      const byId = new Map(draftEditableOptions.map((o) => [o.option_id, o]))
      baseFacts.options_spec = (baseFacts.options_spec as Array<Record<string, unknown>>).map((raw) => {
        const oid = String(raw.option_id ?? '')
        const edited = byId.get(oid)
        return edited ? { ...raw, summary: edited.summary } : raw
      })
    }
    // 用户在核对卡手动改过的字段，不再被旧的自动 sql:// 绑定覆盖回去
    const rawBindings = { ...((baseReq.fact_bindings as Record<string, string>) ?? {}) }
    for (const mk of draftModifiedFactKeys) {
      delete rawBindings[mk]
    }
    const evalPayload = {
      ...baseReq,
      ...(autonomyOverride ? { autonomy_level: autonomyOverride } : {}),
      facts: baseFacts,
      policy_overrides: basePolicy,
      fact_bindings: rawBindings,
      assumptions_attested: draftAssumptionsAttested,
      shadow: shadowMode,
      simulation_config: {
        ...((baseReq.simulation_config as Record<string, unknown>) ?? {}),
        explore_action_space: exploreSpace,
        mc_trials: mcTrials,
        run_monte_carlo: mcTrials > 0,
      },
    }
    setDraftSummary((prev) => (prev ? { ...prev, customRequest: evalPayload } : prev))
    setExecResult(null)
    try {
      const job = await api.harness.createDecisionJob({ kind: 'evaluate', request: evalPayload })
      attachEvalJobStream(job)
      setPendingDraft(null)
      toast.ok(`已按确认后的模型启动 ${mcTrials.toLocaleString('zh-CN')} 次确定性推演`)
    } catch (e) {
      toast.error(e)
    }
  }

  const handleSolidifyBlueprint = async () => {
    if (!output?.decision_id) return
    setBusySolidify(true)
    try {
      const res = await api.harness.solidifyDecisionBlueprint(output.decision_id, {
        name: (currentTriggerTitle || output.decision_domain || '企业自定义蓝图').slice(0, 36),
        industry: '企业固化蓝图',
      })
      const refreshed = await api.harness.listDecisionBlueprints({ status: 'published' })
      setBlueprints(refreshed.blueprints ?? [])
      toast.ok(`已固化为企业受管决策蓝图「${res.blueprint.name}」，可在左侧蓝图库一键复用`)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusySolidify(false)
    }
  }

  const handleDeleteBlueprint = async (bp: HarnessDecisionBlueprint) => {
    const ok = await confirmDialog({
      title: `删除决策蓝图「${bp.name}」？`,
      body: '删除后该自定义蓝图将不再出现在团队蓝图库中（不影响历史决策记录）。',
      confirmLabel: '确认删除',
      danger: true,
    })
    if (!ok) return
    try {
      await api.harness.deleteDecisionBlueprint(bp.blueprint_id)
      const refreshed = await api.harness.listDecisionBlueprints({ status: 'published' })
      setBlueprints(refreshed.blueprints ?? [])
      toast.ok('已删除自定义决策蓝图')
    } catch (e) {
      toast.error(e)
    }
  }

  const appendContextRef = (uri: string) => {
    const clean = uri.trim()
    if (!clean) return
    setContextRefsText((prev) => {
      const existing = prev
        .split(/[\n,]/)
        .map((s) => s.trim())
        .filter(Boolean)
      if (existing.includes(clean)) return prev
      return [...existing, clean].join('\n')
    })
  }

  // 主 CTA：提交服务端后台解耦评估作业（202），刷新页面不丢失进度
  const submitBackgroundEvaluate = async (
    extraFacts?: Record<string, unknown>,
    extraPolicy?: Record<string, unknown>,
  ) => {
    let body: Record<string, unknown>
    try {
      body = buildRequestBody(extraFacts, extraPolicy)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e))
      return
    }
    setExecResult(null)
    try {
      const job = await api.harness.createDecisionJob({ kind: 'evaluate', request: body })
      attachEvalJobStream(job)
    } catch (e) {
      toast.error(e)
    }
  }

  const cancelActiveEvalJob = async () => {
    if (!activeEvalJob) return
    try {
      const updated = await api.harness.cancelDecisionJob(activeEvalJob.job_id)
      setActiveEvalJob(updated)
      upsertBgJob(updated)
    } catch (e) {
      toast.error(e)
    }
  }

  const handleSimulate = async (payload: {
    assumptions_override: Record<string, number>
    policy_overrides?: Record<string, number>
  }) => {
    const baseId = persistedDecisionId ?? output?.decision_id
    if (!baseId) return
    setBusySimulate(true)
    try {
      const updated = await api.harness.simulateDecision(baseId, payload)
      if (!baselineOutput && output) setBaselineOutput(output)
      setOutput(updated)
      setIsSimulatedPreview(true)
      setSimOverrides(payload)
      setExecResult(null)
      toast.ok('已完成参数假设试算，并标出与基准方案的指标变化')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusySimulate(false)
    }
  }

  const commitSimulatedAsOfficial = async (): Promise<HarnessDecisionOutput | null> => {
    setBusySaveSim(true)
    try {
      let evalBody: Record<string, unknown>
      if (baselineOutput && activeLog && activeLog.decision_id === baselineOutput.decision_id) {
        const baseReq = (activeLog.request ?? {}) as Record<string, unknown>
        evalBody = {
          ...baseReq,
          decision_domain: baselineOutput.decision_domain || baseReq.decision_domain,
          method_id: baselineOutput.method_used?.method_id || activeLog.method_id || baseReq.method_id,
          autonomy_level: baselineOutput.autonomy_level || baseReq.autonomy_level,
          trigger_event: currentTriggerTitle || activeLog.trigger_event || baseReq.trigger_event,
          facts: {
            ...((baseReq.facts as Record<string, unknown>) ?? {}),
            ...(activeLog.facts_snapshot ?? {}),
          },
          policy_overrides: {
            ...((baseReq.policy_overrides as Record<string, unknown>) ?? {}),
            ...(activeLog.policy_snapshot ?? {}),
            ...(simOverrides?.policy_overrides ?? {}),
          },
          assumptions_override: {
            ...((baseReq.assumptions_override as Record<string, unknown>) ?? {}),
            ...(activeLog.assumptions_snapshot ?? {}),
            ...(simOverrides?.assumptions_override ?? {}),
          },
          shadow: Boolean(baselineOutput.shadow_mode),
        }
      } else {
        evalBody = buildRequestBody(undefined, simOverrides?.policy_overrides)
        if (simOverrides?.assumptions_override) {
          evalBody.assumptions_override = simOverrides.assumptions_override
        }
      }
      const persisted = await api.harness.evaluateDecision(evalBody)
      setOutput(persisted)
      setBaselineOutput(persisted)
      setPersistedDecisionId(persisted.decision_id)
      setIsSimulatedPreview(false)
      setSimOverrides(null)
      void loadLogsAndCalibration()
      toast.ok('已按当前推演参数封存为正式决策单')
      return persisted
    } catch (e) {
      toast.error(e)
      return null
    } finally {
      setBusySaveSim(false)
    }
  }

  const revertSimulation = () => {
    if (baselineOutput) {
      setOutput(baselineOutput)
    }
    setIsSimulatedPreview(false)
    setSimOverrides(null)
    toast.info('已还原至基准评估方案')
  }

  const handleGroundFacts = async () => {
    const refs = contextRefsText
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (!refs.length) {
      toast.warn('请先填写至少一条指标、SQL 或业务实体引用（如 metric://… 或 entity://…）')
      return
    }
    setGroundingBusy(true)
    try {
      const res = await api.harness.groundDecisionFacts({ context_refs: refs })
      if (Object.keys(res.facts ?? {}).length > 0) {
        setFactValues((prev) => ({
          ...prev,
          ...Object.fromEntries(Object.entries(res.facts).map(([k, v]) => [k, String(v)])),
        }))
        try {
          const cur = JSON.parse(factsJson || '{}')
          setFactsJson(JSON.stringify({ ...cur, ...res.facts }, null, 2))
        } catch {
          /* 忽略 */
        }
      }
      const cCnt = res.ontology_hard_constraints?.length ?? 0
      const aCnt = res.ontology_action_bindings?.length ?? 0
      const fCnt = Object.keys(res.facts ?? {}).length
      setLastCatalogDiags(res.catalog_diagnostics ?? [])
      if (res.unresolved_refs?.length && fCnt === 0 && cCnt === 0) {
        toast.warn(`未能拉取事实：${res.unresolved_refs[0].reason}`)
      } else {
        toast.ok(
          `实时取数完成：回填 ${fCnt} 项业务事实`
          + (cCnt > 0 ? `，注入 ${cCnt} 条本体硬约束` : '')
          + (aCnt > 0 ? `，挂载 ${aCnt} 项本体执行动作` : ''),
        )
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setGroundingBusy(false)
    }
  }

  const handleRollback = async (payload: { reason: string; environment: 'simulated' | 'test' | 'prod' }) => {
    if (!output) return
    setBusyExecute(true)
    try {
      const rb = await api.harness.rollbackDecision(output.decision_id, payload)
      setExecResult((prev) =>
        prev
          ? {
              ...prev,
              state: rb.state === 'rolled_back' ? 'rolled_back' : prev.state,
              message: rb.message,
              action_receipts: [...(prev.action_receipts ?? []), ...(rb.rollback_receipts ?? [])],
            }
          : prev,
      )
      void loadLogsAndCalibration()
      void loadOps()
      toast.ok(rb.message)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusyExecute(false)
    }
  }

  const handleExecute = async (payload: {
    option_id: string
    approved: boolean
    environment: 'simulated' | 'test' | 'prod'
    shadow: boolean
    override_reason_code?: OverrideReasonCode
    override_note?: string
    acknowledge_stale_diff?: boolean
    acknowledge_contention?: boolean
  }) => {
    if (!output) return
    setBusyExecute(true)
    try {
      let targetDecisionId = output.decision_id
      if (isSimulatedPreview) {
        const persisted = await commitSimulatedAsOfficial()
        if (!persisted) return
        targetDecisionId = persisted.decision_id
      }
      const res = await api.harness.executeDecision(targetDecisionId, payload)
      setExecResult(res)
      void loadLogsAndCalibration()
      void loadOps()
      if (res.state === 'blocked_stale' || res.state === 'blocked_contention') {
        toast.warn(res.message)
      } else {
        toast.ok(res.message || `执行状态：${EXECUTION_STATE_META[res.state]?.label ?? res.state}`)
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setBusyExecute(false)
    }
  }

  // 在已有问题驱动/数据驱动自定义模型上做局部补数或最小修复重算，保留 options_spec 与 metric_formulas 不被清空
  const submitPatchedOrFallbackEvaluate = async (
    extraFacts?: Record<string, unknown>,
    extraPolicy?: Record<string, unknown>,
  ) => {
    const persistedReq = (activeLog?.request ?? draftSummary?.customRequest) as Record<string, unknown> | null
    const persistedFacts = (persistedReq?.facts as Record<string, unknown> | undefined) ?? undefined
    if (persistedReq && (Array.isArray(persistedFacts?.options_spec) || persistedFacts?.metric_formulas)) {
      const mergedFacts = { ...(persistedFacts ?? {}), ...(extraFacts ?? {}) }
      const mergedPolicy = {
        ...((persistedReq.policy_overrides as Record<string, unknown>) ?? {}),
        ...(extraPolicy ?? {}),
      }
      const cleanedBindings = { ...((persistedReq.fact_bindings as Record<string, string>) ?? {}) }
      for (const k of Object.keys(extraFacts ?? {})) delete cleanedBindings[k]
      setExecResult(null)
      try {
        const job = await api.harness.createDecisionJob({
          kind: 'evaluate',
          request: {
            ...persistedReq,
            facts: mergedFacts,
            policy_overrides: mergedPolicy,
            fact_bindings: cleanedBindings,
          },
        })
        attachEvalJobStream(job)
      } catch (e) {
        toast.error(e)
      }
      return
    }
    await submitBackgroundEvaluate(extraFacts, extraPolicy)
  }

  const handleSupplyMissingFacts = (supplied: Record<string, unknown>) => {
    setFactValues((prev) => ({
      ...prev,
      ...Object.fromEntries(Object.entries(supplied).map(([k, v]) => [k, String(v)])),
    }))
    try {
      const cur = JSON.parse(factsJson || '{}')
      setFactsJson(JSON.stringify({ ...cur, ...supplied }, null, 2))
    } catch {
      /* 忽略 */
    }
    void submitPatchedOrFallbackEvaluate(supplied)
  }

  const handleApplyMinimalFix = (fix: HarnessCounterfactualFix) => {
    const keyMap: Record<string, string> = {
      unit_price: 'target_unit_price',
      target_unit_price: 'target_unit_price',
      min_margin: 'min_margin',
    }
    const targetKey = keyMap[fix.variable] ?? fix.variable
    if (targetKey === 'min_margin' || targetKey === 'min_margin_rate' || targetKey === 'max_investment_cny') {
      const displayVal = targetKey.includes('margin') ? (fix.required_value * 100).toFixed(1) : String(fix.required_value)
      setPolicyValues((prev) => ({ ...prev, [targetKey]: displayVal }))
      void submitPatchedOrFallbackEvaluate(undefined, { [targetKey]: fix.required_value })
      return
    }
    setFactValues((prev) => ({ ...prev, [targetKey]: String(fix.required_value) }))
    void submitPatchedOrFallbackEvaluate({ [targetKey]: fix.required_value })
  }

  const openLogDetail = async (rec: HarnessDecisionLogRecord, targetMode: DecisionSurfaceMode) => {
    try {
      const full = await api.harness.getDecision(rec.decision_id)
      setActiveLog(full)
      if (full.output) {
        setOutput(full.output)
        setBaselineOutput(full.output)
        setPersistedDecisionId(full.decision_id)
        setIsSimulatedPreview(false)
        setSimOverrides(null)
        setExecResult(full.execution ?? null)
        setCurrentTriggerTitle(full.trigger_event || String(full.request?.trigger_event || ''))
        setSurfaceMode(targetMode)
        prefillOutcomeForm(full)
      }
      const nextUrl = tab === 'workbench'
        ? `/decisions/${encodeURIComponent(rec.decision_id)}`
        : `/decisions/${encodeURIComponent(rec.decision_id)}?tab=${tab}`
      navigate(nextUrl, { replace: true })
    } catch (e) {
      toast.error(e)
    }
  }

  const handlePublishReplayedPolicy = async () => {
    if (!replayReport) return
    const targetMethod = replayReport.target_method_id || replayReport.source_method_id || selectedMethodId
    if (!targetMethod) return
    setPublishingPolicy(true)
    try {
      await api.harness.publishDecisionPolicy({
        method_id: targetMethod,
        policy_overrides: replayReport.policy_overrides ?? {},
        source_replay_id: replayReport.replay_id,
        note: `基于策略回放（样本 ${replayReport.cases_evaluated} 笔，翻转率 ${(replayReport.flip_rate * 100).toFixed(1)}%）发布`,
      })
      const p = await api.harness.listDecisionPolicies()
      setPolicyVersions(p.policies ?? [])
      toast.ok('已将回放通过的候选红线发布为正式策略版本')
    } catch (e) {
      toast.error(e)
    } finally {
      setPublishingPolicy(false)
    }
  }

  const handleRollbackPolicy = async (methodId: string, version: string) => {
    setPublishingPolicy(true)
    try {
      await api.harness.rollbackDecisionPolicy(methodId, version)
      const p = await api.harness.listDecisionPolicies()
      setPolicyVersions(p.policies ?? [])
      toast.ok(`已将策略回滚至 ${version}`)
    } catch (e) {
      toast.error(e)
    } finally {
      setPublishingPolicy(false)
    }
  }

  const submitStructuredOutcome = async () => {
    if (!activeLog?.output) return
    const specs = resolveMetricSpecs(activeLog.output)
    const actualMetrics: Record<string, number> = {}
    for (const m of specs) {
      const raw = (outcomeFields[m.key] ?? '').trim()
      if (raw === '') continue
      const num = Number(raw)
      if (!Number.isFinite(num)) {
        toast.error(`指标「${m.label}」数值格式无效`)
        return
      }
      actualMetrics[m.key] = m.format === 'percent' ? num / 100 : num
    }
    if (Object.keys(actualMetrics).length === 0) {
      toast.error('请至少填写一项事后实际观测指标')
      return
    }
    setOutcomeBusy(true)
    try {
      const res = await api.harness.recordDecisionOutcome(activeLog.decision_id, {
        actual_metrics: actualMetrics,
        notes: outcomeNote.trim(),
      })
      toast.ok('已回填事后实际结果并完成偏差测算')
      const refreshed = await api.harness.getDecision(activeLog.decision_id)
      setActiveLog(refreshed)
      void loadLogsAndCalibration()
      if ((res as { drifted?: boolean })?.drifted) {
        toast.warn('实际结果与事前预测偏差超出阈值，已计入闭环校准提案')
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setOutcomeBusy(false)
    }
  }

  const runBackgroundPolicyReplay = async (overrideSpec?: Record<string, unknown>) => {
    const m = methods.find((x) => x.method_id === selectedMethodId) ?? null
    let policyOverrides: Record<string, unknown> = {}
    let assumptionsOverride: Record<string, unknown> | undefined
    if (overrideSpec) {
      const nestedPolicy = overrideSpec.policy_overrides
      const nestedAssumptions = overrideSpec.assumptions_override
      if (nestedPolicy && typeof nestedPolicy === 'object' && !Array.isArray(nestedPolicy)) {
        policyOverrides = { ...(nestedPolicy as Record<string, unknown>) }
      } else {
        for (const [k, v] of Object.entries(overrideSpec)) {
          if (typeof v === 'number' && !['mean_relative_drift'].includes(k)) {
            policyOverrides[k] = v
          }
        }
      }
      if (nestedAssumptions && typeof nestedAssumptions === 'object' && !Array.isArray(nestedAssumptions)) {
        assumptionsOverride = { ...(nestedAssumptions as Record<string, unknown>) }
      }
    } else {
      for (const pf of m?.policy_schema ?? []) {
        const raw = (replayPolicyInputs[pf.key] ?? '').trim()
        if (raw !== '' && Number.isFinite(Number(raw))) {
          policyOverrides[pf.key] = pf.type === 'percent' ? Number(raw) / 100 : Number(raw)
        }
      }
    }
    const hardOverride =
      typeof policyOverrides.min_margin === 'number' && selectedMethodId.startsWith('mfg-')
        ? [`gross_margin_rate >= ${policyOverrides.min_margin}`, 'existing_vip_orders_delay_days == 0']
        : typeof policyOverrides.min_recovery_rate === 'number' && selectedMethodId.startsWith('inv-')
          ? [`recovery_rate >= ${policyOverrides.min_recovery_rate}`]
          : undefined
    try {
      const job = await api.harness.createDecisionJob({
        kind: 'replay',
        replay: {
          method_id: selectedMethodId || undefined,
          policy_overrides: policyOverrides,
          ...(assumptionsOverride && Object.keys(assumptionsOverride).length ? { assumptions_override: assumptionsOverride } : {}),
          ...(hardOverride ? { hard_constraints_override: hardOverride } : {}),
          limit: 100,
        },
      })
      attachReplayJobStream(job)
    } catch (e) {
      toast.error(e)
    }
  }

  const createTrigger = async () => {
    if (!trgName.trim() || !trgEventType.trim()) return
    const conditionExpr = trgRawCondMode
      ? trgRawCond.trim() || 'True'
      : `${trgCondField} ${trgCondOp} ${trgCondVal.trim() || '0'}`
    setTrgBusy(true)
    try {
      const m = methods.find((x) => x.method_id === trgMethodId)
      await api.harness.registerDecisionTrigger({
        name: trgName.trim(),
        event_type: trgEventType.trim(),
        condition: conditionExpr,
        method_id: trgMethodId || undefined,
        decision_domain: m?.decision_domain || 'manufacturing.order_acceptance',
        cooldown_seconds: Math.max(0, Number(trgCooldown) || 0),
        shadow: trgShadow,
      })
      toast.ok('已注册事件驱动决策触发器')
      void loadOps()
    } catch (e) {
      toast.error(e)
    } finally {
      setTrgBusy(false)
    }
  }

  const removeTrigger = async (trg: HarnessDecisionTrigger) => {
    const ok = await confirmDialog({
      title: `删除触发器「${trg.name}」？`,
      body: `删除后系统将不再对事件「${trg.event_type}」自动发起决策评估。`,
      confirmLabel: '删除触发器',
      danger: true,
    })
    if (!ok) return
    try {
      await api.harness.deleteDecisionTrigger(trg.id)
      toast.ok('已删除触发器')
      void loadOps()
    } catch (e) {
      toast.error(e)
    }
  }

  const fireEvent = async () => {
    const m = methods.find((x) => x.method_id === trgMethodId) ?? selectedMethod
    const payload = factsMapToPayload(factValues, m?.fact_schema ?? [])
    const evType = trgEventType.trim() || 'order.urgent_created'
    setFireBusy(true)
    setFireResult(null)
    fireStreamDetachRef.current?.()

    const normalizeFire = (raw: Record<string, unknown> | null | undefined) => {
      const obj = raw && typeof raw === 'object' ? raw : {}
      const rawTriggered = Array.isArray(obj.triggered)
        ? obj.triggered
        : Array.isArray(obj.evaluated)
          ? (obj.evaluated as Array<Record<string, unknown>>).filter((x) => !x.skipped)
          : []
      const rawSkipped = Array.isArray(obj.skipped)
        ? obj.skipped
        : Array.isArray(obj.evaluated)
          ? (obj.evaluated as Array<Record<string, unknown>>).filter((x) => Boolean(x.skipped))
          : []
      return {
        event_type: String(obj.event_type || evType),
        matched_count: Number(obj.matched_count ?? rawTriggered.length),
        triggered: rawTriggered as Array<{ trigger_id: string; trigger_name: string; decision_id?: string; status?: string }>,
        skipped: rawSkipped as Array<{ trigger_id: string; trigger_name: string; reason?: string }>,
      }
    }

    const finishFireJob = (finalJob: HarnessDecisionJob) => {
      upsertBgJob(finalJob)
      setFireBusy(false)
      if (finalJob.status === 'succeeded') {
        const normalized = normalizeFire(finalJob.result)
        setFireResult(normalized)
        toast.ok(`后台事件投递完成：命中 ${normalized.matched_count} 条触发规则`)
        void loadOps()
        void loadLogsAndCalibration()
      } else if (finalJob.status === 'failed') {
        toast.error(finalJob.error || '事件触发失败')
      }
    }

    try {
      const job = await api.harness.createDecisionJob({
        kind: 'trigger_fire',
        event_type: evType,
        payload,
      })
      upsertBgJob(job)
      if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(job.status)) {
        finishFireJob(job)
        return
      }
      fireStreamDetachRef.current = api.harness.streamDecisionJobEvents(
        job.job_id,
        0,
        (ev) => {
          const inner = (ev.data.data && typeof ev.data.data === 'object' ? ev.data.data : ev.data) as Record<string, unknown>
          if (inner.job && typeof inner.job === 'object') {
            upsertBgJob(inner.job as unknown as HarnessDecisionJob)
          }
        },
        (end) => {
          if (end.aborted) return
          if (end.job && ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(end.job.status)) {
            finishFireJob(end.job)
            return
          }
          let alive = true
          const prevDetach = fireStreamDetachRef.current
          fireStreamDetachRef.current = () => {
            alive = false
            prevDetach?.()
          }
          void (async () => {
            while (alive) {
              try {
                const cur = await api.harness.getDecisionJob(job.job_id)
                if (!alive) return
                upsertBgJob(cur)
                if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(cur.status)) {
                  finishFireJob(cur)
                  return
                }
              } catch {
                /* 短暂网络波动重试 */
              }
              if (!alive) return
              await new Promise((r) => window.setTimeout(r, 1500))
            }
          })()
        },
      )
    } catch (e) {
      toast.error(e)
      setFireBusy(false)
    }
  }

  // 顶部高管 KPI 统计
  const kpis = useMemo(() => {
    const pendingApproval = logs.filter(
      (r) => r.status === 'RECOMMENDED'
        && r.autonomy_level !== 'L1'
        && !r.shadow_mode
        && (!r.execution_state || r.execution_state === 'awaiting_approval' || r.execution_state === 'escalated_to_l2'),
    ).length
    const needsOutcomeOrDrifted = logs.filter(
      (r) =>
        (r.execution_state === 'approved_and_executed' || r.execution_state === 'auto_executed_l3')
        && (!r.outcome || r.drift_report?.drifted),
    ).length
    const activeResv = reservations.filter((r) => r.status === 'active').length
    return {
      total: logs.length,
      pendingApproval,
      needsOutcomeOrDrifted,
      activeResv,
    }
  }, [logs, reservations])

  const filteredLogs = useMemo(() => {
    const q = logSearch.trim().toLowerCase()
    return logs.filter((r) => {
      if (logFilter === 'pending') {
        if (!(r.status === 'RECOMMENDED'
          && r.autonomy_level !== 'L1'
          && !r.shadow_mode
          && (!r.execution_state || r.execution_state === 'awaiting_approval' || r.execution_state === 'escalated_to_l2'))) {
          return false
        }
      } else if (logFilter === 'recommended' && r.status !== 'RECOMMENDED') return false
      else if (logFilter === 'needs_input' && r.status !== 'NEEDS_INPUT') return false
      else if (logFilter === 'refused' && r.status !== 'REFUSED') return false
      else if (logFilter === 'needs_outcome') {
        if (!((r.execution_state === 'approved_and_executed' || r.execution_state === 'auto_executed_l3') && !r.outcome)) return false
      } else if (logFilter === 'drifted' && !r.drift_report?.drifted) return false

      if (!q) return true
      const title = (r.trigger_event || String(r.request?.trigger_event || '')).toLowerCase()
      const mTitle = (r.method_id ? methodById.get(r.method_id)?.title ?? '' : '').toLowerCase()
      return (
        title.includes(q)
        || mTitle.includes(q)
        || r.decision_id.toLowerCase().includes(q)
        || (r.method_id || '').toLowerCase().includes(q)
      )
    })
  }, [logs, logSearch, logFilter, methodById])

  const isEvalRunning = Boolean(activeEvalJob && (activeEvalJob.status === 'queued' || activeEvalJob.status === 'running'))
  const isReplayRunning = Boolean(activeReplayJob && (activeReplayJob.status === 'queued' || activeReplayJob.status === 'running'))

  const tabItems = useMemo(
    () => [
      { key: 'workbench', label: '推演工作台' },
      { key: 'approval', label: '审批签字视图', badge: kpis.pendingApproval || undefined },
      { key: 'audit', label: '台账与策略回放', badge: kpis.needsOutcomeOrDrifted || undefined },
      { key: 'ops', label: '资源预占与触发', badge: kpis.activeResv || undefined },
    ],
    [kpis.pendingApproval, kpis.needsOutcomeOrDrifted, kpis.activeResv],
  )

  const renderLogTitle = (rec: HarnessDecisionLogRecord) => {
    const rawTrigger = (rec.trigger_event || String(rec.request?.trigger_event || '')).trim()
    if (rawTrigger) return rawTrigger
    const mTitle = rec.method_id ? methodById.get(rec.method_id)?.title : null
    return mTitle || rec.decision_domain || rec.decision_id
  }

  return (
    <div className="flex h-full min-h-0 flex-col bg-bg" data-decisions-page="">
      <PageHeader
        icon={<Scale size={14} />}
        title="企业决策"
        subtitle={isBuilder ? '确定性求解 · 后台解耦仿真 · 分级授权与闭环校准' : '决策审批与证据溯源视图'}
        actions={
          <div className="flex items-center gap-1.5">
            <Link to="/apps" className="btn btn-xs btn-ghost">
              待办审批箱
            </Link>
            {isBuilder && (
              <Link to="/data/ontology" className="btn btn-xs btn-ghost">
                业务本体
              </Link>
            )}
          </div>
        }
      />

      {isBuilder && (
        <div className="shrink-0 border-b bg-panel px-4 pt-1">
          <Tabs
            tabs={tabItems}
            active={tab}
            onChange={(k) => setTab(k as PageTab)}
            label="企业决策模块"
            idPrefix="decisions"
          />
        </div>
      )}

      {/* 主内容滚动区 */}
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {/* 顶部高管 KPI 概览条（建造者及以上） */}
        {isBuilder && (
          <div className="mx-auto mb-4 grid w-full max-w-[1600px] grid-cols-2 gap-2.5 lg:grid-cols-4" data-decision-kpi-strip="">
            <button
              type="button"
              onClick={() => {
                setLogFilter('pending')
                setTab('approval')
              }}
              className="rounded-lg border bg-panel px-3.5 py-2.5 text-left transition-colors hover:border-[var(--accent)]"
            >
              <div className="text-2xs text-faint">待签批决策</div>
              <div className="tnum mt-0.5 text-lg font-semibold" style={{ color: kpis.pendingApproval > 0 ? 'var(--st-waiting)' : 'var(--text)' }}>
                {kpis.pendingApproval}
              </div>
            </button>
            <button
              type="button"
              onClick={() => {
                setLogFilter('all')
                setTab('audit')
              }}
              className="rounded-lg border bg-panel px-3.5 py-2.5 text-left transition-colors hover:border-[var(--accent)]"
            >
              <div className="text-2xs text-faint">累计决策记录</div>
              <div className="tnum mt-0.5 text-lg font-semibold text-fg">{kpis.total}</div>
            </button>
            <button
              type="button"
              onClick={() => {
                setLogFilter('needs_outcome')
                setTab('audit')
              }}
              className="rounded-lg border bg-panel px-3.5 py-2.5 text-left transition-colors hover:border-[var(--accent)]"
            >
              <div className="text-2xs text-faint">待复盘 / 偏差预警</div>
              <div className="tnum mt-0.5 text-lg font-semibold" style={{ color: kpis.needsOutcomeOrDrifted > 0 ? 'var(--st-failed)' : 'var(--text)' }}>
                {kpis.needsOutcomeOrDrifted}
              </div>
            </button>
            <button
              type="button"
              onClick={() => setTab('ops')}
              className="rounded-lg border bg-panel px-3.5 py-2.5 text-left transition-colors hover:border-[var(--accent)]"
            >
              <div className="text-2xs text-faint">活跃共享资源预占</div>
              <div className="tnum mt-0.5 text-lg font-semibold text-fg">{kpis.activeResv}</div>
            </button>
          </div>
        )}

        {/* ==================== Tab 1：推演工作台 ==================== */}
        {tab === 'workbench' && isBuilder && (
          <div className="mx-auto flex w-full max-w-[1600px] flex-col gap-4 lg:flex-row lg:items-start">
            {/* 左侧三入口决策建模面板（从问题开始 / 从数据开始 / 从模板开始） */}
            <aside className="min-w-0 w-full shrink-0 space-y-3 lg:w-[385px] xl:w-[415px]">
              <div className="space-y-3 rounded-lg border bg-panel p-3.5 text-xs">
                {/* 入口模式切换条 */}
                <div className="grid grid-cols-3 gap-1 rounded-md border bg-bg p-1 text-2xs" role="tablist" aria-label="决策构建起点">
                  {(
                    [
                      { key: 'problem', label: '从问题开始', Icon: MessageSquare },
                      { key: 'data', label: '从数据开始', Icon: Database },
                      { key: 'template', label: '模板与表单', Icon: Layers },
                    ] as const
                  ).map(({ key, label, Icon }) => (
                    <button
                      key={key}
                      type="button"
                      role="tab"
                      aria-selected={entryMode === key}
                      onClick={() => setEntryMode(key)}
                      data-decision-entry-mode={key}
                      className={clsx(
                        'inline-flex items-center justify-center gap-1 rounded px-2 py-1.5 font-medium transition-colors',
                        entryMode === key ? 'bg-accent-soft text-[var(--accent)]' : 'text-dim hover:text-fg',
                      )}
                    >
                      <Icon size={12} aria-hidden /> {label}
                    </button>
                  ))}
                </div>

                {/* 通用仿真规模选择器（所有入口共用，支持十万级向量化蒙特卡洛） */}
                <div className="flex flex-wrap items-center justify-between gap-2 rounded border bg-bg px-2.5 py-1.5 text-2xs">
                  <span className="font-medium text-dim">向量化仿真次数</span>
                  <select
                    aria-label="选择蒙特卡洛仿真次数"
                    className="field w-auto shrink-0 py-0.5 text-2xs"
                    value={mcTrials}
                    onChange={(e) => setMcTrials(Number(e.target.value))}
                    data-decision-mc-trials=""
                  >
                    {MC_TRIAL_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </div>

                {/* ======== 入口 1：从任意业务问题出发（不限行业） ======== */}
                {entryMode === 'problem' && (
                  <div className="space-y-3" data-decision-problem-entry="">
                    <label className="block space-y-1">
                      <span className="font-medium text-fg">描述您的业务决策问题（任意行业）</span>
                      <textarea
                        rows={3}
                        className="field text-xs"
                        placeholder="例如：SaaS 续费季要不要给年付客户打 85 折？或：Q4 营销预算 100 万怎么在 3 个渠道分配？"
                        value={problemPrompt}
                        onChange={(e) => setProblemPrompt(e.target.value)}
                        data-decision-problem-input=""
                      />
                    </label>

                    <div className="space-y-1.5">
                      <div className="text-2xs text-faint">跨行业灵感示例（点击填入）</div>
                      <div className="grid grid-cols-2 gap-1.5">
                        {PROBLEM_EXAMPLES.map((ex) => (
                          <button
                            key={ex.label}
                            type="button"
                            className="rounded border bg-bg px-2 py-1.5 text-left text-2xs text-dim transition-colors hover:border-[var(--accent)] hover:text-fg"
                            onClick={() => setProblemPrompt(ex.text)}
                          >
                            {ex.label}
                          </button>
                        ))}
                      </div>
                    </div>

                    {blueprints.length > 0 && (
                      <div className="space-y-1.5" data-decision-blueprints-quick="">
                        <div className="flex items-center justify-between text-2xs text-faint">
                          <span>企业受管决策蓝图（一键套用已审公式）</span>
                          <span>{blueprints.length} 个</span>
                        </div>
                        <div className="grid grid-cols-1 gap-1.5">
                          {blueprints.slice(0, 4).map((bp) => (
                            <button
                              key={bp.blueprint_id}
                              type="button"
                              disabled={draftBusy || isEvalRunning}
                              data-decision-blueprint-btn={bp.blueprint_id}
                              className="flex items-center justify-between gap-2 rounded border bg-bg px-2.5 py-1.5 text-left text-2xs transition-colors hover:border-[var(--accent)] hover:bg-hover disabled:opacity-60"
                              onClick={() => void runDraftAndEvaluate('problem', false, { blueprintId: bp.blueprint_id })}
                            >
                              <span className="truncate font-medium text-fg">{bp.name}</span>
                              <span className="shrink-0 rounded border bg-panel px-1.5 py-0.5 text-faint">
                                {bp.industry}
                              </span>
                            </button>
                          ))}
                        </div>
                      </div>
                    )}

                    <div className="flex flex-wrap items-center justify-between gap-2 text-2xs text-dim">
                      <label className="inline-flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          className="accent-[var(--accent)]"
                          checked={shadowMode}
                          onChange={(e) => setShadowMode(e.target.checked)}
                        />
                        <span>影子模式（仅演练留痕）</span>
                      </label>
                      <span className="text-faint">先核对业务事实与假设，再执行仿真</span>
                    </div>

                    <button
                      type="button"
                      className="btn btn-sm btn-primary w-full justify-center"
                      disabled={draftBusy || isEvalRunning}
                      onClick={() => void runDraftAndEvaluate('problem', false)}
                      data-decision-problem-run=""
                    >
                      {draftBusy || isEvalRunning ? <Spinner size={12} /> : <Sparkles size={12} aria-hidden />}
                      {draftBusy ? '正在结合口径与语义生成决策模型…' : isEvalRunning ? '后台推演执行中…' : '智能建模并核对方案参数'}
                    </button>

                    {draftSummary && (
                      <div className="space-y-1 rounded border bg-bg p-2.5 text-2xs text-dim">
                        <div className="font-medium text-fg">已匹配模型：{draftSummary.archetypeLabel}</div>
                        {draftSummary.notes.map((n, i) => (
                          <div key={i}>· {n}</div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* ======== 入口 2：从真实数据 / 受管口径 / 本体 / 问数轮次出发 ======== */}
                {entryMode === 'data' && (
                  <div className="space-y-3" data-decision-data-entry="">
                    {turnIdParam && (
                      <div className="space-y-1 rounded border border-[var(--accent)]/40 bg-accent-soft/15 px-2.5 py-2 text-2xs text-fg">
                        <div className="font-medium">
                          已关联问数轮次（<span className="mono">{turnIdParam.slice(0, 10)}</span>）
                        </div>
                        {turnContext ? (
                          <div className="text-dim">
                            问题：「{turnContext.question}」· 已自动匹配 {turnContext.matched_metrics.length} 项口径、{turnContext.tables.length} 张表
                          </div>
                        ) : (
                          <div className="text-dim">将直接复用该轮实测数据与查询快照拟合分布。</div>
                        )}
                      </div>
                    )}

                    {/* 选择受管口径指标 */}
                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-2xs">
                        <span className="font-medium text-fg">1. 勾选受管口径指标（自动保留真实单位与波动）</span>
                        <span className="text-faint">已选 {dataPickMetrics.length} / {groundCatalog.metrics.length}</span>
                      </div>
                      {groundCatalog.metrics.length > 6 && (
                        <input
                          type="text"
                          aria-label="筛选受管口径指标"
                          className="field py-1 text-2xs"
                          placeholder="输入关键词快速筛选口径（如：客流、营收）…"
                          value={metricSearch}
                          onChange={(e) => setMetricSearch(e.target.value)}
                        />
                      )}
                      {groundCatalog.metrics.length === 0 ? (
                        <div className="rounded border bg-bg px-2.5 py-2 text-2xs text-faint">
                          暂无已启用受管口径，可前往「口径」页定义，或直接在下方选择数据表。
                        </div>
                      ) : (
                        <div className="max-h-28 space-y-1 overflow-y-auto rounded border bg-bg p-2 text-2xs">
                          {groundCatalog.metrics
                            .filter((m) => {
                              const kw = metricSearch.trim().toLowerCase()
                              if (!kw) return true
                              return m.name.toLowerCase().includes(kw) || m.key.toLowerCase().includes(kw)
                            })
                            .map((m) => {
                              const checked = dataPickMetrics.includes(m.key)
                              return (
                                <label key={m.key} className="flex cursor-pointer items-center justify-between gap-2 rounded px-1 py-0.5 hover:bg-hover">
                                  <span className="inline-flex min-w-0 items-center gap-1.5">
                                    <input
                                      type="checkbox"
                                      className="accent-[var(--accent)]"
                                      checked={checked}
                                      onChange={() =>
                                        setDataPickMetrics((prev) =>
                                          prev.includes(m.key) ? prev.filter((x) => x !== m.key) : [...prev, m.key],
                                        )
                                      }
                                    />
                                    <span className="truncate text-fg">{m.name}</span>
                                    {m.actionable === false && (
                                      <span
                                        className="shrink-0 rounded px-1 py-0.5 text-2xs"
                                        style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                                        title="系统审计或过程观测计数，默认不建议作为商业拉动目标"
                                      >
                                        系统观测
                                      </span>
                                    )}
                                  </span>
                                  <span className="shrink-0 text-faint">
                                    {m.unit ? `${m.unit} · ` : ''}
                                    <span className="mono">{m.key}</span>
                                  </span>
                                </label>
                              )
                            })}
                        </div>
                      )}
                    </div>

                    {/* 选择数据源 + 数据目录表 */}
                    <div className="space-y-1.5">
                      <div className="text-2xs font-medium text-fg">2. 选择数据源与业务表（自动抽样拟合分布）</div>
                      <div className="grid grid-cols-2 gap-1.5">
                        <select
                          aria-label="选择数据源"
                          className="field text-2xs"
                          value={dataPickDs}
                          onChange={(e) => {
                            setDataPickDs(e.target.value)
                            setDataPickTable('')
                          }}
                        >
                          <option value="">不选数据表</option>
                          {groundCatalog.datasources.map((ds) => (
                            <option key={ds.id} value={ds.name}>{ds.name}（{ds.tables.length} 表）</option>
                          ))}
                        </select>
                        <select
                          aria-label="选择物理表"
                          className="field text-2xs"
                          disabled={!dataPickDs}
                          value={dataPickTable}
                          onChange={(e) => setDataPickTable(e.target.value)}
                        >
                          <option value="">选择业务表</option>
                          {(groundCatalog.datasources.find((d) => d.name === dataPickDs)?.tables ?? []).map((t) => (
                            <option key={t.name} value={t.name}>
                              {t.name}{t.has_catalog ? ' · 已建目录' : ''}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>

                    {/* 选择业务实体（注入本体硬约束与 Stage 6 动作） */}
                    {groundCatalog.entities.length > 0 && (
                      <div className="space-y-1">
                        <div className="text-2xs font-medium text-fg">3. 关联标准业务实体（注入硬约束与写回动作）</div>
                        <div className="max-h-24 space-y-1 overflow-y-auto rounded border bg-bg p-2 text-2xs">
                          {groundCatalog.entities.map((ent) => {
                            const checked = dataPickEntities.includes(ent.key)
                            return (
                              <label key={ent.key} className="flex cursor-pointer items-center justify-between gap-2 rounded px-1 py-0.5 hover:bg-hover">
                                <span className="inline-flex min-w-0 items-center gap-1.5">
                                  <input
                                    type="checkbox"
                                    className="accent-[var(--accent)]"
                                    checked={checked}
                                    onChange={() =>
                                      setDataPickEntities((prev) =>
                                        prev.includes(ent.key) ? prev.filter((x) => x !== ent.key) : [...prev, ent.key],
                                      )
                                    }
                                  />
                                  <span className="truncate text-fg">{ent.label}</span>
                                </span>
                                <span className="shrink-0 text-faint">
                                  {ent.constraint_count} 约束 · {ent.action_count} 动作
                                </span>
                              </label>
                            )
                          })}
                        </div>
                      </div>
                    )}

                    <label className="block space-y-1">
                      <span className="text-2xs text-dim">决策目标与背景说明（可选）</span>
                      <input
                        type="text"
                        className="field text-xs"
                        placeholder="例如：基于近 60 天数据评估调价或预算调整方案"
                        value={problemPrompt}
                        onChange={(e) => setProblemPrompt(e.target.value)}
                      />
                    </label>

                    <div className="flex gap-2">
                      <button
                        type="button"
                        className="btn btn-sm btn-primary flex-1 justify-center"
                        disabled={draftBusy || isEvalRunning}
                        onClick={() => void runDraftAndEvaluate('data', false)}
                        data-decision-data-run=""
                      >
                        {draftBusy || isEvalRunning ? <Spinner size={12} /> : <Database size={12} aria-hidden />}
                        {draftBusy ? '正在读取实测数据构建模型…' : '生成决策模型并核对参数'}
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        disabled={draftBusy || isEvalRunning}
                        onClick={() => void runDraftAndEvaluate('data', true)}
                      >
                        直接推演
                      </button>
                    </div>
                  </div>
                )}

                {/* ======== 入口 3：模板与结构化表单（兼容全部通用与行业模板 + 可视化事实绑定器） ======== */}
                {entryMode === 'template' && (
                  <>
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-fg">求解模板与业务事实</span>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      className={clsx('btn btn-xs', devJsonMode ? 'btn-primary' : 'btn-ghost')}
                      onClick={() => {
                        if (!devJsonMode) {
                          setFactsJson(JSON.stringify(factsMapToPayload(factValues, selectedMethod?.fact_schema ?? []), null, 2))
                        }
                        setDevJsonMode((v) => !v)
                      }}
                      title="在业务语义表单与开发者 JSON 间切换"
                      data-decision-dev-json-toggle=""
                    >
                      <Code2 size={11} aria-hidden /> {devJsonMode ? '切回表单' : '开发者 JSON'}
                    </button>
                    <button type="button" className="btn btn-xs btn-ghost" onClick={() => void loadMethods()} disabled={methodsLoading} aria-label="刷新求解方法">
                      <RefreshCw size={11} aria-hidden />
                    </button>
                  </div>
                </div>

                {methodsErr != null && <ErrorState compact error={methodsErr} onRetry={() => void loadMethods()} />}

                {methodsLoading && methods.length === 0 ? (
                  <Skeleton rows={4} />
                ) : (
                  <label className="block space-y-1">
                    <span className="text-2xs text-dim">选择求解方法（含跨行业通用与垂直行业）</span>
                    <select
                      className="field text-xs"
                      aria-label="选择决策求解方法"
                      value={selectedMethodId}
                      onChange={(e) => switchMethod(e.target.value)}
                    >
                      <optgroup label="跨行业通用求解器">
                        {methods
                          .filter((m) => m.decision_domain.startsWith('general.'))
                          .map((m) => (
                            <option key={m.method_id} value={m.method_id}>
                              {m.title}（默认 {m.default_autonomy}）
                            </option>
                          ))}
                      </optgroup>
                      <optgroup label="商业与供应链垂直求解器">
                        {methods
                          .filter((m) => !m.decision_domain.startsWith('general.'))
                          .map((m) => (
                            <option key={m.method_id} value={m.method_id}>
                              {m.title}（默认 {m.default_autonomy}）
                            </option>
                          ))}
                      </optgroup>
                    </select>
                  </label>
                )}

                {selectedMethod && (
                  <div className="rounded border bg-bg p-2.5 text-2xs leading-relaxed text-dim">
                    <div>{selectedMethod.description}</div>
                    <div className="mt-1 text-faint">
                      审批角色：{selectedMethod.required_approver_role} · 策略版本：{selectedMethod.policy_version}
                    </div>
                  </div>
                )}

                {/* 企业受管决策蓝图库（支持团队固化沉淀与一键实例化） */}
                {blueprints.length > 0 && (
                  <details className="rounded border bg-bg px-2.5 py-2 text-2xs" open data-decision-blueprints-library="">
                    <summary className="cursor-pointer font-medium text-fg select-none">
                      企业受管决策蓝图库（{blueprints.length} 个）
                    </summary>
                    <div className="mt-2 space-y-1.5">
                      {blueprints.map((bp) => (
                        <div
                          key={bp.blueprint_id}
                          className="flex items-start justify-between gap-2 rounded-md border bg-panel px-2.5 py-2"
                        >
                          <div className="min-w-0 flex-1 space-y-0.5">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-medium text-fg">{bp.name}</span>
                              <span className="rounded border bg-bg px-1 py-0.5 text-faint">{bp.industry}</span>
                            </div>
                            {bp.description && <div className="line-clamp-2 text-faint">{bp.description}</div>}
                          </div>
                          <div className="flex shrink-0 items-center gap-1">
                            <button
                              type="button"
                              className="btn btn-xs btn-primary"
                              disabled={draftBusy}
                              onClick={() => void runDraftAndEvaluate('problem', false, { blueprintId: bp.blueprint_id })}
                            >
                              套用
                            </button>
                            {!bp.builtin && (
                              <button
                                type="button"
                                className="btn btn-xs btn-ghost text-[var(--st-failed)]"
                                aria-label={`删除蓝图 ${bp.name}`}
                                onClick={() => void handleDeleteBlueprint(bp)}
                              >
                                <Trash2 size={11} aria-hidden />
                              </button>
                            )}
                          </div>
                        </div>
                      ))}
                    </div>
                  </details>
                )}

                {/* 典型业务场景快捷载入 */}
                <details className="rounded border bg-bg px-2.5 py-2 text-2xs">
                  <summary className="cursor-pointer font-medium text-dim select-none">
                    快捷载入跨行业示例场景（{SCENARIO_PRESETS.length} 个）
                  </summary>
                  <div className="mt-2 grid grid-cols-1 gap-1.5">
                    {SCENARIO_PRESETS.map((p) => (
                      <button
                        key={p.id}
                        type="button"
                        data-decision-preset={p.id}
                        className="rounded-md border bg-panel px-2.5 py-1.5 text-left transition-colors hover:border-[var(--accent)] hover:bg-hover"
                        onClick={() => applyPreset(p)}
                      >
                        <div className="text-xs font-medium text-fg">{p.label}</div>
                        <div className="mt-0.5 text-2xs text-faint">{p.hint}</div>
                      </button>
                    ))}
                  </div>
                </details>

                <label className="block space-y-1">
                  <span className="text-2xs text-dim">业务触发事件说明</span>
                  <textarea
                    rows={2}
                    className="field text-xs"
                    placeholder="用一句话描述本次决策背景与客户/业务诉求…"
                    value={triggerEvent}
                    onChange={(e) => setTriggerEvent(e.target.value)}
                  />
                </label>

                <div className="grid grid-cols-2 gap-2">
                  <label className="block space-y-1">
                    <span className="text-2xs text-dim">自动化等级</span>
                    <select
                      className="field text-xs"
                      value={autonomyOverride}
                      onChange={(e) => setAutonomyOverride(e.target.value as AutonomyLevel | '')}
                    >
                      <option value="">跟随方法默认</option>
                      <option value="L1">L1（只读支持）</option>
                      <option value="L2">L2（人工审批）</option>
                      <option value="L3">L3（护栏自动）</option>
                    </select>
                  </label>
                  <div className="flex flex-col justify-end gap-1.5 pb-1 text-2xs text-dim">
                    <label className="inline-flex items-center gap-1.5">
                      <input
                        type="checkbox"
                        className="accent-[var(--accent)]"
                        checked={exploreSpace}
                        onChange={(e) => setExploreSpace(e.target.checked)}
                      />
                      <span>探索多目标均衡方案空间</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5">
                      <input
                        type="checkbox"
                        className="accent-[var(--accent)]"
                        checked={shadowMode}
                        onChange={(e) => setShadowMode(e.target.checked)}
                      />
                      <span>影子模式（仅演练）</span>
                    </label>
                  </div>
                </div>

                {/* 核心业务事实：结构化业务表单（默认）或开发者 JSON */}
                {!devJsonMode ? (
                  <div className="space-y-2.5" data-decision-structured-form="">
                    <div className="text-2xs font-medium text-dim">核心客观业务事实</div>
                    <div className="grid grid-cols-2 gap-2">
                      {(selectedMethod?.fact_schema ?? []).map((f) => (
                        <label key={f.key} className="block space-y-1">
                          <span className="flex items-center justify-between gap-1 text-2xs text-dim">
                            <span className="truncate font-medium text-fg">
                              {f.label}{f.required ? ' *' : ''}
                            </span>
                            {f.unit && <span className="shrink-0 text-faint">{f.unit}</span>}
                          </span>
                          <input
                            type={f.type === 'string' ? 'text' : 'number'}
                            step={f.step ?? (f.type === 'integer' ? 1 : 0.01)}
                            placeholder={f.default != null ? String(f.default) : ''}
                            title={f.source_hint ? `数据来源：${f.source_hint}` : undefined}
                            value={factValues[f.key] ?? ''}
                            onChange={(e) => setFactValues((prev) => ({ ...prev, [f.key]: e.target.value }))}
                            className="field mono text-xs"
                          />
                        </label>
                      ))}
                    </div>

                    {(selectedMethod?.policy_schema?.length ?? 0) > 0 && (
                      <details className="rounded border bg-bg px-2.5 py-2 text-2xs">
                        <summary className="cursor-pointer font-medium text-dim select-none">
                          高级策略红线覆盖（可选）
                        </summary>
                        <div className="mt-2 space-y-2">
                          {(selectedMethod?.policy_schema ?? []).map((pf) => {
                            const placeholder =
                              pf.default != null
                                ? pf.type === 'percent'
                                  ? `默认 ${(Number(pf.default) * 100).toFixed(0)}%`
                                  : `默认 ${String(pf.default)}`
                                : ''
                            return (
                              <label key={pf.key} className="block space-y-1">
                                <span className="flex items-center justify-between text-dim">
                                  <span>{pf.label}{pf.unit ? `（${pf.unit}）` : ''}</span>
                                  <span className="text-faint">{placeholder}</span>
                                </span>
                                <input
                                  type="number"
                                  step={pf.type === 'percent' ? 0.5 : (pf.step ?? 1)}
                                  placeholder={placeholder}
                                  value={policyValues[pf.key] ?? ''}
                                  onChange={(e) => setPolicyValues((prev) => ({ ...prev, [pf.key]: e.target.value }))}
                                  className="field mono text-xs"
                                />
                              </label>
                            )
                          })}
                        </div>
                      </details>
                    )}

                    {/* 可视化事实与本体绑定器（直接点选口径 / 实体 / 口径工作流，无需手敲 URI） */}
                    <details className="rounded border bg-bg px-2.5 py-2 text-2xs" data-decision-live-grounding="">
                      <summary className="cursor-pointer font-medium text-dim select-none">
                        可视化事实与本体绑定（口径 · 实体 · 数据目录校验）
                      </summary>
                      <div className="mt-2 space-y-2">
                        {groundCatalog.metrics.length > 0 && (
                          <div className="flex items-center gap-1">
                            <select
                              aria-label="选择受管口径"
                              className="field flex-1 text-2xs"
                              value={bindMetricKey}
                              onChange={(e) => setBindMetricKey(e.target.value)}
                            >
                              <option value="">选择受管口径…</option>
                              {groundCatalog.metrics.map((m) => (
                                <option key={m.key} value={m.key}>{m.name}（{m.key}）</option>
                              ))}
                            </select>
                            <select
                              aria-label="映射到事实字段"
                              className="field w-28 text-2xs"
                              value={bindFactTarget}
                              onChange={(e) => setBindFactTarget(e.target.value)}
                            >
                              <option value="">自动同名</option>
                              {(selectedMethod?.fact_schema ?? []).map((f) => (
                                <option key={f.key} value={f.key}>{f.label}</option>
                              ))}
                            </select>
                            <button
                              type="button"
                              className="btn btn-xs shrink-0"
                              disabled={!bindMetricKey}
                              onClick={() => {
                                appendContextRef(
                                  bindFactTarget
                                    ? `metric://${bindMetricKey}?fact=${bindFactTarget}`
                                    : `metric://${bindMetricKey}`,
                                )
                                setBindMetricKey('')
                              }}
                            >
                              <Plus size={11} aria-hidden />
                            </button>
                          </div>
                        )}
                        {groundCatalog.entities.length > 0 && (
                          <div className="flex items-center gap-1">
                            <select
                              aria-label="选择标准业务实体"
                              className="field flex-1 text-2xs"
                              value={bindEntityKey}
                              onChange={(e) => setBindEntityKey(e.target.value)}
                            >
                              <option value="">选择标准业务实体（注入约束与动作）…</option>
                              {groundCatalog.entities.map((ent) => (
                                <option key={ent.key} value={ent.key}>
                                  {ent.label}（{ent.constraint_count} 约束 / {ent.action_count} 动作）
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              className="btn btn-xs shrink-0"
                              disabled={!bindEntityKey}
                              onClick={() => {
                                appendContextRef(`entity://${bindEntityKey}`)
                                setBindEntityKey('')
                              }}
                            >
                              <Plus size={11} aria-hidden />
                            </button>
                          </div>
                        )}
                        {groundCatalog.caliber_workflows.length > 0 && (
                          <div className="flex items-center gap-1">
                            <select
                              aria-label="选择已发布口径工作流"
                              className="field flex-1 text-2xs"
                              value={bindCaliberId}
                              onChange={(e) => setBindCaliberId(e.target.value)}
                            >
                              <option value="">选择受管口径工作流…</option>
                              {groundCatalog.caliber_workflows.map((cw) => (
                                <option key={cw.workflow_id} value={cw.workflow_id}>
                                  {cw.name}（v{cw.published_version}）
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              className="btn btn-xs shrink-0"
                              disabled={!bindCaliberId}
                              onClick={() => {
                                appendContextRef(`caliber://${bindCaliberId}`)
                                setBindCaliberId('')
                              }}
                            >
                              <Plus size={11} aria-hidden />
                            </button>
                          </div>
                        )}
                        <textarea
                          rows={2}
                          className="field mono text-2xs"
                          placeholder={'已绑定引用列表（每行一条，支持 metric://、entity://、caliber://、sql://）'}
                          value={contextRefsText}
                          onChange={(e) => setContextRefsText(e.target.value)}
                        />
                        {lastCatalogDiags.length > 0 && (
                          <div className="space-y-0.5 rounded border border-[var(--warn)]/40 bg-panel p-2 text-2xs text-[var(--warn)]">
                            <div className="font-medium">数据目录语义防错提醒：</div>
                            {lastCatalogDiags.slice(0, 3).map((d, i) => (
                              <div key={i}>· [{d.code}] {d.message}</div>
                            ))}
                          </div>
                        )}
                        <button
                          type="button"
                          className="btn btn-xs w-full justify-center"
                          disabled={groundingBusy}
                          onClick={() => void handleGroundFacts()}
                          data-decision-ground-facts-btn=""
                        >
                          {groundingBusy ? <Spinner size={11} /> : <RefreshCw size={11} aria-hidden />} 从数据源、口径与本体拉取实时事实
                        </button>
                      </div>
                    </details>
                  </div>
                ) : (
                  <div className="space-y-2" data-decision-json-editor="">
                    <label className="block space-y-1">
                      <span className="text-2xs text-dim">客观业务事实快照（JSON）</span>
                      <textarea
                        rows={7}
                        className="field mono text-2xs"
                        value={factsJson}
                        onChange={(e) => setFactsJson(e.target.value)}
                      />
                    </label>
                    <label className="block space-y-1">
                      <span className="text-2xs text-dim">策略参数覆盖（JSON，可选）</span>
                      <textarea
                        rows={2}
                        className="field mono text-2xs"
                        value={policyJson}
                        onChange={(e) => setPolicyJson(e.target.value)}
                      />
                    </label>
                  </div>
                )}

                <div className="flex gap-2 pt-1">
                  <button
                    type="button"
                    className="btn btn-sm btn-primary flex-1 justify-center"
                    disabled={isEvalRunning}
                    onClick={() => void submitBackgroundEvaluate()}
                    data-decision-evaluate-stream=""
                  >
                    {isEvalRunning ? <Spinner size={12} /> : <Play size={12} aria-hidden />}
                    {isEvalRunning ? '后台推演执行中…' : `开始推演（${mcTrials.toLocaleString('zh-CN')} 次）`}
                  </button>
                  {isEvalRunning && (
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost text-[var(--st-failed)]"
                      onClick={() => void cancelActiveEvalJob()}
                    >
                      <Square size={11} aria-hidden /> 取消
                    </button>
                  )}
                </div>
                  </>
                )}
              </div>
            </aside>

            {/* 右侧三模式决策画布 */}
            <section className="min-w-0 flex-1 space-y-3">
              {/* 若当前尚无 output 但后台正在执行，直接展示实时七阶段步进进度条 */}
              {isEvalRunning && !output && (
                <DecisionStageStepper activeJob={activeEvalJob} onCancelJob={() => void cancelActiveEvalJob()} />
              )}

              {/* What-If 推演预览与基准对比操作栏 */}
              {isSimulatedPreview && output && (
                <div
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-2xs"
                  style={{ borderColor: 'color-mix(in srgb, var(--accent) 45%, var(--border))', background: 'var(--st-running-soft)' }}
                  data-decision-sim-preview-banner=""
                >
                  <span className="font-medium text-fg">
                    当前为参数假设试算预览（表格中蓝色小字显示基准原值）；可立即封存为正式决策单或还原基准。
                  </span>
                  <div className="flex items-center gap-1.5">
                    <button type="button" className="btn btn-xs btn-ghost" onClick={revertSimulation}>
                      <RotateCcw size={11} aria-hidden /> 还原基准
                    </button>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={busySaveSim}
                      onClick={() => void commitSimulatedAsOfficial()}
                      data-decision-save-sim=""
                    >
                      {busySaveSim ? <Spinner size={11} /> : <Save size={11} aria-hidden />} 封存为正式决策单
                    </button>
                  </div>
                </div>
              )}

              {/* 阶段 1 可决策性定界闸门卡（拦截纯查数/看总结或纯观测计数指标，引导明确行动议题或套用蓝图） */}
              {pendingFraming?.framing && !isEvalRunning && (
                <DecisionFramingCard
                  framing={pendingFraming.framing}
                  turnContext={pendingFraming.turn_context ?? turnContext}
                  blueprints={blueprints}
                  suggestedBlueprints={pendingFraming.suggested_blueprints ?? []}
                  busy={draftBusy}
                  onSubmitFramedProblem={(p, bpId) =>
                    void runDraftAndEvaluate(entryMode === 'data' ? 'data' : 'problem', false, {
                      problemOverride: p,
                      blueprintId: bpId,
                    })
                  }
                  onSelectBlueprint={(bpId) =>
                    void runDraftAndEvaluate(entryMode === 'data' ? 'data' : 'problem', false, {
                      problemOverride: '',
                      blueprintId: bpId,
                    })
                  }
                  onForceDraft={() =>
                    void runDraftAndEvaluate(entryMode === 'data' ? 'data' : 'problem', false, {
                      forceDraft: true,
                    })
                  }
                  onClose={() => setPendingFraming(null)}
                />
              )}

              {/* 可视化模型草案核对卡（先核对真实事实与参考假设，再交由确定性引擎执行十万级仿真） */}
              {pendingDraft && !isEvalRunning && (
                <DecisionDraftCard
                  draft={pendingDraft}
                  turnContext={turnContext}
                  editableFacts={draftEditableFacts}
                  editablePolicy={draftEditablePolicy}
                  editableOptions={draftEditableOptions}
                  mcTrials={mcTrials}
                  running={isEvalRunning}
                  assumptionsAttested={draftAssumptionsAttested}
                  allowNegativeRoiSubsidy={draftAllowNegativeRoi}
                  onChangeAssumptionsAttested={setDraftAssumptionsAttested}
                  onChangeAllowNegativeRoiSubsidy={setDraftAllowNegativeRoi}
                  onChangeFactValue={updateDraftFactValue}
                  onChangePolicyValue={updateDraftPolicyValue}
                  onChangeOptionSummary={updateDraftOptionSummary}
                  onRunConfirmed={() => void confirmAndRunDraft()}
                  onClose={() => setPendingDraft(null)}
                />
              )}

              {output ? (
                <DecisionSurface
                  output={output}
                  baselineOutput={isSimulatedPreview ? baselineOutput : null}
                  triggerTitle={currentTriggerTitle}
                  method={activeOutputMethod}
                  activeJob={activeEvalJob}
                  hasExecuted={Boolean(execResult && (execResult.state === 'approved_and_executed' || execResult.state === 'auto_executed_l3'))}
                  hasOutcome={Boolean(activeLog?.outcome)}
                  mode={surfaceMode}
                  onModeChange={setSurfaceMode}
                  roleProfile={roleProfile}
                  onRoleProfileChange={setRoleProfile}
                  execResult={execResult}
                  busySimulate={busySimulate}
                  busyExecute={busyExecute}
                  onCancelJob={() => void cancelActiveEvalJob()}
                  onSimulate={(p) => void handleSimulate(p)}
                  onExecute={(p) => void handleExecute(p)}
                  onSupplyMissingFacts={handleSupplyMissingFacts}
                  onApplyMinimalFix={handleApplyMinimalFix}
                  onRollback={(p) => void handleRollback(p)}
                  onSolidifyBlueprint={isBuilder ? () => void handleSolidifyBlueprint() : undefined}
                  busySolidify={busySolidify}
                />
              ) : !isEvalRunning && !pendingDraft && !pendingFraming ? (
                turnContext && turnContext.framing_preview?.status === 'needs_framing' ? (
                  <DecisionFramingCard
                    framing={turnContext.framing_preview}
                    turnContext={turnContext}
                    blueprints={blueprints}
                    busy={draftBusy}
                    onSubmitFramedProblem={(p, bpId) =>
                      void runDraftAndEvaluate('data', false, { problemOverride: p, blueprintId: bpId })
                    }
                    onSelectBlueprint={(bpId) =>
                      void runDraftAndEvaluate('data', false, { problemOverride: '', blueprintId: bpId })
                    }
                    onForceDraft={() =>
                      void runDraftAndEvaluate('data', false, { forceDraft: true })
                    }
                  />
                ) : turnContext ? (
                  <div className="space-y-4 rounded-lg border border-[var(--accent)]/35 bg-panel p-6 text-xs" data-decision-turn-onboarding="">
                    <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-3">
                      <div className="space-y-1">
                        <div className="inline-flex items-center gap-1.5 text-sm font-semibold text-fg">
                          <Database size={16} className="text-[var(--accent)]" aria-hidden />
                          已载入问数实测数据，准备生成决策模型
                        </div>
                        <div className="text-2xs text-dim">
                          问数原问题：「{turnContext.question}」
                        </div>
                      </div>
                      <span className="rounded-full bg-[var(--st-done-soft)] px-2 py-0.5 text-2xs font-medium text-[var(--st-done)]">
                        已提取 {turnContext.query_count} 条实测查询
                      </span>
                    </div>
                    {turnContext.answer_excerpt && (
                      <div className="rounded-md border bg-bg px-3 py-2.5 leading-relaxed text-dim">
                        {turnContext.answer_excerpt}
                      </div>
                    )}
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <div className="rounded-md border bg-bg p-2.5 text-2xs">
                        <div className="font-medium text-fg">已自动预选数据资产</div>
                        <div className="mt-1 text-dim">
                          口径：{turnContext.matched_metrics.length > 0 ? turnContext.matched_metrics.map((m) => `${m.name}${m.unit ? `（${m.unit}）` : ''}`).join('、') : '按本轮实测列自动建模'}
                        </div>
                        <div className="mt-0.5 text-dim">
                          数据表：{turnContext.tables.length > 0 ? turnContext.tables.join('、') : '使用本轮查询快照'}
                        </div>
                      </div>
                      <div className="rounded-md border bg-bg p-2.5 text-2xs">
                        <div className="font-medium text-fg">本轮实测关键数值</div>
                        <div className="mt-1 space-y-0.5 text-dim">
                          {turnContext.numeric_highlights.length > 0 ? (
                            turnContext.numeric_highlights.slice(0, 3).map((h, i) => (
                              <div key={i}>
                                · {h.column}：最新 <span className="tnum font-medium text-fg">{h.latest.toLocaleString('zh-CN')}</span>（均值 {h.mean.toLocaleString('zh-CN')}）
                              </div>
                            ))
                          ) : (
                            <div>将结合文字结论与已选口径构建方案对比</div>
                          )}
                        </div>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                      <span className="text-2xs text-dim">
                        系统将保留真实业务单位，先展示可编辑的「模型草案核对卡」供你确认假设，绝不静默乱套无关行业模板。
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        disabled={draftBusy}
                        onClick={() => void runDraftAndEvaluate('data', false)}
                        data-decision-turn-start-draft=""
                      >
                        {draftBusy ? <Spinner size={12} /> : <Sparkles size={12} aria-hidden />}
                        {draftBusy ? '正在生成决策模型…' : '基于本轮问数生成决策模型（先核对再推演）'}
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="rounded-lg border bg-panel p-8">
                    <EmptyState
                      icon={<Scale size={22} />}
                      title={
                        entryMode === 'problem'
                          ? '从任意业务问题出发，三步完成确定性决策推演'
                          : entryMode === 'data'
                            ? '从受管口径或业务数据表出发，用真实波动拟合风险分布'
                            : `已选求解方法：${selectedMethod?.title || '跨行业通用求解器'}`
                      }
                      body={
                        entryMode === 'problem'
                          ? '① 在左侧输入你的业务问题（或点选跨行业示例） → ② 系统结合工作区真实口径生成可编辑的「模型草案核对卡」 → ③ 确认参数后由确定性引擎完成十万级情景推演与审批留痕。'
                          : entryMode === 'data'
                            ? '① 在左侧勾选受管口径或选择数据表 → ② 系统自动读取真实历史均值与波动率（保留原单位） → ③ 核对业务假设后执行十万级情景推演。'
                            : '核对左侧结构化业务事实与红线策略后，即可按当前所选求解方法启动后台七阶段评估与多情景压测。'
                      }
                      action={
                        entryMode === 'template' ? (
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            onClick={() => void submitBackgroundEvaluate()}
                          >
                            <Play size={12} aria-hidden /> 按当前所选模板开始推演
                          </button>
                        ) : entryMode === 'problem' ? (
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            disabled={draftBusy}
                            onClick={() => {
                              if (!problemPrompt.trim()) {
                                setProblemPrompt(PROBLEM_EXAMPLES[0].text)
                                toast.info('已为你填入示例问题，可修改后点击生成决策模型')
                                return
                              }
                              void runDraftAndEvaluate('problem', false)
                            }}
                          >
                            {draftBusy ? <Spinner size={12} /> : <Sparkles size={12} aria-hidden />}
                            {problemPrompt.trim() ? '为当前问题生成决策模型' : '填入示例问题开始体验'}
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            disabled={draftBusy}
                            onClick={() => void runDraftAndEvaluate('data', false)}
                          >
                            {draftBusy ? <Spinner size={12} /> : <Database size={12} aria-hidden />}
                            基于已选数据生成决策模型
                          </button>
                        )
                      }
                    />
                  </div>
                )
              ) : null}
            </section>
          </div>
        )}

        {/* ==================== Tab 2：审批签字视图 ==================== */}
        {tab === 'approval' && (
          <div className="mx-auto flex w-full max-w-[1600px] flex-col gap-4 lg:flex-row lg:items-start">
            {isBuilder && (
              <aside className="min-w-0 w-full shrink-0 space-y-2.5 lg:w-[360px]">
                <div className="flex items-center justify-between">
                  <h2 className="text-xs font-semibold text-fg">待签批与历史决策（{filteredLogs.length}）</h2>
                  <button type="button" className="btn btn-xs btn-ghost" onClick={() => void loadLogsAndCalibration()} disabled={logsLoading}>
                    <RefreshCw size={11} aria-hidden /> 刷新
                  </button>
                </div>
                <div className="relative">
                  <Search size={12} className="pointer-events-none absolute left-2.5 top-2.5 text-faint" aria-hidden />
                  <input
                    className="field pl-7 text-xs"
                    placeholder="搜索业务事件、方法名或编号…"
                    value={logSearch}
                    onChange={(e) => setLogSearch(e.target.value)}
                  />
                </div>
                <div className="flex flex-wrap gap-1 text-2xs">
                  {(
                    [
                      { key: 'all', label: '全部' },
                      { key: 'pending', label: '待签批' },
                      { key: 'recommended', label: '已推荐' },
                      { key: 'needs_input', label: '待补数' },
                      { key: 'refused', label: '已拒答' },
                    ] as const
                  ).map((f) => (
                    <button
                      key={f.key}
                      type="button"
                      onClick={() => setLogFilter(f.key)}
                      className={clsx(
                        'rounded border px-2 py-0.5 transition-colors',
                        logFilter === f.key ? 'border-[var(--accent)] bg-accent-soft font-medium text-[var(--accent)]' : 'bg-panel text-dim hover:text-fg',
                      )}
                    >
                      {f.label}
                    </button>
                  ))}
                </div>
                {logsLoading && logs.length === 0 ? (
                  <Skeleton rows={5} />
                ) : filteredLogs.length === 0 ? (
                  <div className="rounded-lg border bg-panel p-4 text-xs text-faint">
                    没有符合条件的决策记录。
                  </div>
                ) : (
                  <div className="max-h-[68vh] space-y-1.5 overflow-y-auto pr-0.5">
                    {filteredLogs.map((rec) => {
                      const sm = DECISION_STATUS_META[rec.status]
                      const em = rec.execution_state ? EXECUTION_STATE_META[rec.execution_state as keyof typeof EXECUTION_STATE_META] : null
                      const isActive = output?.decision_id === rec.decision_id
                      const mTitle = rec.method_id ? methodById.get(rec.method_id)?.title : null
                      return (
                        <button
                          key={rec.decision_id}
                          type="button"
                          onClick={() => void openLogDetail(rec, 'approval')}
                          className={clsx(
                            'w-full rounded-lg border p-2.5 text-left text-xs transition-colors',
                            isActive ? 'border-[var(--accent)] bg-accent-soft/30' : 'bg-panel hover:bg-hover',
                          )}
                        >
                          <div className="flex items-start justify-between gap-2">
                            <span className="line-clamp-2 font-medium leading-snug text-fg">
                              {renderLogTitle(rec)}
                            </span>
                            <span className="shrink-0 rounded px-1.5 py-0.5 text-2xs font-medium" style={{ color: sm?.color, background: sm?.bg }}>
                              {sm?.label ?? rec.status}
                            </span>
                          </div>
                          <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-2xs text-faint">
                            <span>{mTitle || rec.decision_domain}</span>
                            <span>·</span>
                            <span>{rec.autonomy_level}</span>
                            {em && (
                              <span className="rounded px-1.5 py-0.5" style={{ color: em.color, background: em.bg }}>
                                {em.label}
                              </span>
                            )}
                            <span className="ml-auto">{formatRelative(rec.created_at)}</span>
                          </div>
                        </button>
                      )
                    })}
                  </div>
                )}
              </aside>
            )}
            <section className="min-w-0 flex-1 space-y-3">
              {!isBuilder && activeLog?.assigned_task_id && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--accent)]/40 bg-accent-soft/20 px-3.5 py-2.5 text-xs">
                  <span className="text-fg">
                    当前正在查阅分配给您的决策证据详情，如需正式签批请返回待办审批单。
                  </span>
                  <Link
                    to={`/apps/inbox/${activeLog.assigned_task_id}`}
                    className="btn btn-xs btn-primary shrink-0"
                  >
                    前往审批待办单签字 →
                  </Link>
                </div>
              )}
              {output ? (
                <DecisionSurface
                  output={output}
                  triggerTitle={currentTriggerTitle}
                  method={activeOutputMethod}
                  hasExecuted={Boolean(execResult && (execResult.state === 'approved_and_executed' || execResult.state === 'auto_executed_l3'))}
                  hasOutcome={Boolean(activeLog?.outcome)}
                  mode="approval"
                  execResult={execResult}
                  busyExecute={busyExecute}
                  canAccessProof={isBuilder}
                  onExecute={isBuilder ? (p) => void handleExecute(p) : undefined}
                  onRollback={isBuilder ? (p) => void handleRollback(p) : undefined}
                />
              ) : (
                <div className="rounded-lg border bg-panel p-8">
                  <EmptyState
                    icon={<UserCheck size={20} />}
                    title="请选择一条决策进行一屏签批"
                    body="审批签字视图仅突出业务结论、核心指标对比、防篡改证据核验与分级签批操作。"
                  />
                </div>
              )}
            </section>
          </div>
        )}

        {/* ==================== Tab 3：台账与策略回放 ==================== */}
        {tab === 'audit' && isBuilder && (
          <div className="mx-auto max-w-[1600px] space-y-4">
            <div className="grid gap-4 lg:grid-cols-12">
              {/* 决策台账表 */}
              <div className="space-y-2.5 rounded-lg border bg-panel p-3.5 lg:col-span-7">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="shrink-0 text-xs font-semibold text-fg">决策闭环追踪台账（{filteredLogs.length}）</h2>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="relative w-44 sm:w-52">
                      <Search size={11} className="pointer-events-none absolute left-2 top-2 text-faint" aria-hidden />
                      <input
                        className="field w-full py-1 pl-6 text-2xs"
                        placeholder="筛选标题或编号…"
                        value={logSearch}
                        onChange={(e) => setLogSearch(e.target.value)}
                      />
                    </div>
                    <select
                      className="field w-auto shrink-0 py-1 text-2xs"
                      aria-label="按状态筛选决策台账"
                      value={logFilter}
                      onChange={(e) => setLogFilter(e.target.value as LogFilter)}
                    >
                      <option value="all">全部状态</option>
                      <option value="pending">待签批</option>
                      <option value="needs_outcome">待回填实际结果</option>
                      <option value="drifted">偏差预警</option>
                      <option value="refused">已拒答</option>
                    </select>
                    <button type="button" className="btn btn-xs btn-ghost" onClick={() => void loadLogsAndCalibration()} disabled={logsLoading}>
                      <RefreshCw size={11} aria-hidden />
                    </button>
                  </div>
                </div>

                {filteredLogs.length === 0 ? (
                  <p className="rounded border border-dashed bg-bg p-4 text-center text-xs text-faint">尚无符合条件的决策日志记录。</p>
                ) : (
                  <div tabIndex={0} role="region" aria-label="决策历史台账" className="overflow-x-auto rounded border">
                    <table className="w-full min-w-[560px] border-separate border-spacing-0 text-left text-2xs">
                      <thead className="bg-elev text-dim">
                        <tr>
                          <th className="border-b px-2.5 py-2 font-medium">决策事项</th>
                          <th className="border-b px-2 py-2 font-medium">评估状态</th>
                          <th className="border-b px-2 py-2 font-medium">执行状态</th>
                          <th className="border-b px-2 py-2 font-medium">阶段七复盘</th>
                          <th className="border-b px-2 py-2 text-right font-medium">操作</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y">
                        {filteredLogs.map((rec) => {
                          const sm = DECISION_STATUS_META[rec.status]
                          const em = rec.execution_state ? EXECUTION_STATE_META[rec.execution_state as keyof typeof EXECUTION_STATE_META] : null
                          return (
                            <tr key={rec.decision_id} className="hover:bg-hover/60">
                              <td className="px-2.5 py-2">
                                <div className="max-w-[240px] truncate font-medium text-fg" title={renderLogTitle(rec)}>
                                  {renderLogTitle(rec)}
                                </div>
                                <div className="mt-0.5 flex items-center gap-1.5 text-faint">
                                  <span className="mono">{rec.decision_id}</span>
                                  <span>·</span>
                                  <span>{formatRelative(rec.created_at)}</span>
                                </div>
                              </td>
                              <td className="px-2 py-2 whitespace-nowrap">
                                <span className="rounded px-1.5 py-0.5 font-medium" style={{ color: sm?.color, background: sm?.bg }}>
                                  {sm?.label ?? rec.status}
                                </span>
                              </td>
                              <td className="px-2 py-2 whitespace-nowrap">
                                {em ? (
                                  <span className="rounded px-1.5 py-0.5 font-medium" style={{ color: em.color, background: em.bg }}>
                                    {em.label}
                                  </span>
                                ) : (
                                  <span className="text-faint">待发起执行</span>
                                )}
                              </td>
                              <td className="px-2 py-2 whitespace-nowrap text-dim">
                                {rec.drift_report ? (
                                  <span style={{ color: rec.drift_report.drifted ? 'var(--st-failed)' : 'var(--st-done)' }}>
                                    最大偏差 {(rec.drift_report.max_abs_relative_drift * 100).toFixed(1)}%
                                  </span>
                                ) : (
                                  <span className="text-faint">待回填</span>
                                )}
                              </td>
                              <td className="px-2 py-2 text-right whitespace-nowrap">
                                <button
                                  type="button"
                                  className="btn btn-xs"
                                  onClick={() => void openLogDetail(rec, 'audit')}
                                >
                                  详情
                                </button>
                              </td>
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {/* 右侧：结构化 Stage 7 结果回填 + 校准提案与改选归因 */}
              <div className="space-y-4 lg:col-span-5">
                <div className="space-y-2.5 rounded-lg border bg-panel p-3.5 text-xs">
                  <div className="font-semibold text-fg">
                    阶段七事后结果回填与偏差分析
                  </div>
                  {!activeLog?.output ? (
                    <p className="text-2xs text-faint">请在左侧台账点击「详情」选中一条已评估决策后回填真实业务指标。</p>
                  ) : (
                    <>
                      <div className="rounded border bg-elev px-2.5 py-1.5 text-2xs text-dim">
                        当前复盘：<span className="font-medium text-fg">{renderLogTitle(activeLog)}</span>
                      </div>
                      <div className="grid gap-2 sm:grid-cols-2">
                        {resolveMetricSpecs(activeLog.output).map((m) => {
                          const chosenOpt = activeLog.output?.options.find(
                            (o) => o.option_id === (activeLog.selected_option_id || activeLog.output?.recommended_option_id),
                          )
                          const pred = chosenOpt?.projected_metrics?.[m.key]
                          return (
                            <label key={m.key} className="block space-y-1 rounded border bg-bg p-2 text-2xs">
                              <div className="flex items-center justify-between gap-1">
                                <span className="font-medium text-fg">
                                  {m.label}{m.format === 'percent' ? '（%）' : m.format === 'currency_cny' ? '（元）' : ''}
                                </span>
                                <span className="tnum text-faint">预测 {formatDecisionMetric(pred, m.format)}</span>
                              </div>
                              <input
                                type="number"
                                step={m.format === 'percent' ? 0.1 : 1}
                                value={outcomeFields[m.key] ?? ''}
                                onChange={(e) => setOutcomeFields((prev) => ({ ...prev, [m.key]: e.target.value }))}
                                className="field mono text-xs"
                              />
                            </label>
                          )
                        })}
                      </div>
                      <input
                        className="field text-xs"
                        placeholder="复盘备注（例如：周末加班工时略高于预期）"
                        value={outcomeNote}
                        onChange={(e) => setOutcomeNote(e.target.value)}
                      />
                      <div className="flex justify-end">
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={outcomeBusy}
                          onClick={() => void submitStructuredOutcome()}
                          data-decision-outcome-submit=""
                        >
                          {outcomeBusy ? <Spinner size={12} /> : <CheckCircle2 size={12} aria-hidden />} 回填结果并测算偏差
                        </button>
                      </div>
                      {activeLog.drift_report && (
                        <div className="space-y-1.5 rounded border bg-bg p-2.5 text-2xs">
                          <div className="font-medium" style={{ color: activeLog.drift_report.drifted ? 'var(--st-failed)' : 'var(--st-done)' }}>
                            {activeLog.drift_report.drifted ? '预测偏差超出告警阈值，建议启动校准' : '预测偏差在可接受范围内'}
                            （最大相对偏差 {(activeLog.drift_report.max_abs_relative_drift * 100).toFixed(1)}%）
                          </div>
                          {Object.keys(activeLog.drift_report.metric_drifts ?? {}).length > 0 && (
                            <table className="w-full text-left">
                              <thead className="text-faint">
                                <tr>
                                  <th className="py-1 font-normal">指标</th>
                                  <th className="py-1 text-right font-normal">事前预测</th>
                                  <th className="py-1 text-right font-normal">事后实测</th>
                                  <th className="py-1 text-right font-normal">相对偏差</th>
                                </tr>
                              </thead>
                              <tbody className="tnum divide-y">
                                {Object.entries(activeLog.drift_report.metric_drifts).map(([k, d]) => {
                                  const spec = resolveMetricSpecs(activeLog.output!).find((x) => x.key === k)
                                  const rel = (d as Record<string, number | null>).relative_drift ?? (d as Record<string, number | null>).rel_diff
                                  return (
                                    <tr key={k}>
                                      <td className="py-1 text-fg">{spec?.label || k}</td>
                                      <td className="py-1 text-right text-dim">{formatDecisionMetric(d.projected, spec?.format)}</td>
                                      <td className="py-1 text-right text-fg">{formatDecisionMetric(d.actual, spec?.format)}</td>
                                      <td className="py-1 text-right text-dim">{rel != null ? `${(rel * 100).toFixed(1)}%` : '—'}</td>
                                    </tr>
                                  )
                                })}
                              </tbody>
                            </table>
                          )}
                        </div>
                      )}
                    </>
                  )}
                </div>

                {/* 闭环校准与改选归因统计 */}
                <div className="space-y-2.5 rounded-lg border bg-panel p-3.5 text-xs" data-decision-calibration-panel="">
                  <div className="flex flex-wrap items-center justify-between gap-1">
                    <span className="font-semibold text-fg">闭环校准建议（需人工审批生效）</span>
                    <span className="tnum text-2xs text-faint">
                      已分析 {calibration?.total_decisions ?? calibration?.analyzed_decisions ?? 0} 笔
                      {calibration?.total_executed != null ? ` · 已执行 ${calibration.total_executed} 笔` : ''}
                      {calibration?.total_drifted ? ` · 偏差 ${calibration.total_drifted} 笔` : ''}
                    </span>
                  </div>

                  {calibration?.override_breakdown && Object.keys(calibration.override_breakdown).length > 0 && (
                    <div className="space-y-1 rounded border bg-bg p-2 text-2xs">
                      <div className="font-medium text-dim">人工改选归因分布</div>
                      {Object.entries(calibration.override_breakdown).map(([rawCode, cnt]) => {
                        const code = rawCode.includes(':') ? rawCode.split(':').pop() || rawCode : rawCode
                        const label = OVERRIDE_REASONS.find((r) => r.code === code)?.label || code
                        return (
                          <div key={rawCode} className="flex items-center justify-between gap-2 text-dim">
                            <span>{label}</span>
                            <span className="tnum font-medium text-fg">{cnt} 次</span>
                          </div>
                        )
                      })}
                    </div>
                  )}

                  {!calibration || calibration.proposals.length === 0 ? (
                    <p className="text-2xs text-faint">当前暂无达到阈值的改选聚集或偏差校准提案。</p>
                  ) : (
                    <div className="space-y-2">
                      {calibration.proposals.map((p) => (
                        <div key={p.proposal_id} className="space-y-1.5 rounded border bg-bg p-2.5 text-2xs">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-semibold text-fg">{p.title}</span>
                            <span className="chip">证据 {p.evidence_count} 笔</span>
                          </div>
                          <p className="leading-relaxed text-dim">{p.summary}</p>
                          <div className="flex justify-end">
                            <button
                              type="button"
                              className="btn btn-xs"
                              onClick={() => void runBackgroundPolicyReplay(p.suggested_change)}
                            >
                              在回放沙箱中验算
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>

            {/* 护栏 #4：后台历史策略回放沙箱 */}
            <div className="space-y-3 rounded-lg border bg-panel p-3.5 text-xs" data-decision-replay-sandbox="">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-semibold text-fg">历史策略回放沙箱（后台异步验算）</h2>
                  <p className="text-2xs text-dim">
                    调整候选策略红线并在后台批量复算历史封存快照，量化方案翻转率与拦截亏损单收益。
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {(selectedMethod?.policy_schema ?? []).slice(0, 2).map((pf) => (
                    <label key={pf.key} className="inline-flex items-center gap-1.5 text-2xs text-dim">
                      <span>{pf.label}{pf.unit ? `（${pf.unit}）` : ''}：</span>
                      <input
                        type="number"
                        step={pf.type === 'percent' ? 0.5 : (pf.step ?? 1)}
                        className="field mono w-20 text-xs"
                        placeholder={pf.default != null ? (pf.type === 'percent' ? String(Number(pf.default) * 100) : String(pf.default)) : ''}
                        value={replayPolicyInputs[pf.key] ?? ''}
                        onChange={(e) => setReplayPolicyInputs((prev) => ({ ...prev, [pf.key]: e.target.value }))}
                      />
                    </label>
                  ))}
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={isReplayRunning}
                    onClick={() => void runBackgroundPolicyReplay()}
                    data-decision-replay-run=""
                  >
                    {isReplayRunning ? <Spinner size={12} /> : <Layers size={12} aria-hidden />}
                    {isReplayRunning ? '后台回放中…' : '运行历史策略回放'}
                  </button>
                  {isReplayRunning && activeReplayJob && (
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost text-[var(--st-failed)]"
                      onClick={() => {
                        void api.harness
                          .cancelDecisionJob(activeReplayJob.job_id)
                          .then((updated) => {
                            setActiveReplayJob(updated)
                            upsertBgJob(updated)
                            toast.info('已取消后台策略回放')
                          })
                          .catch((e) => toast.error(e))
                      }}
                    >
                      <Square size={11} aria-hidden /> 取消
                    </button>
                  )}
                </div>
              </div>

              {isReplayRunning && activeReplayJob && (
                <div className="space-y-1 rounded border bg-elev p-2.5 text-2xs" data-decision-replay-progress="">
                  <div className="flex items-center justify-between gap-2 text-fg">
                    <span>{activeReplayJob.phase}</span>
                    <span className="tnum font-medium">{activeReplayJob.progress_pct}%</span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-hover">
                    <div
                      className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-300"
                      style={{ width: `${Math.max(8, activeReplayJob.progress_pct)}%` }}
                    />
                  </div>
                </div>
              )}

              {replayReport && (
                <div className="space-y-3 rounded border bg-bg p-3 text-2xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-medium text-fg">回放结果摘要（编号：{replayReport.replay_id}）</span>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={publishingPolicy}
                      onClick={() => void handlePublishReplayedPolicy()}
                      data-decision-policy-publish=""
                    >
                      {publishingPolicy ? <Spinner size={11} /> : <CheckCircle2 size={11} aria-hidden />} 一键发布为新策略版本
                    </button>
                  </div>
                  <div className="grid gap-2 sm:grid-cols-4">
                    <div className="rounded border bg-panel p-2">
                      <div className="text-faint">复算历史样本</div>
                      <div className="tnum mt-0.5 text-sm font-semibold text-fg">{replayReport.cases_evaluated} 笔</div>
                    </div>
                    <div className="rounded border bg-panel p-2">
                      <div className="text-faint">方案翻转笔数</div>
                      <div className="tnum mt-0.5 text-sm font-semibold text-fg">{replayReport.cases_changed} 笔</div>
                    </div>
                    <div className="rounded border bg-panel p-2">
                      <div className="text-faint">翻转比例</div>
                      <div className="tnum mt-0.5 text-sm font-semibold text-fg">{(replayReport.flip_rate * 100).toFixed(1)}%</div>
                    </div>
                    <div className="rounded border bg-panel p-2">
                      <div className="text-faint">新拦截亏损单</div>
                      <div className="tnum mt-0.5 text-sm font-semibold text-[var(--st-done)]">
                        {replayReport.newly_blocked_loss_cases} 笔
                      </div>
                    </div>
                  </div>

                  {replayReport.cases.length > 0 && (
                    <div className="overflow-x-auto rounded border bg-panel">
                      <table className="w-full min-w-[480px] text-left text-2xs">
                        <thead className="bg-elev text-dim">
                          <tr>
                            <th className="border-b px-2.5 py-1.5 font-medium">历史决策</th>
                            <th className="border-b px-2 py-1.5 font-medium">原结论 → 新结论</th>
                            <th className="border-b px-2 py-1.5 font-medium">推荐方案变化</th>
                            <th className="border-b px-2 py-1.5 text-right font-medium">是否翻转</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y">
                          {replayReport.cases.slice(0, 20).map((c) => (
                            <tr key={c.decision_id} className="hover:bg-hover/60">
                              <td className="px-2.5 py-1.5">
                                <Link to={`/decisions/${encodeURIComponent(c.decision_id)}`} className="mono text-[var(--accent)] hover:underline">
                                  {c.decision_id}
                                </Link>
                              </td>
                              <td className="px-2 py-1.5 text-dim">
                                {DECISION_STATUS_META[c.original_status]?.label ?? c.original_status} → {DECISION_STATUS_META[c.replayed_status]?.label ?? c.replayed_status}
                              </td>
                              <td className="mono px-2 py-1.5 text-fg">
                                {c.original_recommended || '无'} → {c.replayed_recommended || '无'}
                              </td>
                              <td className="px-2 py-1.5 text-right">
                                {c.changed ? (
                                  <span className="rounded px-1.5 py-0.5 font-medium" style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}>
                                    已翻转
                                  </span>
                                ) : (
                                  <span className="text-faint">保持不变</span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              )}

              {policyVersions.length > 0 && (
                <div className="space-y-1.5 rounded border bg-bg p-2.5 text-2xs" data-decision-policy-versions="">
                  <div className="font-medium text-fg">已发布版本化决策策略（{policyVersions.length}）</div>
                  <div className="space-y-1">
                    {policyVersions.slice(0, 6).map((pv) => (
                      <div key={`${pv.method_id}:${pv.policy_version}`} className="flex flex-wrap items-center justify-between gap-2 rounded border bg-panel px-2.5 py-1.5">
                        <div className="min-w-0">
                          <span className="mono font-semibold text-fg">{pv.policy_version}</span>
                          <span className="ml-1.5 text-dim">{pv.method_id}</span>
                          {pv.active && (
                            <span className="ml-1.5 rounded bg-[var(--st-done-soft)] px-1.5 py-0.5 font-medium text-[var(--st-done)]">
                              生效中
                            </span>
                          )}
                          {pv.note && <div className="mt-0.5 truncate text-faint">{pv.note}</div>}
                        </div>
                        {!pv.active && (
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            disabled={publishingPolicy}
                            onClick={() => void handleRollbackPolicy(pv.method_id, pv.policy_version)}
                          >
                            回滚至此版本
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>

            {output && activeLog && (
              <DecisionSurface
                output={output}
                triggerTitle={currentTriggerTitle}
                method={activeOutputMethod}
                hasExecuted={Boolean(activeLog.execution_state === 'approved_and_executed' || activeLog.execution_state === 'auto_executed_l3')}
                hasOutcome={Boolean(activeLog.outcome)}
                mode="audit"
                execResult={execResult}
              />
            )}
          </div>
        )}

        {/* ==================== Tab 4：资源占坑与事件触发 ==================== */}
        {tab === 'ops' && isBuilder && (
          <div className="mx-auto grid max-w-[1600px] gap-4 lg:grid-cols-12">
            {/* 护栏 #2：跨决策软占坑台账 */}
            <section className="space-y-3 rounded-lg border bg-panel p-3.5 text-xs lg:col-span-5" data-decision-reservations-panel="">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="font-semibold text-fg">跨决策共享资源预占台账（{reservations.length}）</h2>
                <div className="flex items-center gap-2 text-2xs">
                  <label className="inline-flex items-center gap-1 text-dim">
                    <input
                      type="checkbox"
                      className="accent-[var(--accent)]"
                      checked={showAllReservations}
                      onChange={(e) => {
                        setShowAllReservations(e.target.checked)
                        void loadOps(e.target.checked)
                      }}
                    />
                    <span>含已释放记录</span>
                  </label>
                  <button type="button" className="btn btn-xs btn-ghost" disabled={opsLoading} onClick={() => void loadOps()}>
                    <RefreshCw size={11} aria-hidden />
                  </button>
                </div>
              </div>
              {reservations.length === 0 ? (
                <p className="rounded border border-dashed bg-bg p-4 text-center text-2xs text-faint">
                  当前无活跃的资源预占记录。当待审批决策涉及产线工时或共享物料时，系统会自动登记资源预占防止超卖。
                </p>
              ) : (
                <div className="space-y-1.5">
                  {reservations.map((r) => {
                    const sm = RESERVATION_STATUS_LABEL[r.status] ?? RESERVATION_STATUS_LABEL.active
                    const ttl = formatTtlCountdown(r.expires_at)
                    return (
                      <div key={r.id} className="rounded border bg-bg p-2.5 text-2xs">
                        <div className="flex items-center justify-between gap-2">
                          <span className="mono font-semibold text-fg">{r.resource_key}</span>
                          <span className="rounded px-1.5 py-0.5 font-medium" style={{ color: sm.color, background: sm.bg }}>
                            {sm.label}
                          </span>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-dim">
                          <span className="tnum font-medium text-fg">占坑量：{r.quantity} {r.unit || ''}</span>
                          <Link to={`/decisions/${encodeURIComponent(r.decision_id)}`} className="mono text-[var(--accent)] hover:underline">
                            决策 {r.decision_id}
                          </Link>
                          <span className="text-faint" title={formatDateTime(r.expires_at)}>
                            {r.status === 'active' ? ttl.text : `到期 ${formatDateTime(r.expires_at)}`}
                          </span>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </section>

            {/* 护栏 #6：可视化事件驱动触发器 */}
            <section className="space-y-3 rounded-lg border bg-panel p-3.5 text-xs lg:col-span-7" data-decision-triggers-panel="">
              <div className="flex items-center justify-between">
                <h2 className="font-semibold text-fg">事件驱动决策触发器（{triggers.length}）</h2>
                <button type="button" className="btn btn-xs btn-ghost" disabled={opsLoading} onClick={() => void loadOps()}>
                  <RefreshCw size={11} aria-hidden /> 刷新
                </button>
              </div>

              <div className="space-y-2.5 rounded border bg-bg p-3">
                <div className="grid gap-2 sm:grid-cols-2">
                  <label className="space-y-1">
                    <span className="text-2xs text-dim">触发器名称</span>
                    <input className="field text-xs" value={trgName} onChange={(e) => setTrgName(e.target.value)} />
                  </label>
                  <label className="space-y-1">
                    <span className="text-2xs text-dim">监听业务事件类型</span>
                    <input className="field mono text-xs" value={trgEventType} onChange={(e) => setTrgEventType(e.target.value)} />
                  </label>
                  <label className="space-y-1">
                    <span className="text-2xs text-dim">绑定求解方法</span>
                    <select
                      className="field text-xs"
                      value={trgMethodId}
                      onChange={(e) => {
                        const nextMid = e.target.value
                        setTrgMethodId(nextMid)
                        const firstKey = methods.find((m) => m.method_id === nextMid)?.fact_schema?.[0]?.key
                        if (firstKey) setTrgCondField(firstKey)
                      }}
                    >
                      {methods.map((m) => (
                        <option key={m.method_id} value={m.method_id}>
                          {m.title}（{m.method_id}）
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="space-y-1">
                    <span className="text-2xs text-dim">防抖冷却时间（秒）</span>
                    <input className="field mono text-xs" type="number" min={0} value={trgCooldown} onChange={(e) => setTrgCooldown(e.target.value)} />
                  </label>
                </div>

                {/* 可视化条件规则构建行 */}
                <div className="space-y-1">
                  <div className="flex items-center justify-between text-2xs">
                    <span className="text-dim">触发条件</span>
                    <button
                      type="button"
                      className="text-[var(--accent)] hover:underline"
                      onClick={() => setTrgRawCondMode((v) => !v)}
                    >
                      {trgRawCondMode ? '切回可视化条件' : '自定义表达式'}
                    </button>
                  </div>
                  {!trgRawCondMode ? (
                    <div className="grid grid-cols-12 gap-1.5">
                      <select
                        className="field col-span-5 text-xs"
                        aria-label="条件字段"
                        value={trgCondField}
                        onChange={(e) => setTrgCondField(e.target.value)}
                      >
                        {(methods.find((m) => m.method_id === trgMethodId)?.fact_schema ?? []).map((f) => (
                          <option key={f.key} value={f.key}>
                            {f.label}（{f.key}）
                          </option>
                        ))}
                      </select>
                      <select
                        className="field mono col-span-3 text-xs"
                        aria-label="比较符号"
                        value={trgCondOp}
                        onChange={(e) => setTrgCondOp(e.target.value)}
                      >
                        <option value=">=">&gt;=</option>
                        <option value=">">&gt;</option>
                        <option value="<=">&lt;=</option>
                        <option value="<">&lt;</option>
                        <option value="==">==</option>
                      </select>
                      <input
                        className="field mono col-span-4 text-xs"
                        aria-label="条件阈值"
                        value={trgCondVal}
                        onChange={(e) => setTrgCondVal(e.target.value)}
                      />
                    </div>
                  ) : (
                    <input className="field mono text-xs" value={trgRawCond} onChange={(e) => setTrgRawCond(e.target.value)} />
                  )}
                </div>

                <div className="flex items-center justify-between gap-2 pt-0.5">
                  <label className="inline-flex items-center gap-1.5 text-2xs text-dim">
                    <input
                      type="checkbox"
                      className="accent-[var(--accent)]"
                      checked={trgShadow}
                      onChange={(e) => setTrgShadow(e.target.checked)}
                    />
                    <span>影子模式触发（仅演练评估，不占坑不写回）</span>
                  </label>
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={trgBusy || !trgName.trim()}
                    onClick={() => void createTrigger()}
                    data-decision-trigger-create=""
                  >
                    {trgBusy ? <Spinner size={11} /> : <Plus size={11} aria-hidden />} 注册触发器
                  </button>
                </div>
              </div>

              {triggers.length > 0 && (
                <div className="divide-y rounded border bg-bg">
                  {triggers.map((t) => (
                    <div key={t.id} className="flex items-center justify-between gap-2 px-3 py-2 text-2xs">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-medium text-fg">{t.name}</span>
                          <span className="mono chip">{t.event_type}</span>
                          {t.shadow && <span className="chip">影子</span>}
                        </div>
                        <div className="mono mt-0.5 text-faint">
                          条件：{t.condition} · 已触发 {t.fire_count} 次{t.last_fired_at ? ` · 最近 ${formatRelative(t.last_fired_at)}` : ''}
                        </div>
                      </div>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost text-[var(--st-failed)]"
                        aria-label={`删除触发器 ${t.name}`}
                        onClick={() => void removeTrigger(t)}
                      >
                        <Trash2 size={11} aria-hidden />
                      </button>
                    </div>
                  ))}
                </div>
              )}

              {/* 结构化事件联调测试区 */}
              <div className="space-y-2 rounded border bg-bg p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="font-medium text-fg">模拟投递业务事件（联调验证）</div>
                    <div className="text-2xs text-faint">
                      使用当前工作台的业务事实参数向「{trgEventType || 'order.urgent_created'}」发送测试事件
                    </div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={fireBusy}
                    onClick={() => void fireEvent()}
                    data-decision-trigger-fire=""
                  >
                    {fireBusy ? <Spinner size={11} /> : <Send size={11} aria-hidden />} 发送测试事件
                  </button>
                </div>
                {fireResult && (
                  <div className="space-y-1.5 rounded border bg-panel p-2.5 text-2xs" data-decision-fire-result="">
                    <div className="font-medium text-fg">
                      事件「{fireResult.event_type}」共命中 {fireResult.matched_count} 条触发规则
                    </div>
                    {fireResult.triggered.length === 0 && fireResult.skipped.length === 0 ? (
                      <div className="text-faint">当前没有触发器满足条件或尚未匹配到订阅该事件的规则。</div>
                    ) : (
                      <div className="space-y-1">
                        {fireResult.triggered.map((ev, i) => (
                          <div key={`t-${i}`} className="flex flex-wrap items-center justify-between gap-2 rounded border bg-bg px-2 py-1.5">
                            <span className="font-medium text-fg">{ev.trigger_name}</span>
                            {ev.decision_id ? (
                              <Link
                                to={`/decisions/${encodeURIComponent(ev.decision_id)}`}
                                className="inline-flex items-center gap-1 text-[var(--accent)] hover:underline"
                              >
                                查看生成的决策单（{DECISION_STATUS_META[ev.status as DecisionStatus]?.label ?? ev.status ?? '已生成'}） <ExternalLink size={10} aria-hidden />
                              </Link>
                            ) : (
                              <span className="text-dim">已执行触发</span>
                            )}
                          </div>
                        ))}
                        {fireResult.skipped.map((sk, i) => (
                          <div key={`s-${i}`} className="flex flex-wrap items-center justify-between gap-2 rounded border bg-bg px-2 py-1.5 text-dim">
                            <span>{sk.trigger_name}</span>
                            <span className="text-faint">{sk.reason || '处于防抖冷却期或条件未命中'}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </section>
          </div>
        )}
      </div>
    </div>
  )
}

function finalJobStatus(j: HarnessDecisionJob): string {
  return j.status
}
