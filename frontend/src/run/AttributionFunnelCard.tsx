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
import { AttributionFunnelCard, formatVerdictLabel } from './AttributionFunnelCardView'

export { AttributionFunnelCard }

const ATTRIBUTION_WORDS = ['为什么', '原因', '归因', '异动', '暴跌', '突增', '下跌', '下滑', '激增', '怎么回事', '根因', '下钻']

type ActionKey = 'attribute' | 'preview' | 'blind_recompute' | 'adversary' | 'solidify'

interface RunningTaskState {
  jobId?: string
  progressPct?: number | null
  message?: string
  metricLabel?: string
  scopeLabel?: string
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

export function ChatTurnAttributionBar({
  turnId,
  question,
  done,
  readOnly = false,
  focusAttribution = false,
  onFocusedAttribution,
}: {
  turnId: string | null | undefined
  question?: string
  done: boolean
  readOnly?: boolean
  focusAttribution?: boolean
  onFocusedAttribution?: () => void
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
  const [useTurnScope, setUseTurnScope] = useState<boolean>(true)
  const [attachChecked, setAttachChecked] = useState(false)
  const [highlightedKey, setHighlightedKey] = useState<string | null>(null)
  const [revealSeq, setRevealSeq] = useState(0)
  const autoTriggeredRef = useRef<string | null>(null)
  const abortMapRef = useRef<Partial<Record<ActionKey, AbortController>>>({})
  const menuRef = useRef<HTMLDivElement | null>(null)
  const attrResultRef = useRef<HTMLDivElement | null>(null)
  const progressRef = useRef<HTMLDivElement | null>(null)
  const highlightTimerRef = useRef<number | null>(null)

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

  const revealAttributionCard = useCallback((cardKey: string | null) => {
    if (highlightTimerRef.current !== null) {
      window.clearTimeout(highlightTimerRef.current)
    }
    setHighlightedKey(cardKey)
    setRevealSeq((n) => n + 1)
    if (cardKey) {
      highlightTimerRef.current = window.setTimeout(() => {
        setHighlightedKey((cur) => (cur === cardKey ? null : cur))
        highlightTimerRef.current = null
      }, 3500)
    }
  }, [])

  // 在 ctx 渲染出归因卡片 DOM 之后执行平滑滚动，并在 180ms 后复核一次以避免被首屏会话滚动顶回
  useEffect(() => {
    if (revealSeq === 0 || !ctx?.attribution_trees?.length) return
    const scrollToCard = () => {
      attrResultRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
    const raf = requestAnimationFrame(scrollToCard)
    const t = window.setTimeout(scrollToCard, 180)
    return () => {
      cancelAnimationFrame(raf)
      window.clearTimeout(t)
    }
  }, [revealSeq, ctx?.attribution_trees?.length])

  useEffect(() => {
    setAttachChecked(false)
    setMenuOpen(false)
    setUseTurnScope(true)
    return () => {
      if (highlightTimerRef.current !== null) {
        window.clearTimeout(highlightTimerRef.current)
        highlightTimerRef.current = null
      }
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

  const loadContext = useCallback(async () => {
    if (!done || !turnId) return null
    try {
      const res = await api.chatTurns.attributionContext(turnId)
      setCtx(res)
      setSelectedMetricKey((prev) => res.available_metrics?.some(m => m.key === prev) ? prev : res.candidate_metric?.key || '')
      return res
    } catch {
      return null
    }
  }, [done, turnId])

  useEffect(() => {
    if (!done || !turnId) return
    let alive = true
    api.chatTurns.attributionContext(turnId).then(
      (res) => {
        if (!alive) return
        setCtx(res)
        setSelectedMetricKey((prev) => res.available_metrics?.some(m => m.key === prev) ? prev : res.candidate_metric?.key || '')
      },
      () => {},
    )
    return () => {
      alive = false
    }
  }, [done, turnId])

  useOnReconnect(() => {
    if (done && turnId && !ctx) void loadContext()
  })

  // 从后台任务中心或跨页通知带 ?turn=...&focus=attribution 跳回时，自动拉新、滚动定位并高亮归因结果
  useEffect(() => {
    if (!focusAttribution || !done || !turnId) return
    let cancelled = false
    void (async () => {
      const fresh = await loadContext()
      if (cancelled) return
      const latest = fresh?.attribution_trees?.[fresh.attribution_trees.length - 1]
      const key = latest ? `${latest.metric_key}:${latest.used_unconfirmed_topology ? 'exp' : 'gov'}` : '__focus__'
      if (!latest && fresh?.comparison?.target_period) {
        setMenuOpen(true)
        requestAnimationFrame(() => menuRef.current?.scrollIntoView({block: 'center'}))
      }
      revealAttributionCard(key)
      onFocusedAttribution?.()
    })()
    return () => {
      cancelled = true
    }
  }, [focusAttribution, done, turnId, loadContext, revealAttributionCard, onFocusedAttribution])

  const applyAttributionSuccess = useCallback(
    async (
      res: {
        attribution_tree?: TurnAttributionTreeItem
        attribution_run_id?: string
        pending_topology?: TurnPendingTopology
      } | undefined,
      opts: { allowProposed?: boolean; forceDrill?: boolean } = {},
    ) => {
      let finalTree = res?.attribution_tree
      if (finalTree) {
        let updated = false
        setCtx((prev) => {
          if (!prev) return prev
          updated = true
          const rest = prev.attribution_trees.filter(
            (t) => !(t.metric_key === finalTree!.metric_key && t.used_unconfirmed_topology === finalTree!.used_unconfirmed_topology),
          )
          return {
            ...prev,
            attribution_trees: [...rest, finalTree!],
            ...(res?.pending_topology ? { pending_topology: res.pending_topology } : {}),
          }
        })
        if (!updated) {
          const fresh = await loadContext()
          finalTree = fresh?.attribution_trees?.[fresh.attribution_trees.length - 1] ?? finalTree
        }
      } else {
        const fresh = await loadContext()
        finalTree = fresh?.attribution_trees?.[fresh.attribution_trees.length - 1]
      }

      if (finalTree) {
        const cardKey = `${finalTree.metric_key}:${finalTree.used_unconfirmed_topology ? 'exp' : 'gov'}`
        revealAttributionCard(cardKey)
        const runId = finalTree.attribution_run_id || res?.attribution_run_id
        if (finalTree.evidence_status === 'observation_only') {
          toast.info('已更新两期对比。缺少独立核验，结果仅供观察。')
          return
        }
        const verdictText = formatVerdictLabel(finalTree.stages?.l0_gate?.verdict_code ?? finalTree.verdict)
        const prefix = opts.allowProposed
          ? '临时试探归因已完成'
          : opts.forceDrill
            ? '强制下钻归因已完成'
            : '异动归因已完成'
        toast.ok(`${prefix}（${finalTree.metric_name || finalTree.metric_key}：${verdictText}）`, {
          ...(runId
            ? {
                action: {
                  label: builder ? '打开可验证报告' : '查看检查依据',
                  onClick: () => navigate((builder ? '/runs/' : '/monitoring/checks/') + encodeURIComponent(runId)),
                },
              }
            : {}),
        })
      } else {
        toast.ok('异动归因已完成，已更新本轮结果')
      }
    },
    [builder, loadContext, navigate, revealAttributionCard],
  )

  useAttachPlatformJob<{
    attribution_tree?: TurnAttributionTreeItem
    attribution_run_id?: string
    pending_topology?: TurnPendingTopology
  }>({
    enabled: Boolean(done && turnId && !readOnly),
    dedupeKey: turnId ? `turn_attribute:${turnId}` : null,
    onAttach: (job) => setTaskRunning('attribute', { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase }),
    onUpdate: (job) => setTaskRunning('attribute', { jobId: job.job_id, progressPct: job.progress_pct, message: job.phase }),
    onChecked: () => setAttachChecked(true),
    onSucceeded: (res) => {
      void applyAttributionSuccess(res)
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
        if (!updated) void loadContext()
        setExpandedAudit('blind_recompute')
      } else {
        void loadContext()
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
        if (!updated) void loadContext()
        setExpandedAudit('adversary')
      } else {
        void loadContext()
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

  const runAttribution = async (
    allowProposed = false,
    overrideMetricKey?: string,
    opts: { forceDrill?: boolean } = {},
  ) => {
    const key: ActionKey = allowProposed ? 'preview' : 'attribute'
    if (!turnId || runningMap[key]) return
    const targetMetric = overrideMetricKey || selectedMetricKey || ctx?.candidate_metric?.key
    if (!targetMetric) return
    const effUseScope = Boolean(ctx?.comparison) || useTurnScope
    const metricObj =
      ctx?.available_metrics?.find((m) => m.key === targetMetric)
      ?? (ctx?.candidate_metric?.key === targetMetric ? ctx?.candidate_metric : null)
    const metricLabel = metricObj?.name || targetMetric || '自动识别口径'
    const scopeText = effUseScope && ctx?.detected_scope_label ? ctx.detected_scope_label : '全量口径'

    setMenuOpen(false)
    setTaskRunning(key, {
      message: opts.forceDrill ? '正在忽略门禁强制下钻拆因…' : '正在排查变化原因…',
      progressPct: 10,
      metricLabel,
      scopeLabel: scopeText,
    })
    requestAnimationFrame(() => {
      progressRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    })
    try {
      const job = await api.chatTurns.attributeBackground(turnId, {
        metric_key: targetMetric,
        target_period: ctx?.comparison?.target_period || undefined,
        base_period: ctx?.comparison?.base_period || undefined,
        allow_proposed: allowProposed,
        force_drill: Boolean(opts.forceDrill),
        use_turn_scope: effUseScope,
      })
      setTaskRunning(key, {
        jobId: job.job_id,
        progressPct: job.progress_pct,
        message: job.phase || '正在排查变化原因…',
        metricLabel,
        scopeLabel: scopeText,
      })
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const ac = new AbortController()
      abortMapRef.current[key]?.abort()
      abortMapRef.current[key] = ac
      const { result: res } = await followPlatformJob<{
        ok: boolean
        attribution_tree?: TurnAttributionTreeItem
        attribution_run_id?: string
        tier?: string
        summary_markdown?: string
        pending_topology?: TurnPendingTopology
      }>(job, {
        signal: ac.signal,
        onUpdate: (j) => {
          useBackgroundTasks.getState().upsertPlatformJob(j)
          setTaskRunning(key, {
            jobId: j.job_id,
            progressPct: j.progress_pct,
            message: j.phase,
            metricLabel,
            scopeLabel: scopeText,
          })
        },
      })
      await applyAttributionSuccess(res, { allowProposed, forceDrill: Boolean(opts.forceDrill) })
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
        void loadContext()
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
  const detectedScope = (ctx.detected_scope_label ?? '').trim()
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
  const activeAttrRun = runningMap.attribute ?? runningMap.preview ?? null
  const activeAttrKey: ActionKey | null = runningMap.attribute ? 'attribute' : runningMap.preview ? 'preview' : null

  if (!trees.length && !audits.length && !decisions.length && !showHintBanner && !showToolkitBar && (readOnly || !ctx.comparison?.reason)) return null

  const chooseInline = Boolean(ctx.comparison?.target_period && availableMetrics.length > 1)
  const showMenu = (builder && ctx.has_queries) || (!chooseInline && availableMetrics.length > 0)
  const controls = availableMetrics.length > 0 && (
    <div className="min-w-0 space-y-1.5 rounded border bg-panel/60 px-2 py-1.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-fg">排查变化原因</span>
        <button
          type="button"
          className="btn btn-xs btn-primary"
          disabled={Boolean(runningMap.attribute) || !selectedMetricKey}
          onClick={() => void runAttribution(false)}
          data-chat-run-attribution=""
        >
          <Network size={11} aria-hidden /> 开始排查
        </button>
      </div>
      {ctx.comparison?.target_period && (
        <p className="text-xs">对比 {ctx.comparison.base_period} → {ctx.comparison.target_period}</p>
      )}
      {availableMetrics.length > 1 || !ctx.candidate_metric ? (
        <select
          aria-label="选择归因口径指标"
          className="field w-full text-2xs"
          value={selectedMetricKey}
          onChange={(e) => setSelectedMetricKey(e.target.value)}
        >
          <option value="">请选择归因指标</option>
          {availableMetrics.map((m) => (
            <option key={m.key} value={m.key}>
              {m.name}{availableMetrics.some(x => x.name === m.name && x.key !== m.key) ? '（' + m.key + '）' : ''}
            </option>
          ))}
        </select>
      ) : (
        <div className="text-2xs text-dim">目标口径：{availableMetrics[0].name}</div>
      )}
      {ctx.comparison ? (
        <p className="text-2xs text-dim" data-chat-attribution-scope-fixed="">
          沿用本次问数范围 <strong className="text-fg">{detectedScope || '全部对象'}</strong>。如需更换范围，请先重新问数。
        </p>
      ) : detectedScope && (
        <label className="flex cursor-pointer items-start gap-1.5 text-2xs text-dim" data-chat-attribution-scope-toggle="">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={useTurnScope}
            onChange={(e) => setUseTurnScope(e.target.checked)}
          />
          <span>
            限定当前对象：<strong className="text-fg">{detectedScope}</strong>
            （取消则按全量口径）
          </span>
        </label>
      )}
    </div>
  )

  return (
    <div className="w-full basis-full space-y-2" data-chat-turn-attribution={turnId}>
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
            {detectedScope ? `（将限定：${detectedScope}）` : ''}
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

      {!readOnly && !showHintBanner && ctx.suggest_attribution && ctx.candidate_metric && ctx.comparison?.target_period &&
        <div className="flex flex-wrap items-center gap-2 rounded border bg-panel p-2 text-xs">
          <span>已核对指标。要解释变化，还需比较 {ctx.comparison.base_period} 与 {ctx.comparison.target_period}。</span>
          <button type="button" className="btn btn-xs btn-primary" disabled={Boolean(runningMap.attribute)}
            onClick={() => void runAttribution(false, ctx.candidate_metric?.key)} data-diagnose-answer="">排查变化原因</button>
        </div>}
      {!readOnly && chooseInline && controls}
      {!readOnly && ctx.comparison?.reason && <p className="p-2 text-xs text-dim">{ctx.comparison.reason}</p>}
      {/* 2.5 运行中的归因内联进度卡片（点「开始」后原地可见进度，完成后自动切换为完整归因报告卡片） */}
      {activeAttrRun && activeAttrKey && (
        <div
          ref={progressRef}
          className="w-full basis-full space-y-2 rounded-md border border-[var(--accent)]/40 bg-elev p-3 text-xs"
          data-chat-attribution-progress=""
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5 font-medium text-fg">
              <Spinner size={13} />
              <span>正在排查变化原因{activeAttrRun.metricLabel ? `（${activeAttrRun.metricLabel}）` : ''}</span>
              {activeAttrRun.scopeLabel && (
                <span className="rounded border bg-panel px-1.5 py-0.5 text-2xs font-normal text-dim">
                  范围：{activeAttrRun.scopeLabel}
                </span>
              )}
            </div>
            {activeAttrRun.jobId && (
              <button
                type="button"
                className="btn btn-xs btn-ghost text-dim hover:text-[var(--err)]"
                onClick={() => void cancelRunningTask(activeAttrKey)}
              >
                <X size={11} aria-hidden /> 取消
              </button>
            )}
          </div>
          <div className="h-1.5 w-full overflow-hidden rounded-full bg-panel">
            <div
              className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-300"
              style={{ width: `${Math.max(12, Math.min(99, Number(activeAttrRun.progressPct ?? 20)))}%` }}
            />
          </div>
          <div className="flex items-center justify-between text-2xs text-dim">
            <span>{activeAttrRun.message || '正在校验波动基线与拆解因子，完成后将自动在此展开结果…'}</span>
            {typeof activeAttrRun.progressPct === 'number' && activeAttrRun.progressPct > 0 && (
              <span className="mono">{Math.round(activeAttrRun.progressPct)}%</span>
            )}
          </div>
        </div>
      )}

      {/* 3. 多级漏斗异动归因卡片（完成后自动滚动定位并展开完整正文） */}
      <div ref={attrResultRef} className="space-y-2">
        {trees.map((tree) => {
          const cardKey = `${tree.metric_key}:${tree.used_unconfirmed_topology ? 'exp' : 'gov'}`
          const isHighlighted = highlightedKey === cardKey || highlightedKey === '__focus__'
          return (
            <AttributionFunnelCard
              key={cardKey}
              tree={tree}
              confirmedScope={ctx.comparison?.target_period ? detectedScope : undefined}
              pendingTopology={ctx.pending_topology}
              readOnly={readOnly}
              canOpenDecision={builder}
              previewBusy={Boolean(runningMap.preview)}
              forceDrillBusy={Boolean(runningMap.attribute)}
              highlighted={isHighlighted}
              defaultExpanded
              turnId={turnId}
              onPreviewProposed={() => void runAttribution(true, tree.metric_key)}
              onForceDrill={() => void runAttribution(false, tree.metric_key, { forceDrill: true })}
            />
          )
        })}
      </div>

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
          {showMenu && <div className="relative max-sm:w-full" ref={menuRef}>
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
                className="absolute bottom-full left-0 z-30 mb-1.5 max-h-[60dvh] w-72 overflow-y-auto max-sm:w-full rounded-md border bg-elev p-1.5 text-xs shadow-lg"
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
                  <div className="px-2 py-0.5 text-2xs font-semibold text-faint">{builder ? '核验与复用' : '选择要分析的指标'}</div>
                  {!chooseInline && controls}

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
          </div>}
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
