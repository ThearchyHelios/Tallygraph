import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowLeft, Check, Network, Plus, Scale, Sparkles, Square, Trash2, X } from 'lucide-react'
import clsx from 'clsx'
import { api } from '../../api/client'
import { followPlatformJob } from '../../api/jobs'
import { useBackgroundTasks } from '../../store/backgroundTasks'
import type { DataSourceName } from '../../types'
import type {
  CanonicalEntity,
  CanonicalEntityActionBinding,
  CanonicalEntityBinding,
  CanonicalEntityCaliberParam,
  CanonicalEntityConstraintRule,
  CanonicalEntityEventBinding,
  CanonicalEntityMember,
  CanonicalEntityRelation,
  EntityApplyPatchOut,
  EntityDiscoveryJob,
  OntologyStatus,
} from '../../typesLedger'
import { EmptyState, ErrorState, Modal, Notice, Spinner, toast } from '../../components/ui'
import { EntityAssistant } from './EntityAssistant'
import { EntityDiscoverDialog } from './EntityDiscoverDialog'

const splitWords = (text: string) =>
  text.split(/[,，\n]/).map((s) => s.trim()).filter(Boolean)

const parseUtcMs = (ts?: string | null): number => {
  if (!ts) return NaN
  const raw = ts.trim()
  if (!raw) return NaN
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw) ? raw : `${raw}Z`
  return Date.parse(normalized)
}

const formatDurationSec = (sec: number): string => {
  if (sec < 60) return `${sec} 秒`
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return s > 0 ? `${m} 分 ${s} 秒` : `${m} 分钟`
}

/** 独立计时器组件：仅重渲染自身数字，避免 1 Hz 定时器带动整棵实体图谱编辑页重绘 */
function ElapsedTimer({
  startedAt,
  finishedAt,
  active,
  prefix = ' · 已用时 ',
}: {
  startedAt?: string | null
  finishedAt?: string | null
  active: boolean
  prefix?: string
}) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const tick = window.setInterval(() => {
      if (!document.hidden) setNow(Date.now())
    }, 1000)
    return () => window.clearInterval(tick)
  }, [active])
  const startMs = parseUtcMs(startedAt)
  const endMs = finishedAt ? parseUtcMs(finishedAt) : now
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) return null
  const sec = Math.max(0, Math.floor((endMs - startMs) / 1000))
  return <>{`${prefix}${formatDurationSec(sec)}`}</>
}

const formatCodes = (codes?: Record<string, string>) =>
  Object.entries(codes ?? {}).map(([k, v]) => `${k}=${v}`).join('，')

const parseCodes = (text: string): Record<string, string> => {
  const out: Record<string, string> = {}
  for (const part of splitWords(text)) {
    const eq = part.indexOf('=')
    if (eq <= 0) continue
    const k = part.slice(0, eq).trim()
    const v = part.slice(eq + 1).trim()
    if (k && v) out[k] = v
  }
  return out
}

const STATUS_LABEL: Record<OntologyStatus, string> = {
  confirmed: '已确认',
  verified: '已验证',
  proposed: '待确认',
  rejected: '已驳回',
}

function StatusPill({ status }: { status: OntologyStatus }) {
  const cls = status === 'confirmed' || status === 'verified'
    ? 'text-[var(--ok)] border-[var(--ok)]/30'
    : status === 'proposed'
      ? 'text-[var(--warn)] border-[var(--warn)]/40'
      : 'text-faint border-[var(--border)]'
  return (
    <span className={clsx('inline-flex items-center rounded border px-1.5 py-0.5 text-2xs', cls)}>
      {STATUS_LABEL[status] ?? status}
    </span>
  )
}

interface DraftState {
  id: string | null
  version: number
  key: string
  label: string
  description: string
  aliasesText: string
  bindings: CanonicalEntityBinding[]
  members: (CanonicalEntityMember & { codesText: string; aliasesText: string })[]
  caliberParams: CanonicalEntityCaliberParam[]
  relations: CanonicalEntityRelation[]
  eventBindings: CanonicalEntityEventBinding[]
  actionBindings: CanonicalEntityActionBinding[]
  constraintRules: CanonicalEntityConstraintRule[]
}

function toDraft(entity: CanonicalEntity): DraftState {
  return {
    id: entity.id,
    version: entity.version,
    key: entity.key,
    label: entity.label,
    description: entity.description ?? '',
    aliasesText: (entity.aliases ?? []).join('，'),
    bindings: (entity.bindings ?? []).map((b) => ({ ...b })),
    members: (entity.members ?? []).map((m) => ({
      ...m,
      aliasesText: (m.aliases ?? []).join('，'),
      codesText: formatCodes(m.source_codes),
    })),
    caliberParams: (entity.caliber_params ?? []).map((p) => ({ ...p })),
    relations: (entity.relations ?? []).map((r) => ({ ...r })),
    eventBindings: (entity.event_bindings ?? []).map((eb) => ({ ...eb })),
    actionBindings: (entity.action_bindings ?? []).map((ab) => ({ ...ab })),
    constraintRules: (entity.constraint_rules ?? []).map((cr) => ({ ...cr })),
  }
}

function blankDraft(sourceName: string, sourceId: string): DraftState {
  return {
    id: null,
    version: 1,
    key: '',
    label: '',
    description: '',
    aliasesText: '',
    bindings: sourceName
      ? [{
        source_id: sourceId || null,
        source_name: sourceName,
        table_name: '',
        column_name: '',
        status: 'confirmed',
        source: 'human',
        note: '',
      }]
      : [],
    members: [],
    caliberParams: [],
    relations: [],
    eventBindings: [],
    actionBindings: [],
    constraintRules: [],
  }
}

export function CanonicalEntitiesView({
  sourceId = '',
  sourceName = '',
  sources,
  tables = [],
  onBack,
}: {
  sourceId?: string
  sourceName?: string
  sources: DataSourceName[]
  tables?: string[]
  onBack?: () => void
}) {
  const [items, setItems] = useState<CanonicalEntity[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const [scope, setScope] = useState<'all' | 'source'>('all')
  const [search, setSearch] = useState('')
  const [activeId, setActiveId] = useState<string | '__new__' | null>(null)
  const [draft, setDraft] = useState<DraftState | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<unknown>(null)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [discoverOpen, setDiscoverOpen] = useState(false)
  const [assistantOpen, setAssistantOpen] = useState(false)
  const [discoveringTopology, setDiscoveringTopology] = useState(false)
  const [metricLinksDiscovered, setMetricLinksDiscovered] = useState(0)
  const [activeJob, setActiveJob] = useState<EntityDiscoveryJob | null>(null)
  const [finishedBanner, setFinishedBanner] = useState<EntityDiscoveryJob | null>(null)
  const [progressDetailOpen, setProgressDetailOpen] = useState(false)
  const [cancellingJob, setCancellingJob] = useState(false)

  const load = useCallback(async (pickId?: string | null) => {
    setLoading(true)
    setError(null)
    try {
      const res = await api.ontology.listEntities()
      const list = res.items ?? []
      setItems(list)
      const targetId = pickId !== undefined ? pickId : activeId
      if (targetId && targetId !== '__new__') {
        const found = list.find((e) => e.id === targetId)
        if (found) {
          setDraft(toDraft(found))
          setActiveId(found.id)
          return
        }
      }
      if (targetId !== '__new__' && list.length > 0) {
        setActiveId(list[0].id)
        setDraft(toDraft(list[0]))
      } else if (targetId !== '__new__') {
        setActiveId(null)
        setDraft(null)
      }
    } catch (e) {
      setError(e)
    } finally {
      setLoading(false)
    }
  }, [activeId])

  useEffect(() => {
    void load()
    void api.ontology
      .activeDiscoveryJob()
      .then((res) => {
        if (res?.job) setActiveJob(res.job)
      })
      .catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sourceId])

  useEffect(() => {
    if (!activeJob || (activeJob.status !== 'queued' && activeJob.status !== 'running')) return
    const timer = window.setInterval(() => {
      if (document.hidden) return
      void api.ontology
        .getDiscoveryJob(activeJob.id)
        .then((job) => {
          if (!job || !job.status) return
          if (job.status === 'queued' || job.status === 'running') {
            setActiveJob(job)
          } else {
            setActiveJob(null)
            setFinishedBanner(job)
            if (job.status === 'succeeded') {
              void load()
            }
          }
        })
        .catch(() => {})
    }, 1500)
    return () => window.clearInterval(timer)
  }, [activeJob, load])

  const cancelDiscovery = async () => {
    if (!activeJob || cancellingJob) return
    setCancellingJob(true)
    try {
      const updated = await api.ontology.cancelDiscoveryJob(activeJob.id)
      setActiveJob(null)
      setFinishedBanner(updated)
      toast.ok('已停止候选实体扫描')
    } catch (e) {
      setSaveError(e)
    } finally {
      setCancellingJob(false)
    }
  }

  const handleAssistantApplied = (res: EntityApplyPatchOut) => {
    const firstSaved = res.entities?.[0]
    void load(firstSaved?.id ?? undefined)
  }

  const sourceEntityCount = useMemo(() => {
    if (!sourceName) return items.length
    return items.filter((item) =>
      (item.bindings ?? []).some((b) => b.source_name === sourceName || b.source_id === sourceId),
    ).length
  }, [items, sourceName, sourceId])

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return items.filter((item) => {
      if (scope === 'source' && sourceName) {
        const linked = (item.bindings ?? []).some(
          (b) => b.source_name === sourceName || b.source_id === sourceId,
        )
        if (!linked) return false
      }
      if (!q) return true
      return (
        item.key.toLowerCase().includes(q)
        || item.label.toLowerCase().includes(q)
        || (item.aliases ?? []).some((a) => a.toLowerCase().includes(q))
      )
    })
  }, [items, scope, sourceName, sourceId, search])

  const selectEntity = (entity: CanonicalEntity) => {
    setActiveId(entity.id)
    setDraft(toDraft(entity))
    setSaveError(null)
    setConfirmDelete(false)
  }

  const startCreate = () => {
    setActiveId('__new__')
    setDraft(blankDraft(sourceName, sourceId))
    setSaveError(null)
    setConfirmDelete(false)
  }

  const save = async () => {
    if (!draft) return
    setSaving(true)
    setSaveError(null)
    try {
      const payload = {
        key: draft.key.trim(),
        label: draft.label.trim(),
        description: draft.description.trim(),
        aliases: splitWords(draft.aliasesText),
        bindings: draft.bindings
          .filter((b) => b.source_name.trim() || b.table_name.trim() || b.column_name.trim())
          .map((b) => ({
            ...(b.id ? { id: b.id } : {}),
            source_id: sources.find((s) => s.name === b.source_name)?.id ?? b.source_id ?? null,
            source_name: b.source_name.trim(),
            table_name: b.table_name.trim(),
            column_name: b.column_name.trim(),
            status: b.status || 'confirmed',
            source: b.source || 'human',
            note: (b.note ?? '').trim(),
          })),
        members: draft.members
          .filter((m) => m.value.trim())
          .map((m) => ({
            value: m.value.trim(),
            label: (m.label || m.value).trim(),
            aliases: splitWords(m.aliasesText),
            source_codes: parseCodes(m.codesText),
          })),
        caliber_params: draft.caliberParams
          .filter((p) => p.workflow_id.trim() || p.param_name.trim())
          .map((p) => ({
            ...(p.id ? { id: p.id } : {}),
            workflow_id: p.workflow_id.trim(),
            card_id: (p.card_id ?? '').trim(),
            param_name: p.param_name.trim(),
            status: p.status || 'confirmed',
            source: p.source || 'human',
            note: (p.note ?? '').trim(),
          })),
        relations: draft.relations
          .filter((r) => r.target_entity_key.trim() && r.join_table.trim())
          .map((r) => ({
            ...(r.id ? { id: r.id } : {}),
            relation_type: (r.relation_type || 'belongs_to').trim(),
            target_entity_key: r.target_entity_key.trim(),
            cardinality: r.cardinality || 'N:1',
            join_source_id: sources.find((s) => s.name === r.join_source_name)?.id ?? r.join_source_id ?? null,
            join_source_name: r.join_source_name.trim(),
            join_table: r.join_table.trim(),
            from_column: r.from_column.trim(),
            to_column: r.to_column.trim(),
            status: r.status || 'confirmed',
            source: r.source || 'human',
            note: (r.note ?? '').trim(),
            ...(r.probe_evidence ? { probe_evidence: r.probe_evidence } : {}),
          })),
        event_bindings: draft.eventBindings
          .filter((eb) => eb.table_name.trim() && eb.entity_column.trim() && eb.event_type_column.trim())
          .map((eb) => ({
            ...(eb.id ? { id: eb.id } : {}),
            ...(eb.key ? { key: eb.key } : {}),
            name: (eb.name || eb.table_name).trim(),
            source_id: sources.find((s) => s.name === eb.source_name)?.id ?? eb.source_id ?? null,
            source_name: eb.source_name.trim(),
            table_name: eb.table_name.trim(),
            entity_column: eb.entity_column.trim(),
            timestamp_column: eb.timestamp_column.trim(),
            event_type_column: eb.event_type_column.trim(),
            severity_column: (eb.severity_column ?? '').trim(),
            detail_columns: eb.detail_columns ?? [],
            status: eb.status || 'confirmed',
            source: eb.source || 'human',
            note: (eb.note ?? '').trim(),
            ...(eb.probe_evidence ? { probe_evidence: eb.probe_evidence } : {}),
          })),
        action_bindings: draft.actionBindings
          .filter((ab) => ab.capability_name.trim())
          .map((ab) => ({
            ...(ab.id ? { id: ab.id } : {}),
            name: (ab.name || ab.capability_name).trim(),
            capability_name: ab.capability_name.trim(),
            arg_mapping: ab.arg_mapping ?? {},
            min_autonomy_level: ab.min_autonomy_level || 'L2',
            rollback_capability: (ab.rollback_capability ?? '').trim() || null,
            status: ab.status || 'confirmed',
            note: (ab.note ?? '').trim(),
          })),
        constraint_rules: draft.constraintRules
          .filter((cr) => cr.expression.trim())
          .map((cr) => ({
            ...(cr.id ? { id: cr.id } : {}),
            name: (cr.name || cr.expression.slice(0, 40)).trim(),
            expression: cr.expression.trim(),
            severity: cr.severity === 'soft' ? 'soft' : 'hard',
            freshness_ttl_seconds: Math.max(1, Number(cr.freshness_ttl_seconds) || 900),
            status: cr.status || 'confirmed',
            note: (cr.note ?? '').trim(),
          })),
        ...(draft.id ? { version: draft.version } : {}),
      }
      const saved = draft.id
        ? await api.ontology.updateEntity(draft.id, payload)
        : await api.ontology.createEntity(payload)
      toast.ok(draft.id ? '标准业务实体已更新' : '标准业务实体已创建')
      setActiveId(saved.id)
      setDraft(toDraft(saved))
      await load(saved.id)
    } catch (e) {
      setSaveError(e)
    } finally {
      setSaving(false)
    }
  }

  const reviewItem = async (
    targetKind: 'binding' | 'caliber_param' | 'relation' | 'event_binding' | 'action_binding' | 'constraint_rule',
    itemId: string | undefined,
    status: 'confirmed' | 'rejected',
  ) => {
    if (!draft?.id || !itemId) return
    setSaving(true)
    setSaveError(null)
    try {
      const updated = await api.ontology.reviewEntity(draft.id, {
        target_kind: targetKind,
        item_id: itemId,
        status,
        version: draft.version,
      })
      toast.ok(status === 'confirmed' ? '已确认该映射项，现可参与跨源对齐' : '已驳回该候选映射')
      setDraft(toDraft(updated))
      setItems((cur) => cur.map((x) => (x.id === updated.id ? updated : x)))
    } catch (e) {
      setSaveError(e)
    } finally {
      setSaving(false)
    }
  }

  const removeEntity = async () => {
    if (!draft?.id) return
    setSaving(true)
    setSaveError(null)
    try {
      await api.ontology.deleteEntity(draft.id)
      toast.ok('标准业务实体已删除')
      setConfirmDelete(false)
      await load(null)
    } catch (e) {
      setSaveError(e)
    } finally {
      setSaving(false)
    }
  }

  const pendingTopologyItems = useMemo(() => {
    const out: {
      entityId: string
      entityKey: string
      entityLabel: string
      targetKind: 'relation' | 'event_binding' | 'action_binding' | 'constraint_rule'
      itemId: string
      title: string
      sub: string
      fanoutRisk: boolean
    }[] = []
    for (const ent of items) {
      for (const rel of ent.relations ?? []) {
        if (rel.status === 'proposed' && rel.id) {
          const card = String(rel.probe_evidence?.empirical_cardinality || rel.cardinality || 'N:1')
          const fanout = Boolean(rel.probe_evidence?.fanout_risk)
          out.push({
            entityId: ent.id,
            entityKey: ent.key,
            entityLabel: ent.label,
            targetKind: 'relation',
            itemId: rel.id,
            title: `${ent.label} → ${rel.target_entity_key}（${rel.relation_type}）`,
            sub: `${rel.join_source_name}.${rel.join_table} · 实测基数 ${card}`,
            fanoutRisk: fanout,
          })
        }
      }
      for (const eb of ent.event_bindings ?? []) {
        if (eb.status === 'proposed' && eb.id) {
          const rowsCnt = eb.probe_evidence?.total_rows
          out.push({
            entityId: ent.id,
            entityKey: ent.key,
            entityLabel: ent.label,
            targetKind: 'event_binding',
            itemId: eb.id,
            title: `${ent.label} 事件流 · ${eb.source_name}.${eb.table_name}`,
            sub: `时间列 ${eb.timestamp_column} · 类型列 ${eb.event_type_column}${rowsCnt != null ? ` · 样本 ${rowsCnt} 行` : ''}`,
            fanoutRisk: false,
          })
        }
      }
      for (const ab of ent.action_bindings ?? []) {
        if (ab.status === 'proposed' && ab.id) {
          out.push({
            entityId: ent.id,
            entityKey: ent.key,
            entityLabel: ent.label,
            targetKind: 'action_binding',
            itemId: ab.id,
            title: `${ent.label} 可执行动作 · ${ab.name || ab.capability_name}`,
            sub: `能力 ${ab.capability_name} · 最低授权 ${ab.min_autonomy_level || 'L2'}`,
            fanoutRisk: false,
          })
        }
      }
      for (const cr of ent.constraint_rules ?? []) {
        if (cr.status === 'proposed' && cr.id) {
          out.push({
            entityId: ent.id,
            entityKey: ent.key,
            entityLabel: ent.label,
            targetKind: 'constraint_rule',
            itemId: cr.id,
            title: `${ent.label} 业务约束 · ${cr.name || cr.expression}`,
            sub: `${cr.severity === 'soft' ? '软约束' : '硬约束'} · ${cr.expression}`,
            fanoutRisk: false,
          })
        }
      }
    }
    return out
  }, [items])

  const topoAbortRef = useRef<AbortController | null>(null)

  // 页面刷新后若仍有进行中的拓扑自动发现作业，自动恢复跟踪并在结束后刷新图谱
  useEffect(() => {
    const controller = new AbortController()
    void api.jobs
      .list({ activeOnly: true, dedupeKey: 'ontology_topology', limit: 1 })
      .then((res) => {
        const running = res.jobs?.[0]
        if (!running || controller.signal.aborted) return
        setDiscoveringTopology(true)
        useBackgroundTasks.getState().upsertPlatformJob(running)
        return followPlatformJob<Record<string, unknown>>(running, {
          signal: controller.signal,
          onUpdate: (j) => useBackgroundTasks.getState().upsertPlatformJob(j),
        })
          .then(() => {
            void load()
          })
          .catch((e) => {
            if (!(e instanceof DOMException && e.name === 'AbortError')) toast.error(e)
          })
          .finally(() => {
            if (!controller.signal.aborted) setDiscoveringTopology(false)
          })
      })
      .catch(() => {})
    return () => {
      controller.abort()
      topoAbortRef.current?.abort()
      topoAbortRef.current = null
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const handleDiscoverTopology = async () => {
    if (discoveringTopology) return
    setDiscoveringTopology(true)
    setSaveError(null)
    const ac = new AbortController()
    topoAbortRef.current?.abort()
    topoAbortRef.current = ac
    try {
      const job = await api.ontology.discoverTopologyBackground(sourceId ? { source_ids: [sourceId] } : {})
      if (ac.signal.aborted) return
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const { result: res } = await followPlatformJob<Record<string, unknown>>(job, {
        signal: ac.signal,
        onUpdate: (j) => useBackgroundTasks.getState().upsertPlatformJob(j),
      })
      const relCnt = Number(res.relations_changed ?? 0)
      const evtCnt = Number(res.event_bindings_changed ?? 0)
      const lnkCnt = Number(res.metric_links_changed ?? 0)
      const bindCnt = Number(res.bindings_changed ?? 0)
      setMetricLinksDiscovered(lnkCnt)
      await load()
      const total = relCnt + evtCnt + lnkCnt + bindCnt
      toast.ok(
        total > 0
          ? `自动探查完成：新增或更新对象关系 ${relCnt} 条、事件流 ${evtCnt} 处、表列绑定 ${bindCnt} 处${lnkCnt > 0 ? `、指标因子关系 ${lnkCnt} 条` : ''}`
          : '已完成拓扑与只读 SQL 探针扫描，当前无新增候选项',
      )
    } catch (e) {
      if (!(e instanceof DOMException && e.name === 'AbortError')) toast.error(e)
    } finally {
      setDiscoveringTopology(false)
    }
  }

  const handleQuickReviewTopology = async (
    entityId: string,
    targetKind: 'relation' | 'event_binding' | 'action_binding' | 'constraint_rule',
    itemId: string,
    status: 'confirmed' | 'rejected',
  ) => {
    setSaving(true)
    try {
      const updated = await api.ontology.reviewEntity(entityId, {
        target_kind: targetKind,
        item_id: itemId,
        status,
      })
      setItems((prev) => prev.map((it) => (it.id === updated.id ? updated : it)))
      if (activeId === updated.id) {
        setDraft(toDraft(updated))
      }
      toast.ok(status === 'confirmed' ? '已确认生效，现可参与问数据多跳异动归因' : '已驳回该候选拓扑项')
    } catch (e) {
      toast.error(e)
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col lg:flex-row" data-catalog-entities-view="">
      <aside className="flex max-h-[42vh] min-h-0 w-full shrink-0 flex-col border-b lg:max-h-none lg:w-[360px] lg:border-b-0 lg:border-r">
        <div className="flex flex-wrap items-center justify-between gap-1.5 border-b px-3 py-2">
          {onBack ? (
            <button type="button" className="btn btn-xs btn-ghost" onClick={onBack} data-entity-back="">
              <ArrowLeft size={12} aria-hidden /> 返回表目录
            </button>
          ) : (
            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-fg">
              <Network size={13} className="text-[var(--accent)]" aria-hidden />
              业务本体图谱
            </span>
          )}
          <div className="flex flex-wrap items-center gap-1">
            <button
              type="button"
              className="btn btn-xs"
              disabled={discoveringTopology || Boolean(activeJob)}
              onClick={() => void handleDiscoverTopology()}
              title="扫描数据源表关联与时间事件表，执行只读 SQL 探针实测基数与膨胀风险并生成待确认拓扑"
              data-entity-discover-topology=""
            >
              {discoveringTopology ? <Spinner size={11} /> : <Network size={11} aria-hidden />} 自动发现拓扑
            </button>
            <button
              type="button"
              className="btn btn-xs"
              disabled={Boolean(activeJob)}
              onClick={() => setDiscoverOpen(true)}
              data-entity-discover-open=""
            >
              <Sparkles size={11} aria-hidden /> 扫描候选实体
            </button>
            <button
              type="button"
              className={clsx('btn btn-xs', assistantOpen && 'border-[var(--accent)] text-fg')}
              onClick={() => setAssistantOpen((v) => !v)}
              aria-expanded={assistantOpen}
              data-entity-assistant-open=""
            >
              <Sparkles size={11} aria-hidden /> 实体助手
            </button>
            <Link
              to="/decisions"
              className="btn btn-xs btn-ghost"
              title="在企业决策工作台中使用已确认的业务约束与动作能力"
            >
              <Scale size={11} aria-hidden /> 企业决策
            </Link>
            <button type="button" className="btn btn-xs btn-primary" onClick={startCreate} data-entity-new="">
              <Plus size={12} aria-hidden /> 新建实体
            </button>
          </div>
        </div>

        {(pendingTopologyItems.length > 0 || metricLinksDiscovered > 0) && (
          <details className="border-b bg-elev px-3 py-2 text-2xs" open data-ontology-pending-queue="">
            <summary className="cursor-pointer font-medium text-fg">
              待审阅候选拓扑（{pendingTopologyItems.length} 项对象与事件流
              {metricLinksDiscovered > 0 ? `，另有 ${metricLinksDiscovered} 条指标因子关系` : ''}）
            </summary>
            <div className="mt-2 max-h-56 space-y-1.5 overflow-y-auto">
              {pendingTopologyItems.map((cand) => (
                <div key={`${cand.entityId}:${cand.targetKind}:${cand.itemId}`} className="rounded border bg-panel p-2">
                  <div className="flex items-start justify-between gap-1.5">
                    <button
                      type="button"
                      className="text-left font-medium text-fg hover:underline"
                      onClick={() => {
                        const found = items.find((it) => it.id === cand.entityId)
                        if (found) selectEntity(found)
                      }}
                    >
                      {cand.title}
                    </button>
                    {cand.fanoutRisk && (
                      <span className="shrink-0 rounded border border-[var(--warn)]/40 px-1 py-0.5 text-[var(--warn)]">
                        膨胀风险
                      </span>
                    )}
                  </div>
                  <div className="mt-0.5 text-faint">{cand.sub}</div>
                  <div className="mt-1.5 flex items-center justify-end gap-1">
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={saving}
                      onClick={() => void handleQuickReviewTopology(cand.entityId, cand.targetKind, cand.itemId, 'confirmed')}
                    >
                      <Check size={10} aria-hidden /> 确认
                    </button>
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      disabled={saving}
                      onClick={() => void handleQuickReviewTopology(cand.entityId, cand.targetKind, cand.itemId, 'rejected')}
                    >
                      <X size={10} aria-hidden /> 驳回
                    </button>
                  </div>
                </div>
              ))}
              {metricLinksDiscovered > 0 && (
                <div className="flex items-center justify-between gap-2 rounded border bg-panel px-2 py-1.5 text-dim">
                  <span>同时发现了 {metricLinksDiscovered} 条指标构成因子或驱动关系候选</span>
                  <Link to="/ledger/calibers" className="shrink-0 font-medium text-[var(--accent)] hover:underline">
                    去口径页审阅
                  </Link>
                </div>
              )}
            </div>
          </details>
        )}

        {activeJob && (() => {
          const sum = activeJob.summary ?? {}
          const pct = Math.max(6, Math.min(98, sum.progress_pct ?? (activeJob.status === 'queued' ? 8 : 25)))
          const scopeBits: string[] = []
          if ((sum.sources_scanned ?? 0) > 0) {
            scopeBits.push(`数据源 ${sum.sources_scanned} 个${sum.tables_scanned ? `（${sum.tables_scanned} 张表）` : ''}`)
          }
          if ((sum.documents_scanned ?? 0) > 0) {
            scopeBits.push(`文档 ${sum.documents_scanned} 份`)
          }
          if ((sum.ops_detected ?? 0) > 0) {
            scopeBits.push(`已识别 ${sum.ops_detected} 项操作`)
          }
          const candKeys = sum.candidate_keys ?? []
          return (
            <div
              className="space-y-1.5 border-b bg-elev px-3 py-2.5 text-2xs"
              data-entity-discover-banner={activeJob.status}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="flex min-w-0 items-start gap-1.5 text-fg">
                  <span className="mt-0.5 shrink-0">
                    <Spinner size={12} />
                  </span>
                  <span className="break-words font-medium leading-snug">
                    {activeJob.phase || '正在扫描发现候选实体…'}
                  </span>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    onClick={() => setProgressDetailOpen(true)}
                    data-entity-discover-detail-open=""
                  >
                    进度详情
                  </button>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    disabled={cancellingJob}
                    onClick={() => void cancelDiscovery()}
                    data-entity-discover-cancel=""
                  >
                    <Square size={10} aria-hidden /> 停止扫描
                  </button>
                </div>
              </div>
              <div
                className="h-1.5 w-full overflow-hidden rounded-full bg-hover"
                role="progressbar"
                aria-label="候选实体扫描进度"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={pct}
                data-entity-discover-progressbar={pct}
              >
                <div
                  className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-300"
                  style={{ width: `${pct}%` }}
                />
              </div>
              <div className="flex flex-wrap items-center justify-between gap-1 text-faint">
                <span>{scopeBits.join(' · ') || '正在准备扫描上下文…'}</span>
                <span className="tnum">
                  {pct}%
                  <ElapsedTimer
                    startedAt={activeJob.started_at || activeJob.created_at}
                    finishedAt={activeJob.finished_at}
                    active={activeJob.status === 'queued' || activeJob.status === 'running'}
                    prefix=" · 已用时 "
                  />
                </span>
              </div>
              {candKeys.length > 0 && (
                <div className="flex flex-wrap items-center gap-1 pt-0.5 text-faint">
                  <span>实时发现：</span>
                  {candKeys.slice(0, 6).map((k) => (
                    <span key={k} className="rounded border bg-panel px-1 py-0.5 font-mono text-fg">
                      {k}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )
        })()}

        {!activeJob && finishedBanner && (
          <div
            className="flex items-center justify-between gap-2 border-b px-3 py-2 text-2xs"
            data-entity-discover-banner={finishedBanner.status}
          >
            <div className="min-w-0 text-dim">
              {finishedBanner.status === 'succeeded' ? (
                <span>
                  扫描完成：新建实体 {finishedBanner.summary?.created_entities ?? 0} 个，更新 {finishedBanner.summary?.updated_entities ?? 0} 个，新增待确认绑定 {finishedBanner.summary?.proposed_bindings ?? 0} 处、成员 {finishedBanner.summary?.added_members ?? 0} 项
                </span>
              ) : finishedBanner.status === 'cancelled' ? (
                <span>已停止候选实体扫描</span>
              ) : (
                <span className="text-[var(--err)]">{finishedBanner.error || '候选实体扫描未成功'}</span>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-1">
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => setProgressDetailOpen(true)}
                data-entity-discover-detail-open=""
              >
                查看明细
              </button>
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => setFinishedBanner(null)}
                aria-label="关闭扫描结果提示"
              >
                <X size={11} aria-hidden />
              </button>
            </div>
          </div>
        )}
        <div className="space-y-2 border-b px-3 py-2 text-xs">
          <div className="flex flex-wrap items-center gap-1" role="group" aria-label="筛选实体范围">
            <button
              type="button"
              aria-pressed={scope === 'all'}
              className={clsx('btn btn-xs', scope === 'all' ? 'btn-primary' : 'btn-ghost')}
              onClick={() => setScope('all')}
              title="显示整个工作区全部数据源登记的标准业务实体"
              data-entity-scope="all"
            >
              全部实体（{items.length}）
            </button>
            {sourceName && (
              <button
                type="button"
                aria-pressed={scope === 'source'}
                className={clsx('btn btn-xs', scope === 'source' ? 'btn-primary' : 'btn-ghost')}
                onClick={() => setScope('source')}
                title="仅筛选已绑定当前数据源物理表列的标准业务实体"
                data-entity-scope="source"
              >
                仅看 {sourceName}（{sourceEntityCount}）
              </button>
            )}
          </div>
          <input
            className="field w-full text-xs"
            placeholder="搜索实体名称、标识或常用叫法…"
            aria-label="搜索标准业务实体"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {loading ? (
            <div className="flex items-center gap-2 p-4 text-xs text-faint">
              <Spinner size={13} /> 正在加载标准业务实体…
            </div>
          ) : error != null ? (
            <ErrorState error={error} onRetry={() => void load()} compact />
          ) : filtered.length === 0 ? (
            <EmptyState
              icon={<Network size={20} />}
              title="暂无标准业务实体"
              body="标准业务实体用于声明不同数据源之间的统一对象（如产线、门店、渠道）与编码对应关系，只有已确认的绑定才会用于跨源排查。"
            />
          ) : (
            <ul className="space-y-1">
              {filtered.map((entity) => {
                const pendingCount = (entity.bindings ?? []).filter((b) => b.status === 'proposed').length
                  + (entity.caliber_params ?? []).filter((p) => p.status === 'proposed').length
                  + (entity.relations ?? []).filter((r) => r.status === 'proposed').length
                  + (entity.event_bindings ?? []).filter((eb) => eb.status === 'proposed').length
                const activeCount = (entity.bindings ?? []).filter(
                  (b) => b.status === 'confirmed' || b.status === 'verified',
                ).length
                const activeRelCount = (entity.relations ?? []).filter(
                  (r) => r.status === 'confirmed' || r.status === 'verified',
                ).length
                const activeEvtCount = (entity.event_bindings ?? []).filter(
                  (eb) => eb.status === 'confirmed' || eb.status === 'verified',
                ).length
                const selected = activeId === entity.id
                return (
                  <li key={entity.id}>
                    <button
                      type="button"
                      onClick={() => selectEntity(entity)}
                      data-entity-item={entity.key}
                      className={clsx(
                        'w-full rounded-md border px-2.5 py-2 text-left text-xs transition-colors',
                        selected
                          ? 'border-[var(--accent)] bg-elev text-fg'
                          : 'border-transparent hover:bg-elev text-dim',
                      )}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium text-fg">{entity.label}</span>
                        <span className="font-mono text-2xs text-faint">{entity.key}</span>
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-2 text-2xs text-faint">
                        <span>绑定 {activeCount} 处</span>
                        {activeRelCount > 0 && <span>关系 {activeRelCount} 条</span>}
                        {activeEvtCount > 0 && <span>事件流 {activeEvtCount} 处</span>}
                        {(entity.members ?? []).length > 0 && <span>成员 {entity.members.length} 项</span>}
                        {pendingCount > 0 && (
                          <span className="text-[var(--warn)]" data-entity-pending={pendingCount}>
                            待确认 {pendingCount} 项
                          </span>
                        )}
                      </div>
                    </button>
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      </aside>

      <section className="min-h-0 min-w-0 flex-1 overflow-y-auto p-4" aria-label="标准业务实体详情">
        {!draft ? (
          <EmptyState
            icon={<Network size={22} />}
            title="选择或新建标准业务实体"
            body="在此维护跨系统的统一业务对象（如工厂、产线、区域、门店）、各数据源的表列绑定与编码映射。"
            action={(
              <button type="button" className="btn btn-sm btn-primary" onClick={startCreate}>
                <Plus size={12} aria-hidden /> 新建实体
              </button>
            )}
          />
        ) : (
          <div className="mx-auto max-w-4xl space-y-4 text-xs" data-entity-detail={draft.key || '__new__'}>
            <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-3">
              <div>
                <h2 className="text-sm font-semibold text-fg">
                  {draft.id ? `${draft.label}（${draft.key}）` : '新建标准业务实体'}
                </h2>
                <p className="mt-0.5 text-2xs text-faint">
                  跨源指标穿透仅采用「已确认」或「已验证」的绑定与编码映射；「待确认」候选须经人工审阅后才生效。
                </p>
              </div>
              <div className="flex items-center gap-2">
                {draft.id && !confirmDelete && (
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost text-[var(--err)]"
                    disabled={saving}
                    onClick={() => setConfirmDelete(true)}
                    data-entity-delete=""
                  >
                    <Trash2 size={12} aria-hidden /> 删除
                  </button>
                )}
                {confirmDelete && (
                  <span className="inline-flex items-center gap-1.5 rounded border border-[var(--err)]/40 px-2 py-1 text-2xs">
                    <span>确认删除此实体？</span>
                    <button
                      type="button"
                      className="btn btn-xs text-[var(--err)]"
                      disabled={saving}
                      onClick={() => void removeEntity()}
                      data-entity-delete-confirm=""
                    >
                      确认删除
                    </button>
                    <button type="button" className="btn btn-xs btn-ghost" onClick={() => setConfirmDelete(false)}>
                      取消
                    </button>
                  </span>
                )}
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={saving || !draft.key.trim() || !draft.label.trim()}
                  onClick={() => void save()}
                  data-entity-save=""
                >
                  {saving ? '正在保存…' : '保存实体'}
                </button>
              </div>
            </div>

            {saveError != null && <ErrorState error={saveError} compact />}

            <div className="grid gap-3 rounded-lg border p-3 sm:grid-cols-2">
              <label className="block">
                <span className="text-dim">实体标识（英文小写与下划线）</span>
                <input
                  className="field mt-1 w-full font-mono"
                  placeholder="例如：production_line / sales_region"
                  disabled={!!draft.id || saving}
                  value={draft.key}
                  onChange={(e) => setDraft({ ...draft, key: e.target.value })}
                  data-entity-key-input=""
                />
              </label>
              <label className="block">
                <span className="text-dim">实体名称</span>
                <input
                  className="field mt-1 w-full"
                  placeholder="例如：生产产线 / 销售大区"
                  disabled={saving}
                  value={draft.label}
                  onChange={(e) => setDraft({ ...draft, label: e.target.value })}
                  data-entity-label-input=""
                />
              </label>
              <label className="block sm:col-span-2">
                <span className="text-dim">常用叫法（逗号分隔）</span>
                <input
                  className="field mt-1 w-full"
                  placeholder="例如：产线，机台线，生产线"
                  disabled={saving}
                  value={draft.aliasesText}
                  onChange={(e) => setDraft({ ...draft, aliasesText: e.target.value })}
                />
              </label>
              <label className="block sm:col-span-2">
                <span className="text-dim">业务说明与对齐粒度</span>
                <textarea
                  className="field mt-1 w-full"
                  rows={2}
                  placeholder="说明该业务实体在各系统中的粒度定义与对齐注意事项"
                  disabled={saving}
                  value={draft.description}
                  onChange={(e) => setDraft({ ...draft, description: e.target.value })}
                />
              </label>
            </div>

            {/* 跨源物理表列绑定 */}
            <section className="space-y-2 rounded-lg border p-3" data-entity-bindings="">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h3 className="font-semibold text-fg">跨源物理表列绑定 · {draft.bindings.length} 处</h3>
                  <p className="text-2xs text-faint">声明各数据源中代表同一业务实体的物理表与字段。</p>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={saving}
                  onClick={() => setDraft({
                    ...draft,
                    bindings: [
                      ...draft.bindings,
                      {
                        source_id: sourceId || null,
                        source_name: sourceName || (sources[0]?.name ?? ''),
                        table_name: '',
                        column_name: '',
                        status: 'confirmed',
                        source: 'human',
                        note: '',
                      },
                    ],
                  })}
                  data-entity-add-binding=""
                >
                  <Plus size={11} aria-hidden /> 添加表列绑定
                </button>
              </div>
              <datalist id="catalog-entity-tables">
                {tables.map((t) => <option key={t} value={t} />)}
              </datalist>
              {draft.bindings.length === 0 ? (
                <Notice tone="info">尚未添加物理表列绑定；可点击右上方「添加表列绑定」关联各数据源的表字段。</Notice>
              ) : (
                <div className="space-y-2">
                  {draft.bindings.map((b, idx) => (
                    <div
                      key={b.id ?? idx}
                      className="grid items-center gap-2 rounded border bg-elev p-2 sm:grid-cols-12"
                      data-entity-binding-row={b.id ?? String(idx)}
                    >
                      <div className="sm:col-span-3">
                        <input
                          className="field w-full"
                          list="catalog-entity-sources"
                          placeholder="数据源名称"
                          aria-label={`绑定 ${idx + 1} 数据源`}
                          value={b.source_name}
                          onChange={(e) => setDraft({
                            ...draft,
                            bindings: draft.bindings.map((x, i) => (i === idx ? { ...x, source_name: e.target.value } : x)),
                          })}
                        />
                      </div>
                      <div className="sm:col-span-3">
                        <input
                          className="field w-full font-mono"
                          list={b.source_name === sourceName ? 'catalog-entity-tables' : undefined}
                          placeholder="表名"
                          aria-label={`绑定 ${idx + 1} 表名`}
                          value={b.table_name}
                          onChange={(e) => setDraft({
                            ...draft,
                            bindings: draft.bindings.map((x, i) => (i === idx ? { ...x, table_name: e.target.value } : x)),
                          })}
                        />
                      </div>
                      <div className="sm:col-span-2">
                        <input
                          className="field w-full font-mono"
                          placeholder="列名"
                          aria-label={`绑定 ${idx + 1} 列名`}
                          value={b.column_name}
                          onChange={(e) => setDraft({
                            ...draft,
                            bindings: draft.bindings.map((x, i) => (i === idx ? { ...x, column_name: e.target.value } : x)),
                          })}
                        />
                      </div>
                      <div className="sm:col-span-2">
                        <input
                          className="field w-full"
                          placeholder="备注（可选）"
                          aria-label={`绑定 ${idx + 1} 备注`}
                          value={b.note ?? ''}
                          onChange={(e) => setDraft({
                            ...draft,
                            bindings: draft.bindings.map((x, i) => (i === idx ? { ...x, note: e.target.value } : x)),
                          })}
                        />
                      </div>
                      <div className="flex flex-wrap items-center justify-end gap-1 sm:col-span-2">
                        <StatusPill status={b.status} />
                        {draft.id && b.id && b.status === 'proposed' && (
                          <>
                            <button
                              type="button"
                              className="btn btn-xs text-[var(--ok)]"
                              title="确认该绑定"
                              disabled={saving}
                              onClick={() => void reviewItem('binding', b.id, 'confirmed')}
                              data-entity-confirm={b.id}
                            >
                              <Check size={11} aria-hidden /> 确认
                            </button>
                            <button
                              type="button"
                              className="btn btn-xs text-faint"
                              title="驳回该绑定"
                              disabled={saving}
                              onClick={() => void reviewItem('binding', b.id, 'rejected')}
                              data-entity-reject={b.id}
                            >
                              <X size={11} aria-hidden /> 驳回
                            </button>
                          </>
                        )}
                        <button
                          type="button"
                          className="btn btn-xs btn-ghost"
                          title="移除此行"
                          disabled={saving}
                          onClick={() => setDraft({
                            ...draft,
                            bindings: draft.bindings.filter((_, i) => i !== idx),
                          })}
                        >
                          移除
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
              <datalist id="catalog-entity-sources">
                {sources.map((s) => <option key={s.id} value={s.name} />)}
              </datalist>
            </section>

            {/* 跨源成员与底层编码对齐 */}
            <section className="space-y-2 rounded-lg border p-3" data-entity-members="">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h3 className="font-semibold text-fg">标准成员与跨源编码映射 · {draft.members.length} 项</h3>
                  <p className="text-2xs text-faint">
                    当不同系统对同一成员采用不同编码时，按「数据源名=编码」填写（多项以逗号分隔），跨源调用口径时自动精确换算。
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={saving}
                  onClick={() => setDraft({
                    ...draft,
                    members: [
                      ...draft.members,
                      { value: '', label: '', aliases: [], aliasesText: '', codesText: '' },
                    ],
                  })}
                  data-entity-add-member=""
                >
                  <Plus size={11} aria-hidden /> 添加成员映射
                </button>
              </div>
              {draft.members.length > 0 && (
                <div className="space-y-2">
                  {draft.members.map((m, idx) => (
                    <div key={idx} className="grid items-center gap-2 rounded border bg-elev p-2 sm:grid-cols-12">
                      <input
                        className="field sm:col-span-2 font-mono"
                        placeholder="标准值（如 L1）"
                        aria-label={`成员 ${idx + 1} 标准值`}
                        value={m.value}
                        onChange={(e) => setDraft({
                          ...draft,
                          members: draft.members.map((x, i) => (i === idx ? { ...x, value: e.target.value } : x)),
                        })}
                      />
                      <input
                        className="field sm:col-span-2"
                        placeholder="标准名称（如 一号产线）"
                        aria-label={`成员 ${idx + 1} 标准名称`}
                        value={m.label}
                        onChange={(e) => setDraft({
                          ...draft,
                          members: draft.members.map((x, i) => (i === idx ? { ...x, label: e.target.value } : x)),
                        })}
                      />
                      <input
                        className="field sm:col-span-3"
                        placeholder="别名（逗号分隔）"
                        aria-label={`成员 ${idx + 1} 别名`}
                        value={m.aliasesText}
                        onChange={(e) => setDraft({
                          ...draft,
                          members: draft.members.map((x, i) => (i === idx ? { ...x, aliasesText: e.target.value } : x)),
                        })}
                      />
                      <input
                        className="field sm:col-span-4 font-mono"
                        placeholder="数据源名=编码（如 mes_db=LINE_01，erp_db=PL01）"
                        aria-label={`成员 ${idx + 1} 跨源编码`}
                        value={m.codesText}
                        onChange={(e) => setDraft({
                          ...draft,
                          members: draft.members.map((x, i) => (i === idx ? { ...x, codesText: e.target.value } : x)),
                        })}
                      />
                      <div className="flex justify-end sm:col-span-1">
                        <button
                          type="button"
                          className="btn btn-xs btn-ghost"
                          onClick={() => setDraft({
                            ...draft,
                            members: draft.members.filter((_, i) => i !== idx),
                          })}
                        >
                          移除
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>

            {/* 对象间拓扑关系（用于自主异动归因跨表/跨源多跳穿透） */}
            <section className="space-y-2 rounded-lg border p-3" data-entity-relations="">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h3 className="font-semibold text-fg">对象间拓扑关系 · {draft.relations.length} 项</h3>
                  <p className="text-2xs text-faint">
                    声明当前业务对象到上游或关联对象（如门店到履约仓、设备到产线）的桥接表与基数；人工确认后方可参与受管模式异动归因穿透。
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={saving}
                  onClick={() => setDraft({
                    ...draft,
                    relations: [
                      ...draft.relations,
                      {
                        relation_type: 'supplied_by',
                        target_entity_key: '',
                        cardinality: 'N:1',
                        join_source_name: sourceName || sources[0]?.name || '',
                        join_table: '',
                        from_column: '',
                        to_column: '',
                        status: 'confirmed',
                        source: 'human',
                      },
                    ],
                  })}
                >
                  <Plus size={11} aria-hidden /> 添加拓扑关系
                </button>
              </div>
              {draft.relations.length > 0 && (
                <div className="space-y-2">
                  {draft.relations.map((rel, idx) => {
                    const pe = rel.probe_evidence
                    return (
                      <div key={rel.id ?? idx} className="space-y-1.5 rounded border bg-elev p-2 text-xs">
                        <div className="grid items-center gap-2 sm:grid-cols-12">
                          <input
                            className="field sm:col-span-2 font-mono"
                            placeholder="关系类型（如 supplied_by）"
                            aria-label={`拓扑关系 ${idx + 1} 类型`}
                            value={rel.relation_type}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, relation_type: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-2 font-mono"
                            placeholder="目标实体标识（如 warehouse）"
                            aria-label={`拓扑关系 ${idx + 1} 目标实体`}
                            value={rel.target_entity_key}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, target_entity_key: e.target.value } : x)),
                            })}
                          />
                          <select
                            className="field sm:col-span-1"
                            aria-label={`拓扑关系 ${idx + 1} 基数`}
                            value={rel.cardinality}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, cardinality: e.target.value } : x)),
                            })}
                          >
                            <option value="N:1">N:1</option>
                            <option value="1:1">1:1</option>
                            <option value="1:N">1:N</option>
                            <option value="M:N">M:N</option>
                          </select>
                          <input
                            className="field sm:col-span-2"
                            list="catalog-entity-sources"
                            placeholder="桥接数据源"
                            aria-label={`拓扑关系 ${idx + 1} 桥接数据源`}
                            value={rel.join_source_name}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, join_source_name: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-2 font-mono"
                            placeholder="桥接表名"
                            aria-label={`拓扑关系 ${idx + 1} 桥接表名`}
                            value={rel.join_table}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, join_table: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-1 font-mono"
                            placeholder="源列"
                            aria-label={`拓扑关系 ${idx + 1} 源列`}
                            value={rel.from_column}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, from_column: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-1 font-mono"
                            placeholder="目标列"
                            aria-label={`拓扑关系 ${idx + 1} 目标列`}
                            value={rel.to_column}
                            onChange={(e) => setDraft({
                              ...draft,
                              relations: draft.relations.map((x, i) => (i === idx ? { ...x, to_column: e.target.value } : x)),
                            })}
                          />
                          <div className="flex justify-end sm:col-span-1">
                            <button
                              type="button"
                              className="btn btn-xs btn-ghost"
                              aria-label={`移除拓扑关系 ${idx + 1}`}
                              onClick={() => setDraft({
                                ...draft,
                                relations: draft.relations.filter((_, i) => i !== idx),
                              })}
                            >
                              移除
                            </button>
                          </div>
                        </div>
                        <div className="flex flex-wrap items-center justify-between gap-2 text-2xs">
                          <div className="flex flex-wrap items-center gap-1.5 text-dim">
                            <StatusPill status={rel.status} />
                            {pe?.probed && (
                              <>
                                <span className="rounded border bg-panel px-1.5 py-0.5">
                                  实测命中率：{Math.round((pe.join_hit_rate ?? 0) * 100)}%
                                </span>
                                {pe.empirical_cardinality && (
                                  <span className="rounded border bg-panel px-1.5 py-0.5 font-mono">
                                    实测基数：{pe.empirical_cardinality}
                                  </span>
                                )}
                                {pe.fanout_risk && (
                                  <span className="rounded border border-[var(--warn)]/40 px-1.5 py-0.5 text-[var(--warn)]">
                                    扇出风险（下钻自动去重计数）
                                  </span>
                                )}
                              </>
                            )}
                            {rel.reason && <span className="text-faint">{rel.reason}</span>}
                          </div>
                          {draft.id && rel.id && rel.status === 'proposed' && (
                            <div className="flex items-center gap-1">
                              <button
                                type="button"
                                className="btn btn-xs text-[var(--ok)]"
                                disabled={saving}
                                aria-label={`确认拓扑关系 ${rel.relation_type} 到 ${rel.target_entity_key}`}
                                onClick={() => void reviewItem('relation', rel.id, 'confirmed')}
                              >
                                <Check size={11} aria-hidden /> 确认
                              </button>
                              <button
                                type="button"
                                className="btn btn-xs text-faint"
                                disabled={saving}
                                aria-label={`驳回拓扑关系 ${rel.relation_type} 到 ${rel.target_entity_key}`}
                                onClick={() => void reviewItem('relation', rel.id, 'rejected')}
                              >
                                <X size={11} aria-hidden /> 驳回
                              </button>
                            </div>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </section>

            {/* 离散异常事件流绑定（用于 L3 对照组事件富集与背景噪声剪除） */}
            <section className="space-y-2 rounded-lg border p-3" data-entity-event-bindings="">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h3 className="font-semibold text-fg">离散异常事件流绑定 · {draft.eventBindings.length} 项</h3>
                  <p className="text-2xs text-faint">
                    关联对象的故障告警、配置变更或运营动作表；归因时自动对异动组与正常对照组做去重覆盖率统计检验，过滤全量背景噪声。
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={saving}
                  onClick={() => setDraft({
                    ...draft,
                    eventBindings: [
                      ...draft.eventBindings,
                      {
                        name: '',
                        source_name: sourceName || sources[0]?.name || '',
                        table_name: '',
                        entity_column: '',
                        timestamp_column: '',
                        event_type_column: '',
                        status: 'confirmed',
                        source: 'human',
                      },
                    ],
                  })}
                >
                  <Plus size={11} aria-hidden /> 添加事件表绑定
                </button>
              </div>
              {draft.eventBindings.length > 0 && (
                <div className="space-y-2">
                  {draft.eventBindings.map((eb, idx) => {
                    const pe = eb.probe_evidence
                    return (
                      <div key={eb.id ?? idx} className="space-y-1.5 rounded border bg-elev p-2 text-xs">
                        <div className="grid items-center gap-2 sm:grid-cols-12">
                          <input
                            className="field sm:col-span-2"
                            placeholder="事件流名称"
                            aria-label={`事件绑定 ${idx + 1} 名称`}
                            value={eb.name}
                            onChange={(e) => setDraft({
                              ...draft,
                              eventBindings: draft.eventBindings.map((x, i) => (i === idx ? { ...x, name: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-2"
                            list="catalog-entity-sources"
                            placeholder="数据源名称"
                            aria-label={`事件绑定 ${idx + 1} 数据源`}
                            value={eb.source_name}
                            onChange={(e) => setDraft({
                              ...draft,
                              eventBindings: draft.eventBindings.map((x, i) => (i === idx ? { ...x, source_name: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-3 font-mono"
                            placeholder="事件物理表名"
                            aria-label={`事件绑定 ${idx + 1} 表名`}
                            value={eb.table_name}
                            onChange={(e) => setDraft({
                              ...draft,
                              eventBindings: draft.eventBindings.map((x, i) => (i === idx ? { ...x, table_name: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-2 font-mono"
                            placeholder="实体列"
                            aria-label={`事件绑定 ${idx + 1} 实体列`}
                            value={eb.entity_column}
                            onChange={(e) => setDraft({
                              ...draft,
                              eventBindings: draft.eventBindings.map((x, i) => (i === idx ? { ...x, entity_column: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-1 font-mono"
                            placeholder="时间列"
                            aria-label={`事件绑定 ${idx + 1} 时间列`}
                            value={eb.timestamp_column}
                            onChange={(e) => setDraft({
                              ...draft,
                              eventBindings: draft.eventBindings.map((x, i) => (i === idx ? { ...x, timestamp_column: e.target.value } : x)),
                            })}
                          />
                          <input
                            className="field sm:col-span-1 font-mono"
                            placeholder="类型列"
                            aria-label={`事件绑定 ${idx + 1} 事件类型列`}
                            value={eb.event_type_column}
                            onChange={(e) => setDraft({
                              ...draft,
                              eventBindings: draft.eventBindings.map((x, i) => (i === idx ? { ...x, event_type_column: e.target.value } : x)),
                            })}
                          />
                          <div className="flex justify-end sm:col-span-1">
                            <button
                              type="button"
                              className="btn btn-xs btn-ghost"
                              aria-label={`移除事件绑定 ${idx + 1}`}
                              onClick={() => setDraft({
                                ...draft,
                                eventBindings: draft.eventBindings.filter((_, i) => i !== idx),
                              })}
                            >
                              移除
                            </button>
                          </div>
                        </div>
                        <div className="flex flex-wrap items-center justify-between gap-2 text-2xs">
                          <div className="flex flex-wrap items-center gap-1.5 text-dim">
                            <StatusPill status={eb.status} />
                            {pe?.probed && (
                              <>
                                <span className="rounded border bg-panel px-1.5 py-0.5">
                                  实测行数：{pe.total_rows ?? 0}
                                </span>
                                <span className="rounded border bg-panel px-1.5 py-0.5">
                                  事件类型：{pe.distinct_event_types ?? 0} 种
                                </span>
                                {pe.min_timestamp && pe.max_timestamp && (
                                  <span className="rounded border bg-panel px-1.5 py-0.5 font-mono">
                                    范围：{String(pe.min_timestamp).slice(0, 10)} 至 {String(pe.max_timestamp).slice(0, 10)}
                                  </span>
                                )}
                              </>
                            )}
                            {eb.reason && <span className="text-faint">{eb.reason}</span>}
                          </div>
                          {draft.id && eb.id && eb.status === 'proposed' && (
                            <div className="flex items-center gap-1">
                              <button
                                type="button"
                                className="btn btn-xs text-[var(--ok)]"
                                disabled={saving}
                                aria-label={`确认事件流绑定 ${eb.table_name}`}
                                onClick={() => void reviewItem('event_binding', eb.id, 'confirmed')}
                              >
                                <Check size={11} aria-hidden /> 确认
                              </button>
                              <button
                                type="button"
                                className="btn btn-xs text-faint"
                                disabled={saving}
                                aria-label={`驳回事件流绑定 ${eb.table_name}`}
                                onClick={() => void reviewItem('event_binding', eb.id, 'rejected')}
                              >
                                <X size={11} aria-hidden /> 驳回
                              </button>
                            </div>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </section>

            {/* 企业决策智能：可执行动作绑定（Action Bindings） */}
            <section className="space-y-2 border-t pt-3" data-entity-action-bindings="">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h3 className="text-xs font-semibold text-fg">可执行动作绑定（Action Bindings）</h3>
                  <p className="text-2xs text-faint">
                    定义允许施加在该业务实体上的受管写回能力、最低自动化等级（L1–L4）及回滚能力，供企业决策引擎校验。
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  data-entity-add-action=""
                  onClick={() => setDraft({
                    ...draft,
                    actionBindings: [
                      ...draft.actionBindings,
                      {
                        name: '',
                        capability_name: '',
                        min_autonomy_level: 'L2',
                        rollback_capability: '',
                        status: 'confirmed',
                        note: '',
                      },
                    ],
                  })}
                >
                  <Plus size={11} aria-hidden /> 添加可执行动作
                </button>
              </div>
              {draft.actionBindings.length > 0 && (
                <div className="space-y-2">
                  {draft.actionBindings.map((ab, idx) => (
                    <div key={ab.id ?? idx} className="space-y-1.5 rounded border bg-elev p-2 text-xs">
                      <div className="grid items-center gap-2 sm:grid-cols-12">
                        <input
                          className="field sm:col-span-3"
                          placeholder="动作名称（如：创建生产工单）"
                          aria-label={`动作绑定 ${idx + 1} 名称`}
                          value={ab.name}
                          onChange={(e) => setDraft({
                            ...draft,
                            actionBindings: draft.actionBindings.map((x, i) => (i === idx ? { ...x, name: e.target.value } : x)),
                          })}
                        />
                        <input
                          className="field sm:col-span-3 font-mono"
                          placeholder="能力标识（如 erp.create_order）"
                          aria-label={`动作绑定 ${idx + 1} 能力标识`}
                          value={ab.capability_name}
                          onChange={(e) => setDraft({
                            ...draft,
                            actionBindings: draft.actionBindings.map((x, i) => (i === idx ? { ...x, capability_name: e.target.value } : x)),
                          })}
                        />
                        <select
                          className="field sm:col-span-2"
                          aria-label={`动作绑定 ${idx + 1} 最低自动化等级`}
                          value={ab.min_autonomy_level || 'L2'}
                          onChange={(e) => setDraft({
                            ...draft,
                            actionBindings: draft.actionBindings.map((x, i) => (i === idx ? { ...x, min_autonomy_level: e.target.value } : x)),
                          })}
                        >
                          <option value="L1">L1（仅支持）</option>
                          <option value="L2">L2（需审批）</option>
                          <option value="L3">L3（护栏自动）</option>
                          <option value="L4">L4（实时闭环）</option>
                        </select>
                        <input
                          className="field sm:col-span-3 font-mono"
                          placeholder="回滚能力（可选）"
                          aria-label={`动作绑定 ${idx + 1} 回滚能力`}
                          value={ab.rollback_capability ?? ''}
                          onChange={(e) => setDraft({
                            ...draft,
                            actionBindings: draft.actionBindings.map((x, i) => (i === idx ? { ...x, rollback_capability: e.target.value } : x)),
                          })}
                        />
                        <div className="flex justify-end sm:col-span-1">
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            aria-label={`移除动作绑定 ${idx + 1}`}
                            onClick={() => setDraft({
                              ...draft,
                              actionBindings: draft.actionBindings.filter((_, i) => i !== idx),
                            })}
                          >
                            移除
                          </button>
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center justify-between gap-2 text-2xs">
                        <div className="flex items-center gap-1.5 text-dim">
                          <StatusPill status={ab.status} />
                          {ab.note && <span className="text-faint">{ab.note}</span>}
                        </div>
                        {draft.id && ab.id && ab.status === 'proposed' && (
                          <div className="flex items-center gap-1">
                            <button
                              type="button"
                              className="btn btn-xs text-[var(--st-done)]"
                              disabled={saving}
                              onClick={() => void reviewItem('action_binding', ab.id, 'confirmed')}
                            >
                              <Check size={11} aria-hidden /> 确认
                            </button>
                            <button
                              type="button"
                              className="btn btn-xs text-faint"
                              disabled={saving}
                              onClick={() => void reviewItem('action_binding', ab.id, 'rejected')}
                            >
                              <X size={11} aria-hidden /> 驳回
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>

            {/* 企业决策智能：业务约束规则（Constraint Rules） */}
            <section className="space-y-2 border-t pt-3" data-entity-constraint-rules="">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h3 className="text-xs font-semibold text-fg">业务约束规则（Constraint Rules）</h3>
                  <p className="text-2xs text-faint">
                    声明该实体的硬约束红线、软目标及数据保质期（秒），进入决策推演阶段四与阶段五强制校验。
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-xs"
                  data-entity-add-constraint=""
                  onClick={() => setDraft({
                    ...draft,
                    constraintRules: [
                      ...draft.constraintRules,
                      {
                        name: '',
                        expression: '',
                        severity: 'hard',
                        freshness_ttl_seconds: 900,
                        status: 'confirmed',
                        note: '',
                      },
                    ],
                  })}
                >
                  <Plus size={11} aria-hidden /> 添加约束规则
                </button>
              </div>
              {draft.constraintRules.length > 0 && (
                <div className="space-y-2">
                  {draft.constraintRules.map((cr, idx) => (
                    <div key={cr.id ?? idx} className="space-y-1.5 rounded border bg-elev p-2 text-xs">
                      <div className="grid items-center gap-2 sm:grid-cols-12">
                        <input
                          className="field sm:col-span-3"
                          placeholder="规则名称（如：最低毛利红线）"
                          aria-label={`约束规则 ${idx + 1} 名称`}
                          value={cr.name}
                          onChange={(e) => setDraft({
                            ...draft,
                            constraintRules: draft.constraintRules.map((x, i) => (i === idx ? { ...x, name: e.target.value } : x)),
                          })}
                        />
                        <input
                          className="field sm:col-span-4 font-mono"
                          placeholder="如 gross_margin_rate >= 0.15"
                          aria-label={`约束规则 ${idx + 1} 表达式`}
                          value={cr.expression}
                          onChange={(e) => setDraft({
                            ...draft,
                            constraintRules: draft.constraintRules.map((x, i) => (i === idx ? { ...x, expression: e.target.value } : x)),
                          })}
                        />
                        <select
                          className="field sm:col-span-2"
                          aria-label={`约束规则 ${idx + 1} 级别`}
                          value={cr.severity || 'hard'}
                          onChange={(e) => setDraft({
                            ...draft,
                            constraintRules: draft.constraintRules.map((x, i) => (i === idx ? { ...x, severity: e.target.value } : x)),
                          })}
                        >
                          <option value="hard">硬约束（不可突破）</option>
                          <option value="soft">软约束（权衡参考）</option>
                        </select>
                        <input
                          type="number"
                          min={1}
                          className="field sm:col-span-2 font-mono"
                          placeholder="保质期（秒）"
                          aria-label={`约束规则 ${idx + 1} 保质期秒数`}
                          value={cr.freshness_ttl_seconds ?? 900}
                          onChange={(e) => setDraft({
                            ...draft,
                            constraintRules: draft.constraintRules.map((x, i) => (
                              i === idx ? { ...x, freshness_ttl_seconds: Number(e.target.value) || 900 } : x
                            )),
                          })}
                        />
                        <div className="flex justify-end sm:col-span-1">
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            aria-label={`移除约束规则 ${idx + 1}`}
                            onClick={() => setDraft({
                              ...draft,
                              constraintRules: draft.constraintRules.filter((_, i) => i !== idx),
                            })}
                          >
                            移除
                          </button>
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center justify-between gap-2 text-2xs">
                        <div className="flex items-center gap-1.5 text-dim">
                          <StatusPill status={cr.status} />
                          <span className="rounded border bg-panel px-1.5 py-0.5">
                            保质期：{cr.freshness_ttl_seconds ?? 900} 秒
                          </span>
                          {cr.note && <span className="text-faint">{cr.note}</span>}
                        </div>
                        {draft.id && cr.id && cr.status === 'proposed' && (
                          <div className="flex items-center gap-1">
                            <button
                              type="button"
                              className="btn btn-xs text-[var(--st-done)]"
                              disabled={saving}
                              onClick={() => void reviewItem('constraint_rule', cr.id, 'confirmed')}
                            >
                              <Check size={11} aria-hidden /> 确认
                            </button>
                            <button
                              type="button"
                              className="btn btn-xs text-faint"
                              disabled={saving}
                              onClick={() => void reviewItem('constraint_rule', cr.id, 'rejected')}
                            >
                              <X size={11} aria-hidden /> 驳回
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>
        )}
      </section>

      {assistantOpen && (
        <EntityAssistant
          currentSourceId={sourceId}
          currentSourceName={sourceName}
          sources={sources}
          focusEntityKey={draft?.id ? draft.key : null}
          focusEntityLabel={draft?.id ? draft.label : null}
          onApplied={handleAssistantApplied}
          onClose={() => setAssistantOpen(false)}
        />
      )}

      <EntityDiscoverDialog
        open={discoverOpen}
        onClose={() => setDiscoverOpen(false)}
        sources={sources}
        defaultSourceId={sourceId}
        onStarted={(job) => {
          setFinishedBanner(null)
          setActiveJob(job)
        }}
      />

      <DiscoveryProgressModal
        open={progressDetailOpen && Boolean(activeJob || finishedBanner)}
        job={activeJob ?? finishedBanner}
        cancelling={cancellingJob}
        onCancel={() => void cancelDiscovery()}
        onPickEntity={(entityId) => {
          const target = items.find((x) => x.id === entityId)
          if (target) selectEntity(target)
          setProgressDetailOpen(false)
        }}
        onClose={() => setProgressDetailOpen(false)}
      />
    </div>
  )
}

const DISCOVERY_STEPS: { index: number; title: string }[] = [
  { index: 1, title: '读取所选数据源表结构、数据目录与关联口径入参' },
  { index: 2, title: '解析挂载的业务文档、数据字典与主数据对照表分段' },
  { index: 3, title: '调用起草模型流式识别标准业务实体、跨源绑定与编码映射' },
  { index: 4, title: '核验物理表列与口径参数真实性，写入「待确认」候选列表' },
]

function DiscoveryProgressModal({
  open,
  job,
  cancelling,
  onCancel,
  onPickEntity,
  onClose,
}: {
  open: boolean
  job: EntityDiscoveryJob | null
  cancelling: boolean
  onCancel: () => void
  onPickEntity: (entityId: string) => void
  onClose: () => void
}) {
  if (!job) return null
  const isRunning = job.status === 'queued' || job.status === 'running'
  const sum = job.summary ?? {}
  const stepIndex = job.status === 'succeeded' ? 5 : (sum.step_index ?? (job.status === 'queued' ? 1 : 2))
  const pct = job.status === 'succeeded' ? 100 : Math.max(6, Math.min(99, sum.progress_pct ?? 20))
  const touched = sum.touched_entities ?? []
  const candKeys = sum.candidate_keys ?? []
  const skipped = sum.skipped_reasons ?? []

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={isRunning ? '候选业务实体扫描进度' : '候选业务实体扫描明细'}
      width={560}
      footer={(
        <div className="flex items-center justify-end gap-2">
          {isRunning && (
            <button
              type="button"
              className="btn btn-sm"
              disabled={cancelling}
              onClick={onCancel}
            >
              <Square size={11} aria-hidden /> 停止扫描
            </button>
          )}
          <button type="button" className="btn btn-sm btn-primary" onClick={onClose}>
            关闭
          </button>
        </div>
      )}
    >
      <div className="space-y-4 text-xs" data-entity-discover-progress-modal={job.status}>
        {/* 进度条与当前阶段 */}
        <div className="space-y-1.5 rounded-lg border bg-bg p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium text-fg">{job.phase || '正在扫描…'}</span>
            <span className="tnum text-2xs text-faint">
              {pct}%
              <ElapsedTimer
                startedAt={job.started_at || job.created_at}
                finishedAt={job.finished_at}
                active={isRunning}
                prefix=" · 用时 "
              />
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded-full bg-hover">
            <div
              className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-300"
              style={{ width: `${pct}%` }}
            />
          </div>
          {job.error && (
            <p className="pt-1 text-2xs text-[var(--err)]">{job.error}</p>
          )}
        </div>

        {/* 四步执行状态 */}
        <section className="space-y-1.5">
          <div className="font-medium text-fg">执行阶段</div>
          <ol className="space-y-1.5 rounded-lg border p-2.5 text-2xs">
            {DISCOVERY_STEPS.map((st) => {
              const done = stepIndex > st.index
              const active = isRunning && stepIndex === st.index
              return (
                <li key={st.index} className="flex items-center gap-2">
                  {done ? (
                    <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-[var(--ok)]/15 text-[var(--ok)]">
                      <Check size={10} aria-hidden />
                    </span>
                  ) : active ? (
                    <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center">
                      <Spinner size={11} />
                    </span>
                  ) : (
                    <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full border text-faint">
                      {st.index}
                    </span>
                  )}
                  <span className={clsx(done || active ? 'text-fg' : 'text-faint', active && 'font-medium')}>
                    {st.title}
                  </span>
                </li>
              )
            })}
          </ol>
        </section>

        {/* 量化范围与产出统计 */}
        <section className="grid grid-cols-2 gap-2 rounded-lg border p-2.5 text-2xs sm:grid-cols-3">
          <div>
            <div className="text-faint">参与数据源</div>
            <div className="mt-0.5 font-medium text-fg">
              {sum.sources_scanned ?? 0} 个
              {(sum.source_names ?? []).length > 0 && (
                <span className="ml-1 font-mono text-faint">（{(sum.source_names ?? []).join('、')}）</span>
              )}
            </div>
          </div>
          <div>
            <div className="text-faint">扫描物理表 / 列</div>
            <div className="mt-0.5 font-medium text-fg">
              {sum.tables_scanned ?? 0} 张表 / {sum.columns_scanned ?? 0} 列
            </div>
          </div>
          <div>
            <div className="text-faint">关联口径工作流</div>
            <div className="mt-0.5 font-medium text-fg">{sum.workflows_scanned ?? 0} 个</div>
          </div>
          <div>
            <div className="text-faint">业务文档 / 分段</div>
            <div className="mt-0.5 font-medium text-fg">
              {sum.documents_scanned ?? 0} 份 / {sum.chunks_scanned ?? 0} 段
            </div>
          </div>
          <div>
            <div className="text-faint">模型输出进度</div>
            <div className="mt-0.5 font-medium text-fg">
              {sum.model_chars ?? 0} 字 · 识别 {sum.ops_detected ?? 0} 项操作
            </div>
          </div>
          <div>
            <div className="text-faint">落库待确认项</div>
            <div className="mt-0.5 font-medium text-fg">
              绑定 {sum.proposed_bindings ?? 0} 处 · 成员 {sum.added_members ?? 0} 项
            </div>
          </div>
        </section>

        {/* 识别到的实体列表 */}
        {touched.length > 0 ? (
          <section className="space-y-1.5">
            <div className="font-medium text-fg">本次新增或更新的实体（点击跳转审阅）</div>
            <div className="flex flex-wrap gap-1.5">
              {touched.map((ent) => (
                <button
                  key={ent.id}
                  type="button"
                  className="btn btn-xs"
                  onClick={() => onPickEntity(ent.id)}
                  data-discover-touched-entity={ent.key}
                >
                  <span>{ent.label}</span>
                  <span className="font-mono text-faint">（{ent.key}）</span>
                </button>
              ))}
            </div>
          </section>
        ) : candKeys.length > 0 ? (
          <section className="space-y-1.5">
            <div className="font-medium text-fg">实时识别到的候选实体标识</div>
            <div className="flex flex-wrap gap-1.5 text-2xs">
              {candKeys.map((k) => (
                <span key={k} className="rounded border bg-panel px-2 py-0.5 font-mono text-fg">
                  {k}
                </span>
              ))}
            </div>
          </section>
        ) : null}

        {/* 平台核验过滤原因 */}
        {skipped.length > 0 && (
          <section className="space-y-1">
            <div className="font-medium text-fg">未通过真实表列核验已自动过滤（{skipped.length} 项）</div>
            <ul className="max-h-28 list-disc space-y-0.5 overflow-y-auto rounded border bg-bg py-1.5 pr-2 pl-5 text-2xs text-faint">
              {skipped.map((reason, idx) => (
                <li key={idx}>{reason}</li>
              ))}
            </ul>
          </section>
        )}
      </div>
    </Modal>
  )
}
