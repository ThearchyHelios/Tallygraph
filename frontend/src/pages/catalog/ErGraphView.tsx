import '../../canvas/xyflow.css'
import { memo, useEffect, useMemo, useState } from 'react'
import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react'
import { ArrowLeft, Database, GitFork, KeyRound, Search, Sparkles } from 'lucide-react'
import clsx from 'clsx'
import { api } from '../../api/client'
import type { CatalogDetail, CatalogTableKind, CatalogTableRow } from '../../types'
import { EmptyState, ErrorState, Spinner } from '../../components/ui'
import { formatNumber } from '../../lib/format'
import { CATALOG_KIND_LABEL } from '../../lib/terms'

const MAX_GRAPH_TABLES = 80
const FETCH_CONCURRENCY = 6

type NodeRole = 'core' | 'connected' | 'isolated'
type FilterMode = 'all' | 'core' | 'connected' | 'isolated'

interface ErColumnSummary {
  name: string
  type: string
  label: string | null
  pk: boolean
  fk: boolean
}

interface ErNodeData extends Record<string, unknown> {
  tableName: string
  label: string | null
  kind: CatalogTableKind | null
  role: NodeRole
  usage: number
  degree: number
  totalCols: number
  columns: ErColumnSummary[]
  selected: boolean
  onOpen: (table: string) => void
}

interface ErEdgeInfo {
  id: string
  from: string
  to: string
  fromCols: string[]
  toCols: string[]
  confirmed: boolean
  cardinality: string | null
}

export interface ErGraphViewProps {
  sourceId: string
  sourceName: string
  rows: CatalogTableRow[]
  selectedTable?: string | null
  onOpenTable: (table: string) => void
  onBack: () => void
}

const ErTableNode = memo(function ErTableNode({ data }: NodeProps<Node<ErNodeData>>) {
  const isCore = data.role === 'core'
  const isIsolated = data.role === 'isolated'

  const borderStyle = data.selected
    ? 'var(--accent)'
    : isCore
      ? 'color-mix(in srgb, var(--accent) 65%, var(--border-strong))'
      : isIsolated
        ? 'color-mix(in srgb, var(--st-waiting) 55%, var(--border))'
        : 'var(--border-strong)'

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={() => data.onOpen(data.tableName)}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault()
          data.onOpen(data.tableName)
        }
      }}
      className={clsx(
        'w-[248px] cursor-pointer overflow-hidden rounded-lg bg-panel text-left transition-shadow outline-none',
        'focus-visible:ring-2 focus-visible:ring-[var(--accent)]',
        isIsolated ? 'border border-dashed' : 'border',
      )}
      style={{
        borderColor: borderStyle,
        boxShadow: isCore ? 'var(--elev-2)' : 'var(--elev-1)',
      }}
      data-er-node={data.tableName}
      data-er-role={data.role}
    >
      <Handle type="target" position={Position.Left} className="!h-2 !w-2 !border-0 !bg-[var(--border-strong)]" />
      <div
        className="border-b px-3 py-2"
        style={{
          borderColor: 'var(--hairline)',
          background: isCore
            ? 'color-mix(in srgb, var(--accent) 10%, var(--bg-elev))'
            : isIsolated
              ? 'color-mix(in srgb, var(--st-waiting) 8%, var(--bg-elev))'
              : 'var(--bg-elev)',
        }}
      >
        <div className="flex items-center justify-between gap-1.5">
          <span className="min-w-0 truncate text-xs font-semibold text-fg" title={data.label ?? data.tableName}>
            {data.label ?? data.tableName}
          </span>
          {isCore && (
            <span
              className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium"
              style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
            >
              核心事实表
            </span>
          )}
          {isIsolated && (
            <span
              className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium"
              style={{ background: 'var(--st-waiting-soft)', color: 'var(--st-waiting)' }}
            >
              孤岛表
            </span>
          )}
          {!isCore && !isIsolated && data.kind && (
            <span className="shrink-0 rounded bg-hover px-1.5 py-0.5 text-[10px] text-dim">
              {CATALOG_KIND_LABEL[data.kind]}
            </span>
          )}
        </div>
        <div className="mt-0.5 flex items-center justify-between gap-2 text-[11px] text-faint">
          <span className="mono min-w-0 truncate">{data.tableName}</span>
          <span className="tnum shrink-0">{data.degree > 0 ? `${data.degree} 关联` : '无外键'}</span>
        </div>
      </div>

      <div className="divide-y divide-[var(--hairline)] px-2.5 py-1">
        {data.columns.map((col) => (
          <div key={col.name} className="flex items-center gap-1.5 py-1 text-[11px]">
            {col.pk ? (
              <span
                className="inline-flex shrink-0 items-center gap-0.5 rounded px-1 text-[9px] font-semibold"
                style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                title="主键列"
              >
                <KeyRound size={8} aria-hidden /> PK
              </span>
            ) : col.fk ? (
              <span
                className="inline-flex shrink-0 items-center rounded bg-hover px-1 text-[9px] font-medium text-dim"
                title="关联外键列"
              >
                FK
              </span>
            ) : (
              <span className="w-4 shrink-0 text-center text-faint">·</span>
            )}
            <span className="mono min-w-0 flex-1 truncate text-fg" title={col.label ? `${col.name}（${col.label}）` : col.name}>
              {col.name}
            </span>
            <span className="mono max-w-[68px] shrink-0 truncate text-[10px] text-faint">{col.type || '—'}</span>
          </div>
        ))}
        {data.totalCols > data.columns.length && (
          <div className="py-1 text-center text-[10px] text-faint">
            其余 {formatNumber(data.totalCols - data.columns.length)} 列 · 点击查看详情
          </div>
        )}
      </div>
      <Handle type="source" position={Position.Right} className="!h-2 !w-2 !border-0 !bg-[var(--border-strong)]" />
    </div>
  )
})

const NODE_TYPES = { erTable: ErTableNode }

function normalizeTableRef(raw: string, byLower: Map<string, string>): string | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  const direct = byLower.get(trimmed.toLowerCase())
  if (direct) return direct
  const short = trimmed.includes('.') ? trimmed.split('.').pop()! : trimmed
  return byLower.get(short.toLowerCase()) ?? null
}

export default function ErGraphView({
  sourceId,
  sourceName,
  rows,
  selectedTable,
  onOpenTable,
  onBack,
}: ErGraphViewProps) {
  const scopedRows = useMemo(
    () => rows.filter((r) => r.in_schema).slice(0, MAX_GRAPH_TABLES),
    [rows],
  )
  const [details, setDetails] = useState<Record<string, CatalogDetail>>({})
  const [loading, setLoading] = useState(true)
  const [loadedCount, setLoadedCount] = useState(0)
  const [loadErr, setLoadErr] = useState<unknown>(null)
  const [filter, setFilter] = useState<FilterMode>('all')
  const [query, setQuery] = useState('')

  useEffect(() => {
    let alive = true
    setLoading(true)
    setLoadErr(null)
    setLoadedCount(0)
    setDetails({})

    if (scopedRows.length === 0) {
      setLoading(false)
      return () => { alive = false }
    }

    const queue = [...scopedRows]
    const acc: Record<string, CatalogDetail> = {}
    let finished = 0
    let firstError: unknown = null

    const worker = async () => {
      while (queue.length > 0 && alive) {
        const next = queue.shift()
        if (!next) break
        try {
          const d = await api.dataCatalog.get(sourceId, next.table_name)
          if (!alive) return
          acc[next.table_name] = d
        } catch (e) {
          if (!firstError) firstError = e
        } finally {
          finished += 1
          if (alive) setLoadedCount(finished)
        }
      }
    }

    void Promise.all(
      Array.from({ length: Math.min(FETCH_CONCURRENCY, scopedRows.length) }, () => worker()),
    ).then(() => {
      if (!alive) return
      if (Object.keys(acc).length === 0 && firstError) {
        setLoadErr(firstError)
      } else {
        setDetails(acc)
      }
      setLoading(false)
    })

    return () => { alive = false }
  }, [sourceId, scopedRows])

  const graphModel = useMemo(() => {
    const byLower = new Map<string, string>()
    for (const r of scopedRows) {
      byLower.set(r.table_name.toLowerCase(), r.table_name)
      if (r.qualified) byLower.set(r.qualified.toLowerCase(), r.table_name)
    }

    const edgeMap = new Map<string, ErEdgeInfo>()
    const fkColsByTable = new Map<string, Set<string>>()
    const markFk = (tbl: string, cols: string[]) => {
      let set = fkColsByTable.get(tbl)
      if (!set) {
        set = new Set()
        fkColsByTable.set(tbl, set)
      }
      for (const c of cols) set.add(c)
    }

    for (const r of scopedRows) {
      const d = details[r.table_name]
      if (!d) continue

      for (const rel of d.notes.relations ?? []) {
        if (rel.status === 'rejected') continue
        const target = normalizeTableRef(rel.to_table, byLower)
        if (!target || target === r.table_name) continue
        const key = `${r.table_name}->${target}:${rel.columns.join(',')}`
        edgeMap.set(key, {
          id: key,
          from: r.table_name,
          to: target,
          fromCols: rel.columns,
          toCols: rel.to_columns,
          confirmed: rel.status === 'confirmed' || rel.source === 'fk',
          cardinality: rel.cardinality ?? null,
        })
        markFk(r.table_name, rel.columns)
        markFk(target, rel.to_columns)
      }

      for (const fk of d.structure?.foreign_keys ?? []) {
        const target = normalizeTableRef(fk.to_table, byLower)
        if (!target || target === r.table_name) continue
        const key = `${r.table_name}->${target}:${fk.columns.join(',')}`
        if (!edgeMap.has(key)) {
          edgeMap.set(key, {
            id: key,
            from: r.table_name,
            to: target,
            fromCols: fk.columns,
            toCols: fk.to_columns,
            confirmed: true,
            cardinality: null,
          })
          markFk(r.table_name, fk.columns)
          markFk(target, fk.to_columns)
        }
      }
    }

    // 若库中尚未登记外键也未起草关系，基于同名主键/xxx_id 轻量推断候选连线供冷启动参考
    if (edgeMap.size === 0 && Object.keys(details).length > 1) {
      const pkMap = new Map<string, { table: string; col: string }>()
      for (const r of scopedRows) {
        const d = details[r.table_name]
        const pks = d?.structure?.primary_key ?? []
        if (pks.length === 1) {
          const pk = pks[0]
          const base = r.table_name.toLowerCase().replace(/s$/, '')
          pkMap.set(`${base}_id`, { table: r.table_name, col: pk })
          if (pk.toLowerCase() !== 'id') {
            pkMap.set(pk.toLowerCase(), { table: r.table_name, col: pk })
          }
        }
      }
      for (const r of scopedRows) {
        const d = details[r.table_name]
        for (const col of d?.structure?.columns ?? []) {
          if (col.pk) continue
          const hit = pkMap.get(col.name.toLowerCase())
          if (hit && hit.table !== r.table_name) {
            const key = `${r.table_name}->${hit.table}:${col.name}`
            if (!edgeMap.has(key)) {
              edgeMap.set(key, {
                id: key,
                from: r.table_name,
                to: hit.table,
                fromCols: [col.name],
                toCols: [hit.col],
                confirmed: false,
                cardinality: null,
              })
              markFk(r.table_name, [col.name])
              markFk(hit.table, [hit.col])
            }
          }
        }
      }
    }

    const allEdges = [...edgeMap.values()]
    const degree = new Map<string, number>()
    for (const e of allEdges) {
      degree.set(e.from, (degree.get(e.from) ?? 0) + 1)
      degree.set(e.to, (degree.get(e.to) ?? 0) + 1)
    }

    const roleByTable = new Map<string, NodeRole>()
    let coreCount = 0
    let connectedCount = 0
    let isolatedCount = 0

    for (const r of scopedRows) {
      const d = details[r.table_name]
      const deg = degree.get(r.table_name) ?? 0
      const kindItem = d?.notes.kind
      const kind = kindItem && kindItem.status !== 'rejected' ? kindItem.value : (r.kind ?? null)
      let role: NodeRole
      if (deg === 0) {
        role = 'isolated'
        isolatedCount += 1
      } else if (kind === 'fact' || deg >= 2) {
        role = 'core'
        coreCount += 1
      } else {
        role = 'connected'
        connectedCount += 1
      }
      roleByTable.set(r.table_name, role)
    }

    return {
      allEdges,
      degree,
      fkColsByTable,
      roleByTable,
      stats: {
        total: scopedRows.length,
        core: coreCount,
        connected: connectedCount,
        isolated: isolatedCount,
        relations: allEdges.length,
      },
    }
  }, [scopedRows, details])

  const { nodes, edges } = useMemo(() => {
    const q = query.trim().toLowerCase()
    const visibleRows = scopedRows.filter((r) => {
      const role = graphModel.roleByTable.get(r.table_name) ?? 'isolated'
      if (filter !== 'all' && role !== filter) return false
      if (!q) return true
      const d = details[r.table_name]
      const label = (d?.notes.label?.status !== 'rejected' ? d?.notes.label?.value : r.label) ?? ''
      return r.table_name.toLowerCase().includes(q) || label.toLowerCase().includes(q)
    })

    const visibleSet = new Set(visibleRows.map((r) => r.table_name))
    const coreTables = visibleRows.filter((r) => graphModel.roleByTable.get(r.table_name) === 'core')
    const connectedTables = visibleRows.filter((r) => graphModel.roleByTable.get(r.table_name) === 'connected')
    const isolatedTables = visibleRows.filter((r) => graphModel.roleByTable.get(r.table_name) === 'isolated')

    const posMap = new Map<string, { x: number; y: number }>()
    const COL_X_LEFT = 40
    const COL_X_CENTER = 370
    const COL_X_RIGHT = 700
    const ROW_GAP = 228

    // 核心事实表居中排布，关联维表分列两侧，孤岛表整齐排列在底部或网格中
    if (coreTables.length > 0 || connectedTables.length > 0) {
      coreTables.forEach((r, idx) => {
        const colOffset = idx % 2 === 1 && coreTables.length > 3 ? COL_X_CENTER + 310 : COL_X_CENTER
        const rowIdx = coreTables.length > 3 ? Math.floor(idx / 2) : idx
        posMap.set(r.table_name, { x: colOffset, y: 36 + rowIdx * ROW_GAP })
      })

      connectedTables.forEach((r, idx) => {
        const leftSide = idx % 2 === 0
        const sideIdx = Math.floor(idx / 2)
        const rightX = coreTables.length > 3 ? COL_X_RIGHT + 310 : COL_X_RIGHT
        posMap.set(r.table_name, {
          x: leftSide ? COL_X_LEFT : rightX,
          y: 36 + sideIdx * ROW_GAP,
        })
      })

      const connectedRows = Math.max(
        coreTables.length > 3 ? Math.ceil(coreTables.length / 2) : coreTables.length,
        Math.ceil(connectedTables.length / 2),
      )
      const baseIsolatedY = Math.max(40, connectedRows * ROW_GAP + 72)
      isolatedTables.forEach((r, idx) => {
        const col = idx % 3
        const row = Math.floor(idx / 3)
        posMap.set(r.table_name, {
          x: 40 + col * 300,
          y: baseIsolatedY + row * 210,
        })
      })
    } else {
      isolatedTables.forEach((r, idx) => {
        const col = idx % 4
        const row = Math.floor(idx / 4)
        posMap.set(r.table_name, {
          x: 40 + col * 290,
          y: 36 + row * 210,
        })
      })
    }

    const builtNodes: Node<ErNodeData>[] = visibleRows.map((r) => {
      const d = details[r.table_name]
      const stCols = d?.structure?.columns ?? []
      const pks = new Set(d?.structure?.primary_key ?? [])
      const fks = graphModel.fkColsByTable.get(r.table_name) ?? new Set<string>()
      const sortedCols = [...stCols].sort((a, b) => {
        const aKey = (a.pk || pks.has(a.name) ? 2 : 0) + (fks.has(a.name) ? 1 : 0)
        const bKey = (b.pk || pks.has(b.name) ? 2 : 0) + (fks.has(b.name) ? 1 : 0)
        return bKey - aKey
      })
      const colSummaries: ErColumnSummary[] = sortedCols.slice(0, 6).map((c) => {
        const colLabelItem = d?.notes.columns?.[c.name]?.label
        return {
          name: c.name,
          type: c.type,
          label: colLabelItem && colLabelItem.status !== 'rejected' ? colLabelItem.value : null,
          pk: c.pk || pks.has(c.name),
          fk: fks.has(c.name),
        }
      })

      const labelItem = d?.notes.label
      const kindItem = d?.notes.kind
      const role = graphModel.roleByTable.get(r.table_name) ?? 'isolated'

      return {
        id: r.table_name,
        type: 'erTable',
        position: posMap.get(r.table_name) ?? { x: 40, y: 40 },
        data: {
          tableName: r.table_name,
          label: (labelItem && labelItem.status !== 'rejected' ? labelItem.value : r.label) ?? null,
          kind: (kindItem && kindItem.status !== 'rejected' ? kindItem.value : r.kind) ?? null,
          role,
          usage: r.usage,
          degree: graphModel.degree.get(r.table_name) ?? 0,
          totalCols: stCols.length,
          columns: colSummaries,
          selected: selectedTable === r.table_name,
          onOpen: onOpenTable,
        },
      }
    })

    const builtEdges: Edge[] = graphModel.allEdges
      .filter((e) => visibleSet.has(e.from) && visibleSet.has(e.to))
      .map((e) => {
        const stroke = e.confirmed ? 'var(--accent)' : 'var(--text-faint)'
        const labelText = e.fromCols.length && e.toCols.length
          ? `${e.fromCols.join(', ')} → ${e.toCols.join(', ')}`
          : undefined
        return {
          id: e.id,
          source: e.from,
          target: e.to,
          type: 'smoothstep',
          animated: false,
          label: labelText,
          labelStyle: { fill: 'var(--text-dim)', fontSize: 10 },
          labelBgStyle: { fill: 'var(--bg-panel)', fillOpacity: 0.9 },
          labelBgPadding: [4, 2] as [number, number],
          labelBgBorderRadius: 4,
          style: {
            stroke,
            strokeWidth: e.confirmed ? 1.75 : 1.35,
            strokeDasharray: e.confirmed ? undefined : '5 4',
          },
          markerEnd: {
            type: MarkerType.ArrowClosed,
            color: stroke,
            width: 14,
            height: 14,
          },
        }
      })

    return { nodes: builtNodes, edges: builtEdges }
  }, [scopedRows, details, graphModel, filter, query, selectedTable, onOpenTable])

  return (
    <div className="flex min-h-0 flex-1 flex-col" data-catalog-er-graph="">
      <div className="flex flex-wrap items-center gap-2 border-b bg-panel px-4 py-2.5">
        <button type="button" className="btn btn-sm btn-ghost -ml-1" onClick={onBack} data-er-back="">
          <ArrowLeft size={12} aria-hidden /> 返回目录
        </button>
        <div className="flex items-center gap-1.5 text-xs font-semibold">
          <GitFork size={13} style={{ color: 'var(--accent)' }} aria-hidden />
          <span>「{sourceName}」表关系图谱</span>
        </div>
        <div className="flex flex-wrap items-center gap-1 pl-1" role="tablist" aria-label="图谱节点筛选">
          {([
            ['all', `全部（${formatNumber(graphModel.stats.total)}）`],
            ['core', `核心事实表（${formatNumber(graphModel.stats.core)}）`],
            ['connected', `关联表（${formatNumber(graphModel.stats.connected)}）`],
            ['isolated', `孤岛表（${formatNumber(graphModel.stats.isolated)}）`],
          ] as [FilterMode, string][]).map(([key, text]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={filter === key}
              onClick={() => setFilter(key)}
              className={clsx(
                'rounded-full px-2.5 py-1 text-2xs transition-colors',
                filter === key ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]' : 'text-dim hover:bg-hover',
              )}
              data-er-filter={key}
            >
              {text}
            </button>
          ))}
        </div>
        <span className="flex-1" />
        <div className="relative">
          <Search size={11} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-faint" aria-hidden />
          <input
            type="search"
            className="field !w-48 !py-1 pl-7 !text-xs"
            placeholder="搜索表名或中文名…"
            aria-label="搜索图谱中的表"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            data-er-search=""
          />
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-hairline bg-elev px-4 py-1.5 text-2xs text-faint">
        <div className="flex flex-wrap items-center gap-3">
          <span className="inline-flex items-center gap-1">
            <span className="inline-block h-0.5 w-3.5" style={{ background: 'var(--accent)' }} /> 已确认关系或外键
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="inline-block h-0.5 w-3.5 border-t border-dashed" style={{ borderColor: 'var(--text-faint)' }} /> 推断关联关系
          </span>
          <span className="inline-flex items-center gap-1">
            <Sparkles size={10} style={{ color: 'var(--accent)' }} aria-hidden /> 点击任意表节点可直达表目录详情
          </span>
        </div>
        <div className="tnum">
          {loading
            ? `正在加载表结构（${formatNumber(loadedCount)} / ${formatNumber(scopedRows.length)}）…`
            : `共识别 ${formatNumber(graphModel.stats.relations)} 条表间关系`}
          {rows.filter((r) => r.in_schema).length > MAX_GRAPH_TABLES && ` · 展示前 ${MAX_GRAPH_TABLES} 张高频表`}
        </div>
      </div>

      <div className="relative min-h-0 flex-1 bg-bg">
        {loading ? (
          <div className="flex h-full flex-col items-center justify-center gap-2 text-xs text-dim">
            <Spinner size={18} />
            <span>正在构建表关系拓扑（{formatNumber(loadedCount)} / {formatNumber(scopedRows.length)}）…</span>
          </div>
        ) : loadErr ? (
          <div className="mx-auto max-w-lg p-6">
            <ErrorState error={loadErr} onRetry={onBack} />
          </div>
        ) : nodes.length === 0 ? (
          <EmptyState
            icon={<Database size={22} />}
            title="没有符合筛选条件的表节点"
            body="请切换上方的分类标签或清空搜索关键词后重试。"
            offline={false}
            action={
              <button type="button" className="btn btn-sm" onClick={() => { setFilter('all'); setQuery('') }}>
                显示全部表
              </button>
            }
          />
        ) : (
          <ReactFlowProvider>
            <ReactFlow
              nodes={nodes}
              edges={edges}
              nodeTypes={NODE_TYPES}
              fitView
              fitViewOptions={{ padding: 0.18, maxZoom: 1.05 }}
              minZoom={0.2}
              maxZoom={1.6}
              proOptions={{ hideAttribution: true }}
              nodesDraggable
              nodesConnectable={false}
              elementsSelectable
            >
              <Background variant={BackgroundVariant.Dots} gap={18} size={1} color="var(--border)" />
              <Controls showInteractive={false} />
            </ReactFlow>
          </ReactFlowProvider>
        )}
      </div>
    </div>
  )
}
