import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  AlertTriangle, Check, CheckCircle2, Download, FileCheck2, GitFork, Layers,
  Lock, Network, Play, Plus, RefreshCw, Search, ShieldCheck, Sparkles, Terminal, Workflow as WorkflowIcon, X,
} from 'lucide-react'
import clsx from 'clsx'
import { createHarnessClient } from '@agentlab/sdk'
import type {
  AttributionTree,
  EvidenceEntry,
  HarnessEvent,
  HarnessMode,
  HarnessSession,
  HarnessSessionSummary,
  IssuanceTier,
  PermissionDecision,
  PermissionRequest,
  SolidifiedWorkflow,
} from '@agentlab/sdk'
import { Spinner, toast } from '../../components/ui'

const MODE_META: Record<HarnessMode, { label: string; hint: string }> = {
  governed: {
    label: '受管出具',
    hint: '强制引用填值与认知诊断门禁，违规自动打回重修并出具三档契约',
  },
  explore: {
    label: '探索直查',
    hint: '敏捷取数探索，无歧义数值自动绑定单元格出处',
  },
  architect: {
    label: '编排架构',
    hint: '面向数据目录治理、口径等价证明、开放语义互转与工作流固化',
  },
}

const TIER_LABEL: Record<IssuanceTier, { text: string; cls: string }> = {
  formal: { text: '完整出具', cls: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/30' },
  degraded: { text: '降档出具', cls: 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30' },
  withheld: { text: '不予出具', cls: 'bg-red-500/15 text-red-600 dark:text-red-400 border-red-500/30' },
}

interface PendingOntologyCandidate {
  id: string
  subject_kind: 'entity' | 'metric'
  subject_key: string
  target_kind: 'relation' | 'event_binding' | 'link'
  title: string
  badge: string
  fanoutRisk?: boolean
}

function AttributionFunnelCard({
  tree,
  onSelectAlias,
}: {
  tree: AttributionTree
  onSelectAlias: (alias: string) => void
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

  return (
    <div className="space-y-2.5 rounded-md border bg-elev p-3 text-xs" data-attribution-funnel-card={tree.alias}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-semibold text-fg">
          <Network size={14} className="text-accent" aria-hidden />
          <span>四步漏斗归因证据树（{tree.alias} · {tree.metric_name || tree.metric_key}）</span>
        </div>
        <div className="flex items-center gap-1.5 text-2xs">
          {tree.used_unconfirmed_topology && (
            <span className="rounded border border-amber-500/40 bg-amber-500/10 px-1.5 py-0.5 text-amber-600">
              含未确认候选拓扑
            </span>
          )}
          <button
            type="button"
            className="mono rounded border bg-panel px-1.5 py-0.5 text-dim hover:bg-hover"
            onClick={() => onSelectAlias(tree.alias)}
          >
            查看工件 {tree.alias}
          </button>
        </div>
      </div>

      <div className="grid gap-2 sm:grid-cols-2">
        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">1. 异动门禁（{String(l0.query_ref ?? 'Q1')}）</div>
          <div className="mt-1 text-dim">
            基期 {String(l0.base_period ?? '')}（{String(l0.base_value ?? '')}） → 目标期 {String(l0.target_period ?? '')}（{String(l0.target_value ?? '')}）
            · 判定：{String(l0.verdict_code ?? tree.verdict)}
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
          <div className="font-semibold text-fg">3. 异动对象队列定位</div>
          <div className="mt-1 text-dim">
            {Boolean(l2.performed)
              ? `异动组 ${anomCohort.length} 个（${anomCohort.slice(0, 5).join('、')}） · 正常对照组 ${String(l2.control_count ?? 0)} 个`
              : '已在门禁阶段早停'}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">4. 多跳拓扑与事件富集</div>
          <div className="mt-1 text-dim">
            穿透 {hops.length} 跳 · 显著富集异常事件 {enriched.length} 类 · 已剪除背景噪声 {pruned.length} 类
          </div>
        </div>
      </div>

      {enriched.length > 0 && (
        <div className="space-y-1 rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-emerald-600 dark:text-emerald-400">通过对照组检验的显著富集异常事件</div>
          {enriched.map((ev, idx) => (
            <div key={idx} className="flex flex-wrap items-center justify-between gap-2 text-dim">
              <span>
                · 【第 {String(ev.hop ?? 0)} 跳 · {String(ev.datasource)}.{String(ev.table_name)}】
                <strong className="ml-1 text-fg">{String(ev.event_type)}</strong>
                （异动组 {String(ev.anom_hit_entities)}/{String(ev.anom_cohort_size)}，对照组 {String(ev.ctrl_hit_entities)}/{String(ev.ctrl_cohort_size)}，富集 {String(ev.lift)} 倍）
              </span>
              {typeof ev.sample_query_ref === 'string' && (
                <button
                  type="button"
                  className="mono rounded border px-1.5 py-0.5 hover:bg-hover"
                  onClick={() => onSelectAlias(String(ev.sample_query_ref))}
                >
                  样本 {String(ev.sample_query_ref)}
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {pruned.length > 0 && (
        <details className="rounded border bg-panel p-2 text-2xs">
          <summary className="cursor-pointer font-medium text-dim">
            查看已被正常对照组排除的全局背景噪声事件（{pruned.length} 类）
          </summary>
          <div className="mt-1.5 space-y-1 text-faint">
            {pruned.map((pev, idx) => (
              <div key={idx}>
                · <span className="mono text-dim">{String(pev.event_type)}</span>：{String(pev.reason ?? '')}
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  )
}

export function HarnessPage() {
  const { sessionId } = useParams<{ sessionId?: string }>()
  const navigate = useNavigate()
  const client = useMemo(() => createHarnessClient(), [])

  const [sessions, setSessions] = useState<HarnessSessionSummary[]>([])
  const [current, setCurrent] = useState<HarnessSession | null>(null)
  const [loading, setLoading] = useState(true)
  const [running, setRunning] = useState(false)
  const [prompt, setPrompt] = useState('')
  const [liveEvents, setLiveEvents] = useState<HarnessEvent[]>([])
  const [pendingPerms, setPendingPerms] = useState<PermissionRequest[]>([])
  const [selectedAlias, setSelectedAlias] = useState<string | null>(null)
  const [evidenceDetail, setEvidenceDetail] = useState<{
    alias: string
    entry: EvidenceEntry
    snapshot?: {
      columns: string[]
      rows: unknown[][]
      row_count: number
      sql: string
      source: string
      elapsed_ms: number
    }
    sha256_verified: boolean
  } | null>(null)
  const [verifyState, setVerifyState] = useState<{
    ok: boolean
    message: string
    artifactsTotal: number
  } | null>(null)
  const [solidifyName, setSolidifyName] = useState('')
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [pendingOntology, setPendingOntology] = useState<PendingOntologyCandidate[]>([])
  const [anomalyHint, setAnomalyHint] = useState<{ metric_key: string; metric_name: string; period: string; z_mad: number } | null>(null)

  const refreshPendingOntology = useCallback(async () => {
    try {
      const ont = await client.ontology.inspect(true)
      const candidates: PendingOntologyCandidate[] = []
      const rels = Array.isArray(ont.entity_relations) ? (ont.entity_relations as Record<string, unknown>[]) : []
      for (const r of rels) {
        if (r.status === 'proposed' && typeof r.id === 'string') {
          const pe = (r.probe_evidence ?? {}) as Record<string, unknown>
          const hitPct = pe.probed ? `命中率 ${Math.round(Number(pe.join_hit_rate ?? 0) * 100)}%` : '待探查'
          candidates.push({
            id: r.id,
            subject_kind: 'entity',
            subject_key: String(r.from_entity_key ?? ''),
            target_kind: 'relation',
            title: `拓扑关系：${String(r.from_entity_key)} --[${String(r.relation_type)}]--> ${String(r.target_entity_key)}（${String(r.join_source_name)}.${String(r.join_table)}）`,
            badge: `${hitPct}${pe.empirical_cardinality ? ` · 实测 ${String(pe.empirical_cardinality)}` : ''}`,
            fanoutRisk: Boolean(pe.fanout_risk),
          })
        }
      }
      const evts = Array.isArray(ont.event_bindings) ? (ont.event_bindings as Record<string, unknown>[]) : []
      for (const ev of evts) {
        if (ev.status === 'proposed' && typeof ev.id === 'string') {
          const pe = (ev.probe_evidence ?? {}) as Record<string, unknown>
          candidates.push({
            id: ev.id,
            subject_kind: 'entity',
            subject_key: String(ev.entity_key ?? ''),
            target_kind: 'event_binding',
            title: `事件流绑定：${String(ev.entity_key)} → ${String(ev.source_name)}.${String(ev.table_name)}`,
            badge: pe.probed ? `记录 ${String(pe.total_rows ?? 0)} 行 · 类型 ${String(pe.distinct_event_types ?? 0)} 种` : '待探查',
          })
        }
      }
      const mlinks = Array.isArray(ont.semantic_metric_links) ? (ont.semantic_metric_links as Record<string, unknown>[]) : []
      for (const lk of mlinks) {
        if (lk.status === 'proposed' && typeof lk.id === 'string') {
          candidates.push({
            id: lk.id,
            subject_kind: 'metric',
            subject_key: String(lk.from_metric_key ?? ''),
            target_kind: 'link',
            title: `指标关系：${String(lk.from_metric_key)} --[${String(lk.kind)}]--> ${String(lk.target_metric_key)}`,
            badge: lk.kind === 'factor' ? `因子角色 ${String(lk.role ?? 'multiplier')}` : `领先 ${String(lk.lag_periods ?? 0)} 期`,
          })
        }
      }
      setPendingOntology(candidates)
    } catch {
      // ignore ontology fetch failure on initial mount
    }
  }, [client])

  const refreshList = useCallback(async () => {
    const res = await client.sessions.list(40)
    setSessions(res.sessions)
    return res.sessions
  }, [client])

  const loadSession = useCallback(
    async (id: string) => {
      const detail = await client.sessions.get(id)
      setCurrent(detail)
      setPendingPerms(detail.pending_permissions ?? [])
      setVerifyState(null)
      const aliases = Object.keys(detail.evidence_catalog ?? {})
      if (aliases.length > 0) {
        setSelectedAlias((prev) => (prev && detail.evidence_catalog[prev] ? prev : aliases[aliases.length - 1]))
      } else {
        setSelectedAlias(null)
        setEvidenceDetail(null)
      }
    },
    [client],
  )

  useEffect(() => {
    let cancelled = false
    void (async () => {
      setLoading(true)
      try {
        const list = await refreshList()
        void refreshPendingOntology()
        if (cancelled) return
        if (sessionId) {
          await loadSession(sessionId)
        } else if (list.length > 0) {
          navigate(`/harness/${list[0].id}`, { replace: true })
        } else {
          const created = await client.sessions.create({ mode: 'governed' })
          if (!cancelled) navigate(`/harness/${created.id}`, { replace: true })
        }
      } catch (err) {
        if (!cancelled) toast.error(err instanceof Error ? err.message : '加载会话失败')
      } finally {
        if (!cancelled) setLoading(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [sessionId, client, loadSession, navigate, refreshList])

  useEffect(() => {
    if (!current || !selectedAlias || !current.evidence_catalog?.[selectedAlias]) {
      setEvidenceDetail(null)
      return
    }
    let cancelled = false
    void client.sessions
      .getEvidence(current.id, selectedAlias)
      .then((res) => {
        if (!cancelled) setEvidenceDetail(res)
      })
      .catch(() => {
        if (!cancelled) setEvidenceDetail(null)
      })
    return () => {
      cancelled = true
    }
  }, [client, current, selectedAlias])

  const handleNewSession = async () => {
    try {
      const created = await client.sessions.create({ mode: current?.mode ?? 'governed' })
      await refreshList()
      navigate(`/harness/${created.id}`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '新建会话失败')
    }
  }

  const handleModeChange = async (mode: HarnessMode) => {
    if (!current || current.mode === mode || running) return
    try {
      const updated = await client.sessions.update(current.id, { mode })
      setCurrent(updated)
      await refreshList()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '切换模式失败')
    }
  }

  const handleFork = async () => {
    if (!current || running) return
    try {
      const forked = await client.sessions.fork(current.id)
      await refreshList()
      toast.ok('已分叉会话并继承全部已入账证据')
      navigate(`/harness/${forked.id}`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '分叉会话失败')
    }
  }

  const executePrompt = async (text: string) => {
    if (!current || !text.trim() || running) return
    setRunning(true)
    setLiveEvents([])
    try {
      for await (const ev of client.sessions.streamTurn(current.id, text.trim(), {
        mode: current.mode,
        interactivePermissions: true,
      })) {
        setLiveEvents((prev) => [...prev.slice(-40), ev])
        if (ev.type === 'permission.asked') {
          const req = (ev.data?.request as PermissionRequest | undefined) ?? null
          if (req) setPendingPerms((prev) => [...prev.filter((p) => p.id !== req.id), req])
        } else if (ev.type === 'permission.replied') {
          const req = (ev.data?.request as PermissionRequest | undefined) ?? null
          if (req) setPendingPerms((prev) => prev.filter((p) => p.id !== req.id))
        } else if (ev.type === 'anomaly.detected') {
          const d = ev.data ?? {}
          if (typeof d.metric_key === 'string') {
            setAnomalyHint({
              metric_key: d.metric_key,
              metric_name: String(d.metric_name || d.metric_key),
              period: String(d.period ?? ''),
              z_mad: Number(d.z_mad ?? 0),
            })
          }
        }
      }
      await loadSession(current.id)
      await refreshList()
      await refreshPendingOntology()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '执行失败')
    } finally {
      setRunning(false)
    }
  }

  const handleSend = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!prompt.trim()) return
    const q = prompt
    setPrompt('')
    await executePrompt(q)
  }

  const handlePermissionDecision = async (reqId: string, decision: PermissionDecision) => {
    if (!current) return
    try {
      await client.sessions.replyPermission(current.id, reqId, decision)
      setPendingPerms((prev) => prev.filter((p) => p.id !== reqId))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '提交权限审批失败')
    }
  }

  const handleVerify = async () => {
    if (!current) return
    setBusyAction('verify')
    try {
      const res = await client.sessions.verify(current.id)
      setVerifyState({
        ok: Boolean(res.ok),
        message: res.manifest?.message ?? (res.ok ? '事件清单与工件校验一致' : '尚未生成可封存轮次'),
        artifactsTotal: res.artifacts_total ?? 0,
      })
      if (res.ok) toast.ok('封存哈希与全部内容寻址工件校验通过')
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '校验失败')
    } finally {
      setBusyAction(null)
    }
  }

  const handleSolidify = async () => {
    if (!current) return
    setBusyAction('solidify')
    try {
      const res: SolidifiedWorkflow = await client.sessions.solidify(current.id, {
        name: solidifyName.trim() || undefined,
      })
      setSolidifyName('')
      await loadSession(current.id)
      await refreshList()
      toast.ok(`已固化为受管工作流「${res.name}」`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '固化工作流失败')
    } finally {
      setBusyAction(null)
    }
  }

  const handleWorkspaceSync = async () => {
    setBusyAction('sync')
    try {
      await client.workspace.sync()
      await refreshPendingOntology()
      toast.ok('已将工作区声明文件同步至运行库')
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '同步工作区失败')
    } finally {
      setBusyAction(null)
    }
  }

  const handleOntologyDiscover = async () => {
    setBusyAction('discover')
    try {
      const res = await client.ontology.discover()
      await refreshPendingOntology()
      const cnt = Number(res.applied_count ?? 0)
      toast.ok(cnt > 0 ? `已自动发现并实测探查 ${cnt} 项候选对象关系与事件流` : '已完成拓扑探查，当前无新增候选项')
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '自动发现对象关系失败')
    } finally {
      setBusyAction(null)
    }
  }

  const handleOntologyQuickReview = async (item: PendingOntologyCandidate, status: 'confirmed' | 'rejected') => {
    setBusyAction(`review:${item.id}`)
    try {
      await client.ontology.review({
        subject_kind: item.subject_kind,
        subject_key: item.subject_key,
        target_kind: item.target_kind,
        item_id: item.id,
        status,
      })
      await refreshPendingOntology()
      toast.ok(status === 'confirmed' ? '已确认生效，现可参与受管异动归因穿透' : '已驳回该候选拓扑项')
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '审阅失败')
    } finally {
      setBusyAction(null)
    }
  }

  if (loading && !current) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-sm text-dim">
        <Spinner />正在加载 Harness 工作台…
      </div>
    )
  }

  const evidenceEntries = Object.entries(current?.evidence_catalog ?? {})

  return (
    <div className="flex h-full min-h-0 bg-bg text-fg" data-harness-page="">
      {/* 左栏：会话列表与工作区同步 */}
      <aside className="flex w-64 shrink-0 flex-col border-r bg-panel">
        <div className="flex items-center justify-between border-b px-3 py-2.5">
          <div className="flex items-center gap-2">
            <Terminal size={15} className="text-accent" aria-hidden />
            <span className="text-sm font-semibold">Harness 会话</span>
          </div>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => void handleNewSession()}
            disabled={running}
          >
            <Plus size={13} aria-hidden /> 新建
          </button>
        </div>

        <div className="flex-1 space-y-1 overflow-y-auto p-2">
          {sessions.map((s) => {
            const active = s.id === current?.id
            const tierBadge = s.latest_tier ? TIER_LABEL[s.latest_tier] : null
            return (
              <button
                key={s.id}
                type="button"
                onClick={() => navigate(`/harness/${s.id}`)}
                className={clsx(
                  'w-full rounded-md border px-2.5 py-2 text-left text-xs transition-colors',
                  active
                    ? 'border-[var(--accent)] bg-elev text-fg'
                    : 'border-transparent hover:bg-hover text-dim',
                )}
              >
                <div className="truncate font-medium text-fg">{s.title}</div>
                <div className="mt-1 flex items-center gap-1.5 text-2xs text-faint">
                  <span>{MODE_META[s.mode]?.label ?? s.mode}</span>
                  <span>·</span>
                  <span className="tnum">证据 {s.evidence_count}</span>
                  {tierBadge && (
                    <span className={clsx('ml-auto rounded border px-1 py-0.5 text-2xs', tierBadge.cls)}>
                      {tierBadge.text}
                    </span>
                  )}
                </div>
              </button>
            )
          })}
        </div>

        <div className="border-t p-2.5 text-2xs text-faint">
          <div className="flex items-center justify-between gap-2">
            <span>声明式工作区（.agentlab）</span>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              disabled={busyAction === 'sync'}
              onClick={() => void handleWorkspaceSync()}
            >
              {busyAction === 'sync' ? <Spinner size={11} /> : <RefreshCw size={11} aria-hidden />} 同步
            </button>
          </div>
        </div>
      </aside>

      {/* 中栏：模式顶栏、流式事件、核查子 Agent 与输入区 */}
      <section className="flex min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center justify-between gap-2 border-b bg-panel px-4 py-2.5">
          <div className="flex items-center gap-1.5" role="group" aria-label="会话模式">
            {(Object.keys(MODE_META) as HarnessMode[]).map((m) => (
              <button
                key={m}
                type="button"
                disabled={running}
                title={MODE_META[m].hint}
                onClick={() => void handleModeChange(m)}
                className={clsx(
                  'rounded-md border px-2.5 py-1 text-xs font-medium transition-colors',
                  current?.mode === m
                    ? 'border-[var(--accent)] bg-elev text-fg'
                    : 'border-transparent text-dim hover:bg-hover',
                )}
              >
                {MODE_META[m].label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              className="btn btn-sm"
              disabled={running || !current}
              title="执行四步确定性漏斗异动归因（MAD 门禁、因子拆解、异动实体定位、跨源多跳事件富集剪除）"
              onClick={() => void executePrompt('@investigator')}
            >
              <Search size={13} aria-hidden /> 异动归因
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={busyAction === 'discover' || running}
              title="自动扫描数据源与指标闭合，生成附带只读 SQL 探针证据的候选拓扑"
              onClick={() => void handleOntologyDiscover()}
            >
              {busyAction === 'discover' ? <Spinner size={12} /> : <Network size={13} aria-hidden />} 自动发现拓扑
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={running || !current}
              title="隔离主会话 SQL，独立取数并执行 AST 语义等价对账"
              onClick={() => void executePrompt('@blind-recompute')}
            >
              <ShieldCheck size={13} aria-hidden /> 双盲复算
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={running || !current}
              title="挑战主结论可能遗漏的过滤条件、空区间与混杂维度"
              onClick={() => void executePrompt('@adversary')}
            >
              <AlertTriangle size={13} aria-hidden /> 反方审稿
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={running || !current}
              onClick={() => void handleFork()}
            >
              <GitFork size={13} aria-hidden /> 分叉
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={busyAction === 'verify' || !current?.latest_run_id}
              onClick={() => void handleVerify()}
            >
              {busyAction === 'verify' ? <Spinner size={12} /> : <FileCheck2 size={13} aria-hidden />} 核验封存
            </button>
            {current?.latest_run_id && (
              <a
                href={client.sessions.bundleUrl(current.id)}
                className="btn btn-sm"
                download
              >
                <Download size={13} aria-hidden /> 导出可验证报告
              </a>
            )}
          </div>
        </header>

        {verifyState && (
          <div
            className={clsx(
              'flex items-center gap-2 border-b px-4 py-2 text-xs',
              verifyState.ok ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' : 'bg-amber-500/10 text-amber-700',
            )}
          >
            <CheckCircle2 size={14} aria-hidden />
            <span>封存核验：{verifyState.message}（已核对 SHA-256 工件 {verifyState.artifactsTotal} 件）</span>
          </div>
        )}

        {anomalyHint && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b bg-amber-500/10 px-4 py-2 text-xs">
            <span>
              异动线索：检测到指标「{anomalyHint.metric_name}」在 {anomalyHint.period} 偏离稳健历史基线（稳健 z={anomalyHint.z_mad}）。
            </span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={running}
                onClick={() => {
                  const targetKey = anomalyHint.metric_key
                  const targetP = anomalyHint.period
                  setAnomalyHint(null)
                  void executePrompt(`@investigator 归因排查指标 ${targetKey} 在 ${targetP} 的异动原因`)
                }}
              >
                启动四步漏斗归因
              </button>
              <button type="button" className="btn btn-sm btn-ghost" aria-label="关闭异动提示" onClick={() => setAnomalyHint(null)}>
                <X size={12} aria-hidden />
              </button>
            </div>
          </div>
        )}

        {pendingOntology.length > 0 && (
          <details className="border-b bg-panel px-4 py-2 text-xs">
            <summary className="cursor-pointer font-medium text-fg">
              待人工确认的候选对象关系与事件流绑定（共 {pendingOntology.length} 项 · 确认后激活受管归因穿透）
            </summary>
            <div className="mt-2 max-h-40 space-y-1.5 overflow-y-auto pb-1">
              {pendingOntology.slice(0, 12).map((cand) => (
                <div key={cand.id} className="flex flex-wrap items-center justify-between gap-2 rounded border bg-elev px-2.5 py-1.5 text-2xs">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium text-fg">{cand.title}</span>
                    <span className="rounded border bg-panel px-1.5 py-0.5 text-dim">{cand.badge}</span>
                    {cand.fanoutRisk && (
                      <span className="rounded border border-amber-500/40 px-1.5 py-0.5 text-amber-600">扇出风险</span>
                    )}
                  </div>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      className="btn btn-sm text-emerald-600"
                      disabled={busyAction === `review:${cand.id}`}
                      aria-label={`确认候选 ${cand.title}`}
                      onClick={() => void handleOntologyQuickReview(cand, 'confirmed')}
                    >
                      <Check size={11} aria-hidden /> 确认
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost text-dim"
                      disabled={busyAction === `review:${cand.id}`}
                      aria-label={`驳回候选 ${cand.title}`}
                      onClick={() => void handleOntologyQuickReview(cand, 'rejected')}
                    >
                      <X size={11} aria-hidden /> 驳回
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </details>
        )}

        {/* 对话与实时认知诊断流 */}
        <div className="flex-1 space-y-4 overflow-y-auto p-4">
          {(current?.turns ?? []).length === 0 && !running && (
            <div className="mx-auto mt-12 max-w-xl rounded-lg border bg-panel p-5">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <Sparkles size={16} className="text-accent" aria-hidden />
                <span>数据来源可依；语义、追溯可查</span>
              </div>
              <p className="mt-2 text-xs leading-relaxed text-dim">
                当前处于「{MODE_META[current?.mode ?? 'governed'].label}」模式：所有算术下沉至受控 SQL、口径卡与确定性分析算子；每次查询自动执行数据目录七类语义检查与受管口径等价证明，成果按完整、降档、不予出具三档封存。
              </p>
            </div>
          )}

          {(current?.turns ?? []).map((t) => {
            const tierInfo = TIER_LABEL[t.tier] ?? TIER_LABEL.formal
            return (
              <article key={t.id} className="space-y-2 rounded-lg border bg-panel p-4">
                <div className="flex items-center justify-between gap-2 border-b pb-2 text-xs">
                  <span className="font-medium text-fg">{t.prompt}</span>
                  <div className="flex items-center gap-2">
                    <span className={clsx('rounded border px-1.5 py-0.5 text-2xs font-medium', tierInfo.cls)}>
                      {tierInfo.text}
                    </span>
                    {t.seal?.manifest_hash && (
                      <span className="mono text-2xs text-faint" title={t.seal.manifest_hash}>
                        SHA256 {t.seal.manifest_hash.slice(0, 12)}…
                      </span>
                    )}
                  </div>
                </div>

                <pre className="whitespace-pre-wrap font-sans text-xs leading-relaxed text-fg">
                  {t.answer}
                </pre>

                {t.attribution_tree && (
                  <AttributionFunnelCard
                    tree={t.attribution_tree}
                    onSelectAlias={(alias) => setSelectedAlias(alias)}
                  />
                )}

                {t.reconciliation?.compared && (
                  <div className="rounded-md border bg-elev p-2.5 text-xs">
                    <div className="font-medium">
                      双盲 SQL 语义对账（对比 {t.reconciliation.primary_alias}）：
                      {t.reconciliation.sql_equivalent ? ' AST 语义完全等价' : ' 存在口径差异'}
                    </div>
                    {(t.reconciliation.differences ?? []).map((d, idx) => (
                      <div key={idx} className="mt-1 text-2xs text-dim">
                        · 【{d.aspect}】{d.text}
                      </div>
                    ))}
                  </div>
                )}

                {(t.diagnostics ?? []).length > 0 && (
                  <div className="space-y-1 rounded-md border bg-elev p-2.5 text-2xs">
                    <div className="font-semibold text-dim">认知 LSP 诊断记录（{t.diagnostics.length} 项）</div>
                    {t.diagnostics.map((d, i) => (
                      <div key={i} className="text-dim">
                        · 【{d.code}】{d.message}
                      </div>
                    ))}
                  </div>
                )}
              </article>
            )
          })}

          {pendingPerms.map((req) => (
            <div key={req.id} className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3.5 text-xs">
              <div className="flex items-center gap-2 font-semibold">
                <Lock size={14} aria-hidden />
                <span>权限门禁确认：{req.summary}</span>
              </div>
              <div className="mono mt-1 text-2xs text-dim">工具：{req.tool_name}</div>
              <div className="mt-2.5 flex items-center gap-2">
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  onClick={() => void handlePermissionDecision(req.id, 'once')}
                >
                  本次允许
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => void handlePermissionDecision(req.id, 'always')}
                >
                  本会话始终允许
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => void handlePermissionDecision(req.id, 'reject')}
                >
                  拒绝
                </button>
              </div>
            </div>
          ))}

          {running && (
            <div className="rounded-lg border bg-panel p-3 text-xs">
              <div className="flex items-center gap-2 font-medium text-fg">
                <Spinner size={13} /> 正在执行受控推理与认知核查…
              </div>
              <div className="mt-2 space-y-1 text-2xs text-dim">
                {liveEvents.slice(-8).map((ev) => (
                  <div key={ev.seq} className="mono truncate">
                    #{ev.seq} {ev.type}
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* 底部输入栏 */}
        <form onSubmit={(e) => void handleSend(e)} className="border-t bg-panel p-3">
          <div className="flex items-center gap-2">
            <input
              type="text"
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              disabled={running}
              placeholder="输入数据分析、目录核查或口径证明指令（支持 @blind-recompute 双盲复算）…"
              className="input flex-1 text-xs"
            />
            <button
              type="submit"
              className="btn btn-primary"
              disabled={running || !prompt.trim()}
            >
              {running ? <Spinner size={13} /> : <Play size={13} aria-hidden />} 执行
            </button>
          </div>
        </form>
      </section>

      {/* 右栏：会话证据台账下钻与一键固化 DAG 工作流 */}
      <aside className="flex w-80 shrink-0 flex-col border-l bg-panel">
        <div className="border-b px-3 py-2.5">
          <div className="flex items-center gap-2 text-sm font-semibold">
            <Layers size={15} className="text-accent" aria-hidden />
            <span>证据台账与工作流固化</span>
          </div>
        </div>

        {/* 固化为受管 DAG 工作流（3A 双核协同） */}
        <div className="border-b p-3 text-xs">
          <div className="font-medium text-fg">固化为受管工作流</div>
          <p className="mt-1 text-2xs text-faint">
            将当前会话已核实的查询快照编译为含口径卡与三档出具契约的不可变编排图。
          </p>
          <div className="mt-2 flex items-center gap-1.5">
            <input
              type="text"
              value={solidifyName}
              onChange={(e) => setSolidifyName(e.target.value)}
              placeholder="工作流名称（可选）"
              className="input flex-1 text-2xs"
            />
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={busyAction === 'solidify' || evidenceEntries.length === 0}
              onClick={() => void handleSolidify()}
            >
              {busyAction === 'solidify' ? <Spinner size={11} /> : <WorkflowIcon size={12} aria-hidden />} 固化
            </button>
          </div>
          {(current?.solidified_workflows ?? []).length > 0 && (
            <div className="mt-2 space-y-1">
              {current?.solidified_workflows.map((wf) => (
                <Link
                  key={wf.workflow_id}
                  to={`/studio/${wf.workflow_id}`}
                  className="flex items-center justify-between rounded border bg-elev px-2 py-1 text-2xs hover:bg-hover"
                >
                  <span className="truncate font-medium">{wf.name}</span>
                  <span className="text-accent">前往画布 →</span>
                </Link>
              ))}
            </div>
          )}
        </div>

        {/* 证据条目列表（Q1..Qn / A1..An / M1..Mn） */}
        <div className="flex flex-wrap gap-1.5 border-b p-3">
          {evidenceEntries.length === 0 ? (
            <span className="text-2xs text-faint">尚未记录取数或分析快照</span>
          ) : (
            evidenceEntries.map(([alias, entry]) => (
              <button
                key={alias}
                type="button"
                onClick={() => setSelectedAlias(alias)}
                className={clsx(
                  'mono rounded border px-2 py-1 text-2xs font-semibold transition-colors',
                  selectedAlias === alias
                    ? 'border-[var(--accent)] bg-elev text-fg'
                    : 'border-hairline text-dim hover:bg-hover',
                )}
              >
                {alias} · {entry.kind}
              </button>
            ))
          )}
        </div>

        {/* 选中证据快照的单元格与口径下钻详情 */}
        <div className="flex-1 overflow-y-auto p-3 text-xs">
          {evidenceDetail ? (
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <span className="mono font-semibold text-fg">证据 {evidenceDetail.alias}</span>
                <span
                  className={clsx(
                    'rounded border px-1.5 py-0.5 text-2xs',
                    evidenceDetail.sha256_verified
                      ? 'border-emerald-500/30 text-emerald-600 dark:text-emerald-400'
                      : 'border-amber-500/30 text-amber-600',
                  )}
                >
                  {evidenceDetail.sha256_verified ? 'SHA-256 已核验' : '未核验'}
                </span>
              </div>

              {evidenceDetail.entry.caliber_proof && (
                <div className="rounded border bg-elev p-2 text-2xs">
                  <div className="font-medium text-fg">口径等价核查</div>
                  <div className="mt-0.5 text-dim">{evidenceDetail.entry.caliber_proof.summary}</div>
                </div>
              )}

              {evidenceDetail.snapshot?.sql && (
                <div>
                  <div className="mb-1 text-2xs font-medium text-faint">执行 SQL（源：{evidenceDetail.snapshot.source}）</div>
                  <pre className="mono overflow-x-auto rounded border bg-elev p-2 text-2xs">
                    {evidenceDetail.snapshot.sql}
                  </pre>
                </div>
              )}

              {evidenceDetail.snapshot?.columns && (
                <div>
                  <div className="mb-1 text-2xs font-medium text-faint">
                    快照单元格（共 {evidenceDetail.snapshot.row_count} 行）
                  </div>
                  <div className="overflow-x-auto rounded border">
                    <table className="w-full text-left text-2xs">
                      <thead className="border-b bg-elev">
                        <tr>
                          <th scope="col" className="px-2 py-1 font-medium text-faint">行</th>
                          {evidenceDetail.snapshot.columns.map((c) => (
                            <th scope="col" key={c} className="mono px-2 py-1 font-medium text-fg">{c}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {(evidenceDetail.snapshot.rows ?? []).slice(0, 12).map((row, rIdx) => (
                          <tr key={rIdx} className="border-b last:border-b-0">
                            <td className="mono px-2 py-1 text-faint">r{rIdx}</td>
                            {row.map((val, cIdx) => (
                              <td
                                key={cIdx}
                                className="mono px-2 py-1 tnum"
                                title={`[[v:${evidenceDetail.alias}.r${rIdx}.${evidenceDetail.snapshot?.columns[cIdx]}]]`}
                              >
                                {val === null || val === undefined ? 'NULL' : String(val)}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="text-2xs text-faint">点选上方证据编号查看 SQL、口径证明与原始单元格快照。</div>
          )}
        </div>
      </aside>
    </div>
  )
}
