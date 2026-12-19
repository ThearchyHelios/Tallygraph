import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { AlertTriangle, ExternalLink, FlaskConical, Network, Scale, Search, ShieldCheck } from 'lucide-react'
import type {
  TurnAttributionContextOut,
  TurnAttributionTreeItem,
  TurnAuditRecord,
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

function formatVerdictLabel(raw: unknown): string {
  const s = String(raw ?? '').trim()
  return VERDICT_LABELS[s] ?? (s || '已核查')
}

function isExplicitAttributionQuestion(q?: string): boolean {
  const clean = (q ?? '').trim().toLowerCase()
  if (!clean) return false
  return ATTRIBUTION_WORDS.some((w) => clean.includes(w))
}

export function AttributionFunnelCard({
  tree,
  pendingTopology,
  readOnly = false,
  previewBusy = false,
  onPreviewProposed,
}: {
  tree: TurnAttributionTreeItem
  pendingTopology?: TurnPendingTopology | null
  readOnly?: boolean
  previewBusy?: boolean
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
          <Link
            to={`/decisions?trigger=${encodeURIComponent(`针对指标「${tree.metric_name || tree.metric_key}」异动（${formatVerdictLabel(l0.verdict_code ?? tree.verdict)}）制定应对决策`)}`}
            className="inline-flex items-center gap-1 rounded border border-[var(--accent)]/40 bg-accent-soft/20 px-1.5 py-0.5 font-medium text-[var(--accent)] hover:bg-accent-soft/40"
            title="带着本轮异动归因背景进入企业决策工作台，对比可行行动方案"
            data-attribution-to-decision=""
          >
            <Scale size={10} aria-hidden /> 进入企业决策推演
          </Link>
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
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [attachChecked, setAttachChecked] = useState(false)
  const autoTriggeredRef = useRef<string | null>(null)
  const followAbortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    setAttachChecked(false)
    return () => {
      followAbortRef.current?.abort()
      followAbortRef.current = null
    }
  }, [turnId])

  useAttachPlatformJob<{
    attribution_tree?: TurnAttributionTreeItem
    pending_topology?: TurnPendingTopology
  }>({
    enabled: Boolean(done && turnId && !readOnly),
    dedupeKey: turnId ? `turn_attribute:${turnId}` : null,
    onAttach: () => setBusyAction((prev) => prev ?? 'attribute'),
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
    onSettled: () => setBusyAction((prev) => (prev === 'attribute' || prev === 'preview' ? null : prev)),
  })

  useAttachPlatformJob<{ audit?: TurnAuditRecord }>({
    enabled: Boolean(done && turnId && !readOnly && builder),
    dedupeKey: turnId ? `turn_audit:${turnId}:blind_recompute` : null,
    onAttach: () => setBusyAction((prev) => prev ?? 'blind_recompute'),
    onSucceeded: (res) => {
      if (res?.audit) {
        let updated = false
        setCtx((prev) => {
          if (!prev) return prev
          updated = true
          return { ...prev, audits: [...prev.audits.filter((a) => a.kind !== 'blind_recompute'), res.audit!] }
        })
        if (!updated) loadContext()
      } else {
        loadContext()
      }
    },
    onError: (err) => toast.error(err),
    onSettled: () => setBusyAction((prev) => (prev === 'blind_recompute' ? null : prev)),
  })

  useAttachPlatformJob<{ audit?: TurnAuditRecord }>({
    enabled: Boolean(done && turnId && !readOnly && builder),
    dedupeKey: turnId ? `turn_audit:${turnId}:adversary` : null,
    onAttach: () => setBusyAction((prev) => prev ?? 'adversary'),
    onSucceeded: (res) => {
      if (res?.audit) {
        let updated = false
        setCtx((prev) => {
          if (!prev) return prev
          updated = true
          return { ...prev, audits: [...prev.audits.filter((a) => a.kind !== 'adversary'), res.audit!] }
        })
        if (!updated) loadContext()
      } else {
        loadContext()
      }
    },
    onError: (err) => toast.error(err),
    onSettled: () => setBusyAction((prev) => (prev === 'adversary' ? null : prev)),
  })

  const loadContext = useCallback(() => {
    if (!done || !turnId) return () => {}
    let alive = true
    api.chatTurns.attributionContext(turnId).then(
      (res) => {
        if (alive) setCtx(res)
      },
      () => {},
    )
    return () => {
      alive = false
    }
  }, [done, turnId])

  useEffect(() => loadContext(), [loadContext])
  useOnReconnect(() => { if (done && turnId && !ctx) loadContext() })

  const runAttribution = async (allowProposed = false) => {
    if (!turnId || busyAction) return
    setBusyAction(allowProposed ? 'preview' : 'attribute')
    try {
      const job = await api.chatTurns.attributeBackground(turnId, {
        metric_key: ctx?.candidate_metric?.key,
        allow_proposed: allowProposed,
      })
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const ac = new AbortController()
      followAbortRef.current?.abort()
      followAbortRef.current = ac
      const { result: res } = await followPlatformJob<{
        ok: boolean
        attribution_tree: TurnAttributionTreeItem
        attribution_run_id: string
        tier: string
        summary_markdown: string
        pending_topology: TurnPendingTopology
      }>(job, {
        signal: ac.signal,
        onUpdate: (j) => useBackgroundTasks.getState().upsertPlatformJob(j),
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
      setBusyAction(null)
    }
  }

  // 用户显式追问异动原因时，本轮结束自动内嵌生成四步漏斗归因卡片
  useEffect(() => {
    if (
      !done
      || !turnId
      || readOnly
      || !attachChecked
      || busyAction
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
  }, [done, turnId, readOnly, attachChecked, busyAction, ctx?.turn_id, ctx?.candidate_metric?.key])

  const runAudit = async (kind: 'blind_recompute' | 'adversary') => {
    if (!turnId || busyAction) return
    setBusyAction(kind)
    try {
      const job = await api.chatTurns.auditBackground(turnId, { kind })
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const ac = new AbortController()
      followAbortRef.current?.abort()
      followAbortRef.current = ac
      const { result: res } = await followPlatformJob<{ ok: boolean; audit: TurnAuditRecord }>(job, {
        signal: ac.signal,
        onUpdate: (j) => useBackgroundTasks.getState().upsertPlatformJob(j),
      })
      if (res?.audit) {
        setCtx((prev) => {
          if (!prev) return prev
          const others = prev.audits.filter((a) => a.kind !== kind)
          return { ...prev, audits: [...others, res.audit] }
        })
      } else {
        loadContext()
      }
      toast.ok(kind === 'blind_recompute' ? '双盲独立复算已完成' : '反方审稿核查已完成')
    } catch (e) {
      if (!(e instanceof DOMException && e.name === 'AbortError')) toast.error(e)
    } finally {
      setBusyAction(null)
    }
  }

  const runSolidify = async () => {
    if (!turnId || busyAction) return
    if (!(await canLeave('/studio/'))) return
    setBusyAction('solidify')
    try {
      const res = await api.chatTurns.solidify(turnId)
      void refreshCatalog()
      toast.ok(`已固化为受管工作流「${res.workflow.name}」`)
      navigate(`/studio/${res.workflow.workflow_id}`, leavePass())
    } catch (e) {
      toast.error(e)
    } finally {
      setBusyAction(null)
    }
  }

  if (!done || !turnId || !ctx) return null

  const trees = ctx.attribution_trees ?? []
  const audits: TurnAuditRecord[] = ctx.audits ?? []
  const hint = ctx.anomaly_hint
  const showHintBanner = Boolean(!readOnly && trees.length === 0 && hint?.is_anomaly)
  const showBuilderBar = Boolean(builder && !readOnly && ctx.has_queries)

  if (!trees.length && !audits.length && !showHintBanner && !showBuilderBar) return null

  return (
    <div className="w-full basis-full space-y-2" data-chat-turn-attribution="">
      {showHintBanner && hint && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--warn)]/40 bg-elev px-3 py-2 text-xs"
             data-chat-anomaly-banner="">
          <div className="text-dim">
            检测到指标「<strong className="text-fg">{hint.metric_name}</strong>」在 {hint.period} 显著偏离历史稳健基线
            {hint.z_mad != null ? `（稳健 z = ${hint.z_mad}）` : ''}
          </div>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={busyAction !== null}
            onClick={() => void runAttribution(false)}
            data-chat-anomaly-drill=""
          >
            {busyAction === 'attribute' ? <Spinner size={11} /> : <Search size={11} aria-hidden />} 一键多跳归因下钻
          </button>
        </div>
      )}

      {trees.map((tree) => (
        <AttributionFunnelCard
          key={`${tree.alias}:${tree.used_unconfirmed_topology ? 'exp' : 'gov'}`}
          tree={tree}
          pendingTopology={ctx.pending_topology}
          readOnly={readOnly}
          previewBusy={busyAction === 'preview'}
          onPreviewProposed={() => void runAttribution(true)}
        />
      ))}

      {audits.map((audit) => (
        <details key={audit.kind} className="rounded-md border bg-panel text-xs" open data-chat-turn-audit={audit.kind}>
          <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-2 px-3 py-2 font-medium text-fg">
            <span>{audit.label}结论</span>
            <Link
              to={`/runs/${audit.run_id}`}
              onClick={(e) => e.stopPropagation()}
              className="inline-flex items-center gap-1 text-2xs font-normal text-[var(--accent)] hover:underline"
            >
              查看审计记录 <ExternalLink size={10} aria-hidden />
            </Link>
          </summary>
          <div className="border-t px-3 py-2 text-dim">
            <Markdown text={audit.markdown} dense />
          </div>
        </details>
      ))}

      {showBuilderBar && (
        <div className="flex flex-wrap items-center gap-1.5 pt-0.5 text-2xs" data-chat-turn-verify-actions="">
          {ctx.candidate_metric && trees.length === 0 && !showHintBanner && (
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              disabled={busyAction !== null}
              onClick={() => void runAttribution(false)}
              title="对该轮命中的语义指标执行四步漏斗跨源异动归因与对照组背景噪声剪除"
            >
              {busyAction === 'attribute' ? <Spinner size={11} /> : <Network size={11} aria-hidden />} 异动归因
            </button>
          )}
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={busyAction !== null}
            onClick={() => void runAudit('blind_recompute')}
            title="对本轮查询独立复算并执行 SQL 抽象语法树语义等价对账"
            data-chat-blind-recompute=""
          >
            {busyAction === 'blind_recompute' ? <Spinner size={11} /> : <ShieldCheck size={11} aria-hidden />} 双盲复算
          </button>
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={busyAction !== null}
            onClick={() => void runAudit('adversary')}
            title="核查关联膨胀求和、存量跨期误加、空区间假零及缺失有效记录过滤条件"
            data-chat-adversary=""
          >
            {busyAction === 'adversary' ? <Spinner size={11} /> : <AlertTriangle size={11} aria-hidden />} 反方审稿
          </button>
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={busyAction !== null}
            onClick={() => void runSolidify()}
            title="将本轮查实的取数证据编译固化为带受控口径卡与出具契约的工作流，并在编排画布中打开"
            data-chat-solidify-governed=""
          >
            {busyAction === 'solidify' ? <Spinner size={11} /> : <FlaskConical size={11} aria-hidden />} 固化为受管工作流
          </button>
        </div>
      )}
    </div>
  )
}
