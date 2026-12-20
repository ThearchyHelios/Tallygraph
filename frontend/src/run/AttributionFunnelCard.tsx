import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  FlaskConical,
  Network,
  Scale,
  Search,
  ShieldCheck,
  Sparkles,
  X,
} from 'lucide-react'
import type {
  TurnAttributionContextOut,
  TurnAttributionTreeItem,
  TurnAuditRecord,
  TurnEmbeddedDecision,
  TurnPendingTopology,
} from '../api/chatTurns'
import { api } from '../api/client'
import { followPlatformJob } from '../api/jobs'
import { useAttachPlatformJob } from '../lib/useAttachPlatformJob'
import { Spinner, toast } from '../components/ui'
import { canLeave, leavePass } from '../lib/leave'
import { useAtLeast } from '../store/auth'
import { useBackgroundTasks } from '../store/backgroundTasks'
import { useCatalog, useOnReconnect } from '../store/catalog'
import { Markdown } from './Markdown'

const ATTRIBUTION_WORDS = ['为什么', '原因', '归因', '异动', '暴跌', '突增', '下跌', '下滑', '激增', '怎么回事', '根因', '下钻']

const VERDICT_LABELS: Record<string, string> = {
  normal_fluctuation: '波动处于历史稳健正常区间',
  partial_target_halted: '目标期未完结（已早停避免误判）',
  insufficient_history: '历史基线期次不足',
  attributed: '已完成多跳归因与对照组富集核验',
  anomalous_drill: '偏离历史稳健基线，进入下钻归因',
  localized_without_events: '已定位偏离对象队列（未检出独占异常事件）',
  no_anomalous_entities: '未检出显著偏离个体对象',
}

type ActionKey = 'attribute' | 'preview' | 'blind_recompute' | 'adversary' | 'solidify'

interface RunningTaskState {
  jobId?: string
  progressPct?: number | null
  message?: string
}

function formatVerdictLabel(raw: unknown): string {
  const s = String(raw ?? '').trim()
  return VERDICT_LABELS[s] ?? (s || '已核查')
}

function isExplicitAttributionQuestion(q?: string): boolean {
  const clean = (q ?? '').trim().toLowerCase()
  if (!clean) return false
  return ATTRIBUTION_WORDS.some((w) => clean.includes(w))
}

function summarizeAuditTone(audit: TurnAuditRecord): { ok: boolean; badge: string } {
  const tier = String(audit.tier || '').toLowerCase()
  const md = String(audit.markdown || '')
  const hasWarn = tier === 'degraded' || tier === 'failed' || /不一致|违约|风险|缺失|未通过|异常|推翻/.test(md)
  if (audit.kind === 'blind_recompute') {
    return hasWarn ? { ok: false, badge: '存在差异待核实' } : { ok: true, badge: '复算一致' }
  }
  return hasWarn ? { ok: false, badge: '有待核实提醒' } : { ok: true, badge: '未发现口径缺陷' }
}

function EmbeddedDecisionCard({ decision }: { decision: TurnEmbeddedDecision }) {
  const recOpt = decision.options.find((o) => o.option_id === decision.recommended_option_id)
  const breachProb = decision.recommended_option_id
    ? decision.breach_probability_by_option?.[decision.recommended_option_id]
    : undefined
  const winProb = decision.recommended_option_id
    ? decision.win_probability_by_option?.[decision.recommended_option_id]
    : undefined
  const statusMeta = decision.status === 'RECOMMENDED'
    ? { label: '已产出推荐方案', cls: 'border-[var(--ok)]/40 text-[var(--ok)]' }
    : decision.status === 'NEEDS_INPUT'
      ? { label: '需补全关键事实', cls: 'border-[var(--warn)]/40 text-[var(--warn)]' }
      : { label: '触发硬约束拒答', cls: 'border-[var(--err)]/40 text-[var(--err)]' }

  return (
    <div
      className="w-full basis-full space-y-2 rounded-md border border-[var(--accent)]/35 bg-elev p-3 text-xs"
      data-chat-embedded-decision={decision.decision_id}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5 font-semibold text-fg">
          <Scale size={14} className="text-[var(--accent)]" aria-hidden />
          <span>企业决策确定性推演结论</span>
          <span className={`rounded border px-1.5 py-0.5 text-2xs font-medium ${statusMeta.cls}`}>
            {statusMeta.label}
          </span>
          {decision.mc_trials && decision.mc_trials > 0 ? (
            <span className="rounded bg-panel px-1.5 py-0.5 text-2xs font-normal text-dim">
              {decision.mc_trials.toLocaleString('zh-CN')} 次情景仿真
            </span>
          ) : null}
        </div>
        <Link
          to={`/decisions/${encodeURIComponent(decision.decision_id)}`}
          className="btn btn-xs btn-primary"
          data-chat-open-decision=""
        >
          进入决策工作台深化推演与审批 <ExternalLink size={11} aria-hidden />
        </Link>
      </div>

      {recOpt && (
        <div className="rounded border bg-panel px-2.5 py-2 text-2xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-fg">
              推荐 {recOpt.option_id}：{recOpt.summary}
            </span>
            <div className="flex items-center gap-2 text-dim">
              {typeof winProb === 'number' && (
                <span>胜出概率 {(winProb * 100).toFixed(1)}%</span>
              )}
              {typeof breachProb === 'number' && (
                <span>红线违约率 {(breachProb * 100).toFixed(1)}%</span>
              )}
            </div>
          </div>
          {recOpt.trade_offs && recOpt.trade_offs.length > 0 && (
            <div className="mt-1 text-dim">核心权衡：{recOpt.trade_offs[0]}</div>
          )}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2 text-2xs text-dim">
        <span>
          已对比 {decision.options.length} 个候选方案（含基线对照）
          {decision.required_approver_role ? ` · 审批角色：${decision.required_approver_role}` : ''}
        </span>
        {decision.method_id && <span className="mono text-faint">{decision.method_id}</span>}
      </div>
    </div>
  )
}

export function AttributionFunnelCard({
  tree,
  pendingTopology,
  readOnly = false,
  canOpenDecision = true,
  previewBusy = false,
  turnId,
  onPreviewProposed,
}: {
  tree: TurnAttributionTreeItem
  pendingTopology?: TurnPendingTopology | null
  readOnly?: boolean
  canOpenDecision?: boolean
  previewBusy?: boolean
  turnId?: string | null
  onPreviewProposed?: () => void
}) {
  const l0 = (tree.stages?.l0_gate ?? {}) as Record<string, unknown>
  const l1 = (tree.stages?.l1_factors ?? {}) as Record<string, unknown>
  const l2 = (tree.stages?.l2_entities ?? {}) as Record<string, unknown>
  const l3 = (tree.stages?.l3_topology_events ?? {}) as Record<string, unknown>
  const factors = Array.isArray(l1.factors) ? (l1.factors as Record<string, unknown>[]) : []
  const anomCohort = Array.isArray(l2.anomalous_cohort) ? (l2.anomalous_cohort as string[]) : []
  const hops = Array.isArray(l3.hops_traversed) ? (l3.hops_traversed as Record<string, unknown>[]) : []
  const enriched = Array.isArray(l3.enriched_events) ? (l3.enriched_events as Record<string, unknown>[]) : []
  const pruned = Array.isArray(l3.pruned_background_events) ? (l3.pruned_background_events as Record<string, unknown>[]) : []
  const pendingTotal = pendingTopology?.total ?? 0
  const pendingEnts = pendingTopology?.entity_candidates ?? 0
  const pendingLinks = pendingTopology?.metric_links ?? 0
  const decisionUrl = `/decisions/new?${turnId ? `turn=${encodeURIComponent(turnId)}&` : ''}q=${encodeURIComponent(`针对指标「${tree.metric_name || tree.metric_key}」异动（${formatVerdictLabel(l0.verdict_code ?? tree.verdict)}）制定应对决策`)}`

  return (
    <div className="w-full basis-full space-y-2.5 rounded-md border bg-elev p-3 text-xs" data-attribution-funnel-card={tree.alias}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-semibold text-fg">
          <Network size={14} className="text-[var(--accent)]" aria-hidden />
          <span>多级漏斗异动归因证据卡片（{tree.metric_name || tree.metric_key}）</span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-2xs">
          {tree.used_unconfirmed_topology && (
            <span className="rounded border border-[var(--warn)]/40 px-1.5 py-0.5 text-[var(--warn)]">
              含未确认候选拓扑（临时试探）
            </span>
          )}
          {tree.attribution_run_id && (
            <Link
              to={`/runs/${tree.attribution_run_id}`}
              className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 text-dim hover:bg-hover hover:text-fg"
              title="前往记录页核验 SHA-256 证据清单并导出离线可验真报告"
            >
              查看证据记录 <ExternalLink size={10} aria-hidden />
            </Link>
          )}
          {canOpenDecision && (
            <Link
              to={decisionUrl}
              className="inline-flex items-center gap-1 rounded border border-[var(--accent)]/40 bg-accent-soft/20 px-1.5 py-0.5 font-medium text-[var(--accent)] hover:bg-accent-soft/40"
              title="带着本轮异动归因数据与背景进入企业决策工作台，对比可行行动方案"
              data-attribution-to-decision=""
            >
              <Scale size={10} aria-hidden /> 进入企业决策推演
            </Link>
          )}
        </div>
      </div>

      <div className="grid gap-2 sm:grid-cols-2">
        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">1. 稳健基线门禁</div>
          <div className="mt-1 text-dim">
            基期 {String(l0.base_period ?? '')}（{String(l0.base_value ?? '')}） → 目标期 {String(l0.target_period ?? '')}（{String(l0.target_value ?? '')}）
            · 判定：{formatVerdictLabel(l0.verdict_code ?? tree.verdict)}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">2. 构成因子拆解</div>
          <div className="mt-1 text-dim">
            {Boolean(l1.performed) && factors.length > 0
              ? factors
                .map((f) => `${String(f.metric_name || f.metric_key)}（${Math.round(Number(f.share ?? 0) * 100)}%${f.pruned ? '，已剪除' : ''}）`)
                .join(' · ')
              : `锁定叶指标 ${String(l1.focal_metric_name || tree.metric_name)}`}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">3. 偏离对象队列定位</div>
          <div className="mt-1 text-dim">
            {Boolean(l2.performed)
              ? `偏离组 ${anomCohort.length} 个（${anomCohort.slice(0, 5).join('、')}） · 正常对照组 ${String(l2.control_count ?? 0)} 个`
              : '已在门禁阶段早停'}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">4. 跨源拓扑穿透与事件富集</div>
          <div className="mt-1 text-dim">
            穿透 {hops.length} 跳 · 富集异常事件 {enriched.length} 类 · 已排除背景噪声 {pruned.length} 类
          </div>
        </div>
      </div>

      {enriched.length > 0 && (
        <div className="space-y-1 rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-[var(--ok)]">通过正常对照组检验的显著富集事件</div>
          {enriched.map((ev, idx) => (
            <div key={idx} className="text-dim">
              · 【第 {String(ev.hop ?? 0)} 跳 · {String(ev.datasource)}.{String(ev.table_name)}】
              <strong className="ml-1 text-fg">{String(ev.event_type)}</strong>
              （偏离组 {String(ev.anom_hit_entities)}/{String(ev.anom_cohort_size)}，对照组 {String(ev.ctrl_hit_entities)}/{String(ev.ctrl_cohort_size)}，富集 {String(ev.lift)} 倍）
            </div>
          ))}
        </div>
      )}

      {pruned.length > 0 && (
        <details className="rounded border bg-panel text-2xs">
          <summary className="cursor-pointer px-2 py-1.5 font-medium text-dim">
            查看已被正常对照组排除的全局背景噪声事件（{pruned.length} 类）
          </summary>
          <div className="space-y-1 border-t px-2 py-1.5 text-faint">
            {pruned.map((pev, idx) => (
              <div key={idx}>
                · <span className="mono text-dim">{String(pev.event_type)}</span>：{String(pev.reason ?? '')}
              </div>
            ))}
          </div>
        </details>
      )}

      {!readOnly && pendingTotal > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-[var(--warn)]/40 bg-panel px-2.5 py-2 text-2xs"
             data-attribution-pending-topology="">
          <div className="text-dim">
            检测到 {pendingTotal} 项候选拓扑尚未人工确认（默认正式归因仅穿透已确认关系）：
            {pendingEnts > 0 && (
              <Link to="/data/ontology" className="ml-1.5 font-medium text-[var(--accent)] hover:underline">
                去「数据 · 业务本体」审阅（{pendingEnts} 项）
              </Link>
            )}
            {pendingLinks > 0 && (
              <Link to="/ledger/calibers" className="ml-1.5 font-medium text-[var(--accent)] hover:underline">
                去「口径」审阅因子关系（{pendingLinks} 条）
              </Link>
            )}
          </div>
          {!tree.used_unconfirmed_topology && onPreviewProposed && (
            <button
              type="button"
              className="btn btn-xs"
              disabled={previewBusy}
              onClick={onPreviewProposed}
              title="不修改全局本体状态，仅在本轮带未确认候选标记临时预览候选拓扑穿透线索"
              data-attribution-preview-proposed=""
            >
              {previewBusy ? <Spinner size={11} /> : <Search size={11} aria-hidden />} 仅本轮带未确认标记临时试探
            </button>
          )}
        </div>
      )}
    </div>
  )
}

export function ChatTurnAttributionBar({
  turnId,
  question,
  done,
  readOnly = false,
}: {
  turnId: string | null | undefined
  question?: string
  done: boolean
  readOnly?: boolean
}) {
  const navigate = useNavigate()
  const builder = useAtLeast('builder')
  const refreshCatalog = useCatalog((s) => s.refresh)
  const [ctx, setCtx] = useState<TurnAttributionContextOut | null>(null)
  // 各后台动作完全独立并行跟踪，互不锁死、互不取消
  const [runningMap, setRunningMap] = useState<Partial<Record<ActionKey, RunningTaskState>>>({})
  const [expandedAudit, setExpandedAudit] = useState<string | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const [selectedMetricKey, setSelectedMetricKey] = useState<string>('')
  const [attachChecked, setAttachChecked] = useState(false)
  const autoTriggeredRef = useRef<string | null>(null)
  const abortMapRef = useRef<Partial<Record<ActionKey, AbortController>>>({})
  const menuRef = useRef<HTMLDivElement | null>(null)

  const setTaskRunning = useCallback((key: ActionKey, state: RunningTaskState | null) => {
    setRunningMap((prev) => {
      if (state === null) {
        if (!(key in prev)) return prev
        const next = { ...prev }
        delete next[key]
        return next
      }
      return { ...prev, [key]: state }
    })
  }, [])

  useEffect(() => {
    setAttachChecked(false)
    setMenuOpen(false)
    return () => {
      for (const ac of Object.values(abortMapRef.current)) {
        ac?.abort()
      }
      abortMapRef.current = {}
    }
  }, [turnId])

  // 点击菜单外部或按 Escape 关闭收纳菜单
  useEffect(() => {
    if (!menuOpen) return
    const onDown = (ev: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(ev.target as Node)) setMenuOpen(false)
    }
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') setMenuOpen(false)
    }
    window.addEventListener('mousedown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [menuOpen])

  const loadContext = useCallback(() => {
    if (!done || !turnId) return () => {}
    let alive = true
    api.chatTurns.attributionContext(turnId).then(
      (res) => {
        if (!alive) return
        setCtx(res)
        setSelectedMetricKey((prev) => prev || res.candidate_metric?.key || res.available_metrics?.[0]?.key || '')
      },
      () => {},
    )
    return () => {
      alive = false
    }
  }, [done, turnId])

  useEffect(() => loadContext(), [loadContext])
  useOnReconnect(() => { if (done && turnId && !ctx) loadContext() })

  useAttachPlatformJob<{
    attribution_tree?: TurnAttributionTreeItem
    pending_topology?: TurnPendingTopology
  }>({
    enabled: Boolean(done && turnId && !readOnly),
    dedupeKey: turnId ? `turn_attribute:${turnId}` : null,
    onAttach: (job) => setTaskRunning('attribute', { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase }),
    onChecked: () => setAttachChecked(true),
    onSucceeded: (res) => {
      if (res?.attribution_tree) {
        let updated = false
        setCtx((prev) => {
          if (!prev) return prev
          updated = true
          const rest = prev.attribution_trees.filter(
            (t) => !(t.metric_key === res.attribution_tree!.metric_key && t.used_unconfirmed_topology === res.attribution_tree!.used_unconfirmed_topology),
          )
          return {
            ...prev,
            attribution_trees: [...rest, res.attribution_tree!],
            ...(res.pending_topology ? { pending_topology: res.pending_topology } : {}),
          }
        })
        if (!updated) loadContext()
      } else {
        loadContext()
      }
    },
    onError: (err) => toast.error(err),
    onSettled: () => {
      setTaskRunning('attribute', null)
      setTaskRunning('preview', null)
    },
  })

  useAttachPlatformJob<{ audit?: TurnAuditRecord }>({
    enabled: Boolean(done && turnId && !readOnly && builder),
    dedupeKey: turnId ? `turn_audit:${turnId}:blind_recompute` : null,
    onAttach: (job) => setTaskRunning('blind_recompute', { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase }),
    onSucceeded: (res) => {
      if (res?.audit) {
        let updated = false
        setCtx((prev) => {
          if (!prev) return prev
          updated = true
          return { ...prev, audits: [...prev.audits.filter((a) => a.kind !== 'blind_recompute'), res.audit!] }
        })
        if (!updated) loadContext()
        setExpandedAudit('blind_recompute')
      } else {
        loadContext()
      }
    },
    onError: (err) => toast.error(err),
    onSettled: () => setTaskRunning('blind_recompute', null),
  })

  useAttachPlatformJob<{ audit?: TurnAuditRecord }>({
    enabled: Boolean(done && turnId && !readOnly && builder),
    dedupeKey: turnId ? `turn_audit:${turnId}:adversary` : null,
    onAttach: (job) => setTaskRunning('adversary', { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase }),
    onSucceeded: (res) => {
      if (res?.audit) {
        let updated = false
        setCtx((prev) => {
          if (!prev) return prev
          updated = true
          return { ...prev, audits: [...prev.audits.filter((a) => a.kind !== 'adversary'), res.audit!] }
        })
        if (!updated) loadContext()
        setExpandedAudit('adversary')
      } else {
        loadContext()
      }
    },
    onError: (err) => toast.error(err),
    onSettled: () => setTaskRunning('adversary', null),
  })

  const cancelRunningTask = async (key: ActionKey) => {
    const cur = runningMap[key]
    abortMapRef.current[key]?.abort()
    delete abortMapRef.current[key]
    setTaskRunning(key, null)
    if (cur?.jobId) {
      try {
        await api.jobs.cancel(cur.jobId)
        toast.info('已取消后台核查任务')
      } catch (e) {
        toast.error(e)
      }
    }
  }

  const runAttribution = async (allowProposed = false, overrideMetricKey?: string) => {
    const key: ActionKey = allowProposed ? 'preview' : 'attribute'
    if (!turnId || runningMap[key]) return
    const targetMetric = overrideMetricKey || selectedMetricKey || ctx?.candidate_metric?.key
    setMenuOpen(false)
    setTaskRunning(key, { message: '正在执行多跳归因…' })
    try {
      const job = await api.chatTurns.attributeBackground(turnId, {
        metric_key: targetMetric,
        allow_proposed: allowProposed,
      })
      setTaskRunning(key, { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase || '正在执行多跳归因…' })
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const ac = new AbortController()
      abortMapRef.current[key]?.abort()
      abortMapRef.current[key] = ac
      const { result: res } = await followPlatformJob<{
        ok: boolean
        attribution_tree: TurnAttributionTreeItem
        attribution_run_id: string
        tier: string
        summary_markdown: string
        pending_topology: TurnPendingTopology
      }>(job, {
        signal: ac.signal,
        onUpdate: (j) => {
          useBackgroundTasks.getState().upsertPlatformJob(j)
          setTaskRunning(key, { jobId: j.job_id, progressPct: j.progress_pct, message: j.phase })
        },
      })
      if (res?.attribution_tree) {
        setCtx((prev) => {
          if (!prev) return prev
          const rest = prev.attribution_trees.filter(
            (t) => !(t.metric_key === res.attribution_tree.metric_key && t.used_unconfirmed_topology === res.attribution_tree.used_unconfirmed_topology),
          )
          return {
            ...prev,
            attribution_trees: [...rest, res.attribution_tree],
            pending_topology: res.pending_topology,
          }
        })
      } else {
        loadContext()
      }
      if (allowProposed) toast.info('已生成含未确认候选拓扑的本轮临时试探归因')
    } catch (e) {
      if (!(e instanceof DOMException && e.name === 'AbortError')) toast.error(e)
    } finally {
      delete abortMapRef.current[key]
      setTaskRunning(key, null)
    }
  }

  // 用户显式追问异动原因时，本轮结束自动内嵌生成四步漏斗归因卡片
  useEffect(() => {
    if (
      !done
      || !turnId
      || readOnly
      || !attachChecked
      || runningMap.attribute
      || !ctx
      || ctx.attribution_trees.length > 0
      || !ctx.candidate_metric
      || !isExplicitAttributionQuestion(question)
      || autoTriggeredRef.current === turnId
    ) {
      return
    }
    autoTriggeredRef.current = turnId
    void runAttribution(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [done, turnId, readOnly, attachChecked, runningMap.attribute, ctx?.turn_id, ctx?.candidate_metric?.key])

  const runAudit = async (kind: 'blind_recompute' | 'adversary') => {
    if (!turnId || runningMap[kind]) return
    setMenuOpen(false)
    setTaskRunning(kind, { message: kind === 'blind_recompute' ? '独立复算中…' : '反方审稿中…' })
    try {
      const job = await api.chatTurns.auditBackground(turnId, { kind })
      setTaskRunning(kind, { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase })
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const ac = new AbortController()
      abortMapRef.current[kind]?.abort()
      abortMapRef.current[kind] = ac
      const { result: res } = await followPlatformJob<{ ok: boolean; audit: TurnAuditRecord }>(job, {
        signal: ac.signal,
        onUpdate: (j) => {
          useBackgroundTasks.getState().upsertPlatformJob(j)
          setTaskRunning(kind, { jobId: j.job_id, progressPct: j.progress_pct, message: j.phase })
        },
      })
      if (res?.audit) {
        setCtx((prev) => {
          if (!prev) return prev
          const others = prev.audits.filter((a) => a.kind !== kind)
          return { ...prev, audits: [...others, res.audit] }
        })
        setExpandedAudit(kind)
      } else {
        loadContext()
      }
      toast.ok(kind === 'blind_recompute' ? '双盲独立复算已完成' : '反方审稿核查已完成')
    } catch (e) {
      if (!(e instanceof DOMException && e.name === 'AbortError')) toast.error(e)
    } finally {
      delete abortMapRef.current[kind]
      setTaskRunning(kind, null)
    }
  }

  const runFullVerification = () => {
    setMenuOpen(false)
    if (!runningMap.blind_recompute) void runAudit('blind_recompute')
    if (!runningMap.adversary) void runAudit('adversary')
  }

  const runSolidify = async () => {
    if (!turnId || runningMap.solidify) return
    setMenuOpen(false)
    if (!(await canLeave('/studio/'))) return
    setTaskRunning('solidify', { message: '正在编译固化…' })
    try {
      const res = await api.chatTurns.solidify(turnId)
      void refreshCatalog()
      toast.ok(`已固化为受管工作流「${res.workflow.name}」`)
      navigate(`/studio/${res.workflow.workflow_id}`, leavePass())
    } catch (e) {
      toast.error(e)
    } finally {
      setTaskRunning('solidify', null)
    }
  }

  if (!done || !turnId || !ctx) return null

  const trees = ctx.attribution_trees ?? []
  const audits: TurnAuditRecord[] = ctx.audits ?? []
  const decisions: TurnEmbeddedDecision[] = ctx.decisions ?? []
  const availableMetrics = ctx.available_metrics ?? (ctx.candidate_metric ? [ctx.candidate_metric] : [])
  const hint = ctx.anomaly_hint
  const showHintBanner = Boolean(!readOnly && trees.length === 0 && hint?.is_anomaly)
  const showDecisionCTA = Boolean(!readOnly && builder && decisions.length === 0 && (ctx.suggest_decision || ctx.has_queries || ctx.has_forecast))
  const showToolkitBar = Boolean(!readOnly && (ctx.has_queries || ctx.has_forecast || availableMetrics.length > 0 || audits.length > 0))
  const forecastDecisionHref = `/decisions/new?turn=${encodeURIComponent(turnId)}&q=${encodeURIComponent(
    question ? `基于预测「${question.slice(0, 80)}」制定备货与资源应对决策` : '基于本轮区间预测制定应对决策',
  )}`
  const decisionHref = `/decisions/new?turn=${encodeURIComponent(turnId)}${question ? `&q=${encodeURIComponent(question.slice(0, 160))}` : ''}`
  const blindAudit = audits.find((a) => a.kind === 'blind_recompute')
  const adversaryAudit = audits.find((a) => a.kind === 'adversary')
  const activeAudit = expandedAudit ? audits.find((a) => a.kind === expandedAudit) ?? null : null
  const runningEntries = Object.entries(runningMap) as Array<[ActionKey, RunningTaskState]>

  if (!trees.length && !audits.length && !decisions.length && !showHintBanner && !showToolkitBar) return null

  return (
    <div className="w-full basis-full space-y-2" data-chat-turn-attribution="">
      {/* 1. 本轮已直接产出的企业决策卡片 */}
      {decisions.map((dec) => (
        <EmbeddedDecisionCard key={dec.decision_id} decision={dec} />
      ))}

      {/* 2. 异动检测情境横幅（仅当命中稳健基线异常时出现） */}
      {showHintBanner && hint && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--warn)]/40 bg-elev px-3 py-2 text-xs"
          data-chat-anomaly-banner=""
        >
          <div className="text-dim">
            检测到指标「<strong className="text-fg">{hint.metric_name}</strong>」在 {hint.period} 显著偏离历史常态波动区间
          </div>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={Boolean(runningMap.attribute)}
            onClick={() => void runAttribution(false, hint.metric_key)}
            data-chat-anomaly-drill=""
          >
            {runningMap.attribute ? <Spinner size={11} /> : <Search size={11} aria-hidden />} 一键排查异动原因
          </button>
        </div>
      )}

      {/* 3. 多级漏斗异动归因卡片 */}
      {trees.map((tree) => (
        <AttributionFunnelCard
          key={`${tree.alias}:${tree.used_unconfirmed_topology ? 'exp' : 'gov'}`}
          tree={tree}
          pendingTopology={ctx.pending_topology}
          readOnly={readOnly}
          canOpenDecision={builder}
          previewBusy={Boolean(runningMap.preview)}
          turnId={turnId}
          onPreviewProposed={() => void runAttribution(true)}
        />
      ))}

      {/* 4. 紧凑单行：状态胶囊 + 情境决策入口 + 收纳式「核验与延伸」菜单 */}
      {showToolkitBar && (
        <div className="flex flex-wrap items-center gap-1.5 pt-0.5 text-2xs" data-chat-turn-verify-actions="">
          {/* 运行中的后台核查进度胶囊（各动作并行互不阻塞，支持独立取消） */}
          {runningEntries.map(([key, st]) => {
            const label = key === 'blind_recompute'
              ? '双盲复算'
              : key === 'adversary'
                ? '反方审稿'
                : key === 'solidify'
                  ? '固化工作流'
                  : '异动归因'
            return (
              <span
                key={key}
                className="inline-flex items-center gap-1.5 rounded-full border border-[var(--accent)]/40 bg-accent-soft/15 px-2 py-0.5 text-fg"
              >
                <Spinner size={10} />
                <span>{label}</span>
                {typeof st.progressPct === 'number' && st.progressPct > 0 && (
                  <span className="mono text-dim">{Math.round(st.progressPct)}%</span>
                )}
                {st.jobId && (
                  <button
                    type="button"
                    className="rounded p-0.5 text-dim hover:bg-hover hover:text-[var(--err)]"
                    onClick={() => void cancelRunningTask(key)}
                    title={`取消${label}`}
                    aria-label={`取消${label}`}
                  >
                    <X size={10} aria-hidden />
                  </button>
                )}
              </span>
            )
          })}

          {/* 已完成的核查结果胶囊：一眼看状态，点击切换展开详情 */}
          {audits.map((audit) => {
            const tone = summarizeAuditTone(audit)
            const open = expandedAudit === audit.kind
            return (
              <button
                key={audit.kind}
                type="button"
                className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 transition-colors ${
                  open
                    ? 'border-[var(--accent)] bg-accent-soft/20 text-fg'
                    : tone.ok
                      ? 'border-[var(--ok)]/35 bg-panel text-fg hover:bg-hover'
                      : 'border-[var(--warn)]/45 bg-panel text-fg hover:bg-hover'
                }`}
                onClick={() => setExpandedAudit(open ? null : audit.kind)}
                data-chat-audit-chip={audit.kind}
                aria-expanded={open}
              >
                {tone.ok ? (
                  <CheckCircle2 size={11} className="text-[var(--ok)]" aria-hidden />
                ) : (
                  <AlertTriangle size={11} className="text-[var(--warn)]" aria-hidden />
                )}
                <span>{audit.label}：{tone.badge}</span>
                {open ? <ChevronUp size={10} aria-hidden /> : <ChevronDown size={10} aria-hidden />}
              </button>
            )
          })}

          {/* 显式业务决策入口：区间预测轮次提供「基于这个预测做决策」，常规查数提供「带入本轮数据去决策推演」 */}
          {showDecisionCTA && ctx.has_forecast ? (
            <Link
              to={forecastDecisionHref}
              className="btn btn-xs btn-primary"
              title="将本轮区间预测 P10–P90 结果带入企业决策工作台制定应对方案"
              data-chat-forecast-decision-cta=""
            >
              <Scale size={11} aria-hidden /> 基于这个预测做决策
            </Link>
          ) : showDecisionCTA ? (
            <Link
              to={decisionHref}
              className={ctx.suggest_decision ? 'btn btn-xs btn-primary' : 'btn btn-xs btn-ghost'}
              title="携带本轮真实查询数据与命中口径前往企业决策工作台建模推演"
              data-chat-decision-cta=""
            >
              <Scale size={11} aria-hidden /> {ctx.suggest_decision ? '基于本轮数据发起决策推演' : '带入本轮数据去决策推演'}
            </Link>
          ) : null}

          {/* 收纳式「核验与延伸」下拉面板：将术语操作组织为清晰的场景菜单 */}
          <div className="relative" ref={menuRef}>
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              onClick={() => setMenuOpen((v) => !v)}
              aria-expanded={menuOpen}
              aria-haspopup="menu"
              data-chat-turn-toolkit-trigger=""
            >
              <Sparkles size={11} aria-hidden />
              <span>核验与延伸</span>
              <ChevronDown size={10} aria-hidden />
            </button>

            {menuOpen && (
              <div
                role="menu"
                className="absolute bottom-full left-0 z-30 mb-1.5 w-72 rounded-md border bg-elev p-1.5 text-xs shadow-lg"
                data-chat-turn-toolkit-menu=""
              >
                {builder && ctx.has_queries && (
                  <div className="space-y-0.5 pb-1.5">
                    <div className="px-2 py-1 text-2xs font-semibold text-faint">回答质量核验（后台并行，不阻塞页面）</div>
                    <button
                      type="button"
                      role="menuitem"
                      className="flex w-full items-start gap-2 rounded px-2 py-1.5 text-left hover:bg-hover disabled:opacity-50"
                      disabled={Boolean(runningMap.blind_recompute && runningMap.adversary)}
                      onClick={runFullVerification}
                      data-chat-full-verify=""
                    >
                      <ShieldCheck size={13} className="mt-0.5 shrink-0 text-[var(--accent)]" aria-hidden />
                      <div className="min-w-0 flex-1">
                        <div className="font-medium text-fg">一键全面核验</div>
                        <div className="text-2xs text-dim">同时发起双盲独立复算与反方审稿，交叉排查算错数风险</div>
                      </div>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="flex w-full items-start gap-2 rounded px-2 py-1.5 text-left hover:bg-hover disabled:opacity-50"
                      disabled={Boolean(runningMap.blind_recompute)}
                      onClick={() => void runAudit('blind_recompute')}
                      data-chat-blind-recompute=""
                    >
                      <ShieldCheck size={13} className="mt-0.5 shrink-0 text-dim" aria-hidden />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-medium text-fg">双盲独立复算</span>
                          {blindAudit && <span className="text-2xs text-[var(--ok)]">已复算 · 重验</span>}
                        </div>
                        <div className="text-2xs text-dim">独立路径重算本轮 SQL 并核对口径一致性</div>
                      </div>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="flex w-full items-start gap-2 rounded px-2 py-1.5 text-left hover:bg-hover disabled:opacity-50"
                      disabled={Boolean(runningMap.adversary)}
                      onClick={() => void runAudit('adversary')}
                      data-chat-adversary=""
                    >
                      <AlertTriangle size={13} className="mt-0.5 shrink-0 text-dim" aria-hidden />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-medium text-fg">反方审稿核查</span>
                          {adversaryAudit && <span className="text-2xs text-[var(--ok)]">已审稿 · 重验</span>}
                        </div>
                        <div className="text-2xs text-dim">专项排查多表重复计数、存量误加与漏筛条件等常见算错风险</div>
                      </div>
                    </button>
                  </div>
                )}

                <div className={`space-y-1 ${builder && ctx.has_queries ? 'border-t pt-1.5' : ''}`}>
                  <div className="px-2 py-0.5 text-2xs font-semibold text-faint">深入归因与决策推演</div>
                  {availableMetrics.length > 0 && (
                    <div className="space-y-1 rounded bg-panel/60 px-2 py-1.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium text-fg">异动归因下钻</span>
                        <button
                          type="button"
                          className="btn btn-xs btn-primary"
                          disabled={Boolean(runningMap.attribute)}
                          onClick={() => void runAttribution(false)}
                          data-chat-run-attribution=""
                        >
                          <Network size={11} aria-hidden /> 开始
                        </button>
                      </div>
                      {availableMetrics.length > 1 ? (
                        <select
                          aria-label="选择归因口径指标"
                          className="field w-full text-2xs"
                          value={selectedMetricKey}
                          onChange={(e) => setSelectedMetricKey(e.target.value)}
                        >
                          {availableMetrics.map((m) => (
                            <option key={m.key} value={m.key}>{m.name}（{m.key}）</option>
                          ))}
                        </select>
                      ) : (
                        <div className="text-2xs text-dim">目标口径：{availableMetrics[0].name}</div>
                      )}
                    </div>
                  )}

                  {builder && ctx.has_queries && (
                    <button
                      type="button"
                      role="menuitem"
                      className="flex w-full items-start gap-2 rounded px-2 py-1.5 text-left hover:bg-hover disabled:opacity-50"
                      disabled={Boolean(runningMap.solidify)}
                      onClick={() => void runSolidify()}
                      data-chat-solidify-governed=""
                    >
                      <FlaskConical size={13} className="mt-0.5 shrink-0 text-dim" aria-hidden />
                      <div className="min-w-0 flex-1">
                        <div className="font-medium text-fg">保存为受管复算流程</div>
                        <div className="text-2xs text-dim">把本轮查数步骤固定为可一键复用、带口径保护的常规定期流程</div>
                      </div>
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* 5. 按需展开的单项核查报告面板（点击上方状态胶囊切换，默认不撑爆对话流） */}
      {activeAudit && (
        <div
          className="rounded-md border bg-panel text-xs"
          data-chat-turn-audit={activeAudit.kind}
        >
          <div className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2 font-medium text-fg">
            <span>{activeAudit.label}详细报告</span>
            <div className="flex items-center gap-2">
              <Link
                to={`/runs/${activeAudit.run_id}`}
                className="inline-flex items-center gap-1 text-2xs font-normal text-[var(--accent)] hover:underline"
              >
                查看审计记录 <ExternalLink size={10} aria-hidden />
              </Link>
              <button
                type="button"
                className="rounded p-0.5 text-dim hover:bg-hover hover:text-fg"
                onClick={() => setExpandedAudit(null)}
                aria-label="收起核查报告"
              >
                <X size={12} aria-hidden />
              </button>
            </div>
          </div>
          <div className="px-3 py-2 text-dim">
            <Markdown text={activeAudit.markdown} dense />
          </div>
        </div>
      )}
    </div>
  )
}
