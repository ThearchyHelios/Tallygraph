/**
 * 展示组件：stamp、metric、series、table、chart、report、text、notice、field、status（组件目录 v1 §3.5）。
 *
 * 数都是服务端渲染好的字（render_metric / render_cell），这里不格式化、不合计、不算差值（叙述层无算术）：表格只排序，
 * 图表只把已有的列画出来。点数字打开出处；没有出处的数照实标「无证据」。
 */
import { useEffect, useMemo, useState, useSyncExternalStore } from 'react'
import { ArrowDown, ArrowUp, Filter, RefreshCw, ShieldCheck, X } from 'lucide-react'
import clsx from 'clsx'
import { api } from '../../api/client'
import { FileLink } from '../../components/FileInput'
import { Notice, Spinner, StatusPill, useToast } from '../../components/ui'
import { isFileRef } from '../../lib/schemaForm'
import { Markdown } from '../../run/Markdown'
import { EvidenceDoc } from '../../run/EvidenceDoc'
import { useEvidence } from '../../store/evidence'
import { formatDay } from '../../lib/format'
import { STAMP_TEXT, VIEW_TEXT } from '../../lib/termsApp'
import type { ViewEvidence } from '../../typesApp'
import { Stamp } from '../Stamp'
import { Plot, type PlotSeries } from '../Plot'
import { blockState, evidenceOf, sourceOf, str, useView, type NodeProps } from '../context'
import { useViewParams } from './input'

/** 页面级轻量跨图点击筛选状态（按 appId + pageId 隔离） */
interface CrossFilter {
  column: string
  value: string
  sourceTitle: string
}

const CHART_ROW_CAP = 366
const crossFilters = new Map<string, CrossFilter | null>()
const crossListeners = new Set<() => void>()

function emitCrossFilter() {
  for (const fn of crossListeners) fn()
}

function subscribeCrossFilter(cb: () => void) {
  crossListeners.add(cb)
  return () => { crossListeners.delete(cb) }
}

function usePageCrossFilter(pageKey: string): CrossFilter | null {
  return useSyncExternalStore(
    subscribeCrossFilter,
    () => crossFilters.get(pageKey) ?? null,
    () => null,
  )
}

function togglePageCrossFilter(pageKey: string, next: CrossFilter | null) {
  const cur = crossFilters.get(pageKey) ?? null
  if (!next || (cur && cur.column === next.column && cur.value === next.value)) {
    crossFilters.set(pageKey, null)
  } else {
    crossFilters.set(pageKey, next)
  }
  emitCrossFilter()
}

function parseDeltaBadge(raw: unknown, labelRaw?: unknown): {
  text: string
  tone: 'up' | 'down' | 'flat'
  prefix: string
} | null {
  if (raw == null || raw === '') return null
  const prefix = typeof labelRaw === 'string' && labelRaw.trim() ? labelRaw.trim() : ''
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    const tone: 'up' | 'down' | 'flat' = raw > 0 ? 'up' : raw < 0 ? 'down' : 'flat'
    const pct = Math.abs(raw) <= 1 && raw !== 0 ? `${(raw * 100).toFixed(1)}%` : `${raw > 0 ? '+' : ''}${Number(raw.toFixed(2))}%`
    const signed = raw > 0 && !pct.startsWith('+') ? `+${pct}` : pct
    return { text: signed, tone, prefix }
  }
  if (typeof raw === 'string') {
    const s = raw.trim()
    if (!s) return null
    const tone: 'up' | 'down' | 'flat' = /^[+↑]|增长|上升/.test(s)
      ? 'up'
      : /^[-−↓]|下降|减少/.test(s)
        ? 'down'
        : (() => {
            const num = Number(s.replace(/[%+,，\s]/g, ''))
            if (!Number.isFinite(num) || num === 0) return 'flat'
            return num > 0 ? 'up' : 'down'
          })()
    return { text: s, tone, prefix }
  }
  return null
}

function parseSparkline(raw: unknown): number[] {
  if (!Array.isArray(raw)) return []
  return raw
    .map((x) => (typeof x === 'number' ? x : typeof x === 'string' ? Number(x.trim()) : NaN))
    .filter((n) => Number.isFinite(n))
}

function SparklineMini({ values }: { values: number[] }) {
  if (values.length < 2) return null
  const w = 88
  const h = 26
  const pad = 2
  const lo = Math.min(...values)
  const hi = Math.max(...values)
  const span = hi - lo || 1
  const pts = values.map((v, i) => {
    const x = pad + (i / (values.length - 1)) * (w - pad * 2)
    const y = pad + (1 - (v - lo) / span) * (h - pad * 2)
    return `${x.toFixed(1)},${y.toFixed(1)}`
  })
  const firstX = pad.toFixed(1)
  const lastX = (w - pad).toFixed(1)
  const baseY = (h - pad).toFixed(1)
  const area = `M${firstX},${baseY} L${pts.join(' L')} L${lastX},${baseY} Z`
  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} className="shrink-0 overflow-visible" aria-hidden>
      <path d={area} fill="var(--accent-soft)" opacity={0.65} />
      <polyline
        points={pts.join(' ')}
        fill="none"
        stroke="var(--viz-1)"
        strokeWidth={1.75}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

/** 这一块没有数据时说为什么：还没有可读的运行、正在生成、过期、出错。服务端给了原话就用原话 */
export function BlockState({ state, message }: { state: string; message?: string }) {
  const text = message || (state === 'empty' ? VIEW_TEXT.empty : state === 'running' ? VIEW_TEXT.running
    : state === 'stale' ? VIEW_TEXT.stale : state === 'withheld' ? VIEW_TEXT.withheld : VIEW_TEXT.error)
  return (
    <div className="flex items-center gap-1.5 text-2xs font-normal text-faint" data-block-state={state}
         style={state === 'error' ? { color: 'var(--err)' } : undefined}>
      {state === 'running' && <Spinner size={11} />}
      <span>{text}</span>
    </div>
  )
}

/** 数字：有出处的是按钮（点开出处），没有的照实标「无证据」 */
function Num({ text, evidence, label, className }: {
  text: string; evidence: ViewEvidence | null; label: string; className?: string
}) {
  const { openEvidence } = useView()
  if (!evidence) {
    return (
      <span className={clsx('tnum', className)} data-evidence="none">
        {text}
        <span className="chip ml-1.5 align-middle text-2xs font-normal" style={{ color: 'var(--st-waiting)' }}>{VIEW_TEXT.noEvidence}</span>
      </span>
    )
  }
  return (
    <button type="button" className={clsx('tnum rounded-sm text-left underline decoration-dotted decoration-1 underline-offset-4 hover:text-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-[color:var(--accent)]', className)}
            data-evidence={evidence.kind} title={VIEW_TEXT.evidence} aria-label={`${label} ${text}，${VIEW_TEXT.evidence}`}
            onClick={() => openEvidence(evidence, label, text)}>
      {text}
    </button>
  )
}

/**
 * 印章。按需视图（来源的 kind 为 on_demand）旁边给「刷新」：按页面当前的参数发起一次（同一组参数命中缓存就不新运行），
 * 预览里不给
 */
export function StampBlock({ node }: NodeProps) {
  const { model, appId, preview, onReload } = useView()
  const toast = useToast()
  const params = useViewParams()
  const [busy, setBusy] = useState(false)
  const view = str(node.data?.view)
  const src = sourceOf(model, node)
  const stamp = node.data?.stamp ?? src?.stamp
  const state = blockState(node)
  const onDemand = src?.kind === 'on_demand'
  const refresh = async () => {
    setBusy(true)
    try {
      const res = await api.apps.refreshView(appId, view, params)
      toast(res.cached ? VIEW_TEXT.cached : VIEW_TEXT.refreshed, 'ok')
      onReload?.()
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="space-y-1" data-component="stamp">
      {stamp ? <Stamp stamp={stamp} compact={!!node.props.compact} />
        : <BlockState {...(state ?? { state: 'empty', message: STAMP_TEXT.noStamp })} />}
      {onDemand && view && !preview && (
        <button type="button" className="btn btn-xs" disabled={busy || src?.state === 'running'} data-view-refresh={view}
                onClick={() => void refresh()}>
          {busy ? <Spinner size={11} /> : <RefreshCw size={11} aria-hidden />} {busy ? VIEW_TEXT.refreshing : VIEW_TEXT.refresh}
        </button>
      )}
    </div>
  )
}

export function MetricBlock({ node }: NodeProps) {
  const data = node.data ?? {}
  const label = str(node.props.label) || str(data.name) || node.id
  const state = blockState(node)
  const text = str(data.text)
  // 单位只写一处。口径卡写了单位的，服务端交来的字已经带着它（render_metric：「18,218.54元」），data.unit 只是说明是哪个
  // 单位，不再在下面另写一行；口径卡没写单位（data.unit 是空串）、绑定单元格（字不带单位，render_cell）的，写搭建者在
  // 属性里填的单位
  const unit = str(data.unit) ? '' : str(node.props.unit)

  const deltaRaw = data.delta ?? data.change_pct ?? data.yoy ?? data.mom ?? node.props.delta ?? node.props.change_pct
  const deltaLabel = data.delta_label ?? node.props.delta_label ?? (data.yoy != null ? '同比' : data.mom != null ? '环比' : '')
  const delta = useMemo(() => parseDeltaBadge(deltaRaw, deltaLabel), [deltaRaw, deltaLabel])
  const sparkline = useMemo(() => parseSparkline(data.sparkline ?? node.props.sparkline), [data.sparkline, node.props.sparkline])

  const progressPct = useMemo(() => {
    const explicit = asNumber(data.progress ?? node.props.progress)
    if (explicit != null) {
      const pct = explicit > 0 && explicit <= 1 ? explicit * 100 : explicit
      return Math.max(0, Math.min(100, pct))
    }
    const targetVal = asNumber(data.target ?? node.props.target)
    const curVal = asNumber(data.value ?? text.replace(/[^0-9.-]/g, ''))
    if (targetVal != null && targetVal > 0 && curVal != null) {
      return Math.max(0, Math.min(100, (curVal / targetVal) * 100))
    }
    return null
  }, [data.progress, node.props.progress, data.target, node.props.target, data.value, text])

  return (
    <div className="rounded-lg border bg-panel p-3" data-component="metric" data-metric-state={str(data.state) || 'ok'}>
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0 truncate text-2xs text-faint">{label}</div>
        {delta && !state && data.state !== 'masked' && (
          <span
            className="tnum inline-flex shrink-0 items-center gap-0.5 rounded-full px-1.5 py-0.5 text-[10px] font-medium"
            style={
              delta.tone === 'up'
                ? { background: 'var(--st-done-soft)', color: 'var(--st-done)' }
                : delta.tone === 'down'
                  ? { background: 'var(--st-failed-soft)', color: 'var(--st-failed)' }
                  : { background: 'var(--bg-hover)', color: 'var(--text-dim)' }
            }
            data-metric-delta={delta.tone}
          >
            {delta.prefix && <span>{delta.prefix}</span>}
            <span aria-hidden>{delta.tone === 'up' ? '↑' : delta.tone === 'down' ? '↓' : '→'}</span>
            <span>{delta.text}</span>
          </span>
        )}
      </div>
      <div className="mt-1 flex items-end justify-between gap-2">
        <div className="min-w-0 text-2xl font-semibold leading-tight text-fg">
          {state ? <BlockState {...state} />
            : data.state === 'masked' ? <span className="text-sm font-normal italic text-faint">{text || VIEW_TEXT.masked}</span>
            : <Num text={text || '—'} evidence={evidenceOf(data.evidence)} label={label} />}
        </div>
        {sparkline.length >= 2 && !state && data.state !== 'masked' && <SparklineMini values={sparkline} />}
      </div>
      {unit && <div className="mt-1 text-2xs text-dim">{unit}</div>}
      {progressPct != null && !state && data.state !== 'masked' && (
        <div className="mt-2 space-y-1" data-metric-progress={Math.round(progressPct)}>
          <div className="flex items-center justify-between text-[10px] text-faint">
            <span>目标达成</span>
            <span className="tnum font-medium text-dim">{Math.round(progressPct)}%</span>
          </div>
          <div className="h-1.5 overflow-hidden rounded-full bg-hover">
            <div
              className="h-full rounded-full transition-all"
              style={{
                width: `${progressPct}%`,
                background: progressPct >= 100 ? 'var(--st-done)' : 'var(--accent)',
              }}
            />
          </div>
        </div>
      )}
    </div>
  )
}

/** x 轴上的一个点写成日期（同一天的几次写到分钟）：趋势按封存运行的结束时间排 */
function pointLabel(asOf: string, sameDay: boolean): string {
  if (!asOf) return '—'
  if (!sameDay) return formatDay(asOf)
  const d = new Date(asOf)
  return Number.isNaN(d.getTime()) ? asOf : `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/**
 * 趋势：服务端按处置给好线和断点——dual 两条线（旧版本、新版本），incomparable 两段之间断开并写明前后不可比，
 * recompute 只给新版本、写一句说明；试运行预览里只有一个点，服务端写在 note 里的说明照写。点一个点打开那一次运行里
 * 这个指标的出处
 */
export function SeriesBlock({ node }: NodeProps) {
  const { openEvidence } = useView()
  const data = node.data ?? {}
  const label = str(node.props.label) || node.id
  const state = blockState(node)
  const { categories, series, breaks, notes } = useMemo(() => {
    const raw: Record<string, any>[] = Array.isArray(data.series) ? data.series : []
    const points = raw.map((l) => (Array.isArray(l.points) ? l.points : []) as Record<string, any>[])
    // 同一业务时刻可能有多次出具。同一条线内逐个保留原顺序，跨线按时刻和出现次序对齐。
    const stamps = new Map<string, string>()
    const byRun = new Map<string, string>()
    const lookups = points.map(line => {
      const seen = new Map<string, number>()
      return new Map(line.map(p => {
        const stamp = str(p.as_of) || str(p.run_id)
        const index = seen.get(stamp) ?? 0
        seen.set(stamp, index + 1)
        const key = JSON.stringify([stamp, index])
        stamps.set(key, stamp)
        byRun.set(str(p.run_id), key)
        return [key, p] as const
      }))
    })
    const keys = Array.from(stamps.keys()).sort((a, b) => (Date.parse(stamps.get(a)!) || 0) - (Date.parse(stamps.get(b)!) || 0))
    const days = new Set(Array.from(stamps.values()).map(k => k.slice(0, 10)))
    const sameDay = days.size === 1 && keys.length > 1
    const lines: PlotSeries[] = raw.map((l, li) => {
      const at = lookups[li]
      return {
        name: str(l.label) || label,
        values: keys.map((k) => (typeof at.get(k)?.value === 'number' ? at.get(k)!.value : null)),
        texts: keys.map((k) => str(at.get(k)?.text) || undefined),
        evidence: keys.map((k) => evidenceOf(at.get(k)?.evidence)),
      }
    })
    const brk: { index: number; label: string }[] = []
    const extra: string[] = []
    for (const b of Array.isArray(data.breaks) ? data.breaks : []) {
      const after = byRun.get(str(b?.after_run))
      const index = after ? keys.indexOf(after) + 1 : -1
      if (index > 0 && index < keys.length) brk.push({ index, label: VIEW_TEXT.incomparable })
      if (str(b?.text)) extra.push(str(b.text))
    }
    // 服务端照实写的说明：试运行预览里只有这一次试运行一个点，写明没有趋势
    if (str(data.note)) extra.push(str(data.note))
    return { categories: keys.map(k => pointLabel(stamps.get(k)!, sameDay)), series: lines, breaks: brk, notes: extra }
  }, [data, label])
  const unit = str(data.unit)
  return (
    <div className="rounded-lg border bg-panel p-3" data-component="series" data-series-mode={str(data.mode) || 'single'}>
      <div className="mb-1.5 text-2xs text-faint">{label}{unit && `（${unit}）`}</div>
      {state ? <BlockState {...state} />
        : categories.length
          ? <Plot kind={node.props.chart === 'bar' ? 'bar' : 'line'} categories={categories} series={series} breaks={breaks}
                  label={label} onPick={(s, i) => {
                    const ev = series[s].evidence?.[i]
                    if (ev) openEvidence(ev, `${label} · ${categories[i]}`, series[s].texts?.[i] ?? undefined)
                  }} />
          : <BlockState state="empty" message={VIEW_TEXT.noPoints} />}
      {notes.map((n, i) => <div key={i} className="mt-1 text-2xs text-dim" data-series-note="">{n}</div>)}
    </div>
  )
}

const asNumber = (v: unknown): number | null => {
  if (typeof v === 'number' && Number.isFinite(v)) return v
  if (typeof v === 'string' && /^[-+]?\d[\d,]*(\.\d+)?$/.test(v.trim())) return Number(v.replace(/,/g, ''))
  return null
}

const cellText = (v: unknown) => (v == null ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v))

const rowsOf = (data: Record<string, any>): unknown[][] =>
  (Array.isArray(data.rows) ? data.rows : []).map((r: unknown) => (Array.isArray(r) ? r : []))

/** 表格：只排序，不出合计行（叙述层无算术）。样式同运行成果里的查询结果表；「查看出处」打开整份查询快照 */
export function TableBlock({ node }: NodeProps) {
  const { openEvidence, appId, model } = useView()
  const pageKey = `${appId}:${model.page.id}`
  const pageFilter = usePageCrossFilter(pageKey)
  const data = node.data ?? {}
  const state = blockState(node)
  const title = str(node.props.title)
  const columns: string[] = Array.isArray(data.columns) ? data.columns.map(str) : []
  const all = useMemo(() => rowsOf(data), [data])
  const masked = new Set<string>(Array.isArray(data.masked) ? data.masked.map(str) : [])
  // 服务端已按 props.sort 排过；这里只管人点表头换的排序
  const [sort, setSort] = useState<{ col: number; desc: boolean } | null>(null)

  const filterColIdx = useMemo(() => {
    if (!pageFilter || !columns.length) return -1
    const exact = columns.indexOf(pageFilter.column)
    if (exact >= 0) return exact
    return columns.findIndex((_, j) => all.some((r) => cellText(r[j]) === pageFilter.value))
  }, [pageFilter, columns, all])

  const filteredAll = useMemo(() => {
    if (!pageFilter || filterColIdx < 0) return all
    return all.filter((r) => cellText(r[filterColIdx]) === pageFilter.value)
  }, [all, pageFilter, filterColIdx])

  const rows = useMemo(() => {
    if (!sort) return filteredAll
    return [...filteredAll].sort((a, b) => {
      const x = a[sort.col]
      const y = b[sort.col]
      const nx = asNumber(x)
      const ny = asNumber(y)
      const c = nx != null && ny != null ? nx - ny : cellText(x).localeCompare(cellText(y), 'zh-CN')
      return sort.desc ? -c : c
    })
  }, [filteredAll, sort])
  const total = typeof data.total_rows === 'number' ? data.total_rows : all.length
  const evidence = evidenceOf(data.evidence)
  const numeric = columns.map((_, j) => rows.some((r) => asNumber(r[j]) != null) && !masked.has(columns[j]))

  return (
    <div className="rounded-lg border bg-panel" data-component="table">
      {(title || (pageFilter && filterColIdx >= 0)) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2">
          {title ? <div className="text-xs font-medium">{title}</div> : <span />}
          {pageFilter && filterColIdx >= 0 && (
            <span
              className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-2xs font-medium"
              style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
              data-cross-filter-pill=""
            >
              <Filter size={10} aria-hidden />
              <span>联动筛选：{columns[filterColIdx]} = {pageFilter.value}</span>
              <button
                type="button"
                onClick={() => togglePageCrossFilter(pageKey, null)}
                aria-label="清除联动筛选"
                title="清除联动筛选"
                className="ml-0.5 rounded-full p-0.5 hover:bg-hover"
                data-cross-filter-clear=""
              >
                <X size={10} aria-hidden />
              </button>
            </span>
          )}
        </div>
      )}
      {state || !columns.length ? <div className="px-3 py-2"><BlockState {...(state ?? { state: 'empty' })} /></div> : (
        <>
          <div className="max-h-[480px] overflow-auto">
            <table className="w-full text-2xs">
              <thead className="sticky top-0">
                <tr className="border-b bg-elev">
                  {columns.map((c, j) => {
                    const on = sort?.col === j
                    return (
                      <th key={c} className={clsx('mono px-1.5 py-1 font-medium text-dim', numeric[j] ? 'text-right' : 'text-left')}
                          aria-sort={on ? (sort!.desc ? 'descending' : 'ascending') : 'none'}>
                        <button type="button" className="inline-flex items-center gap-0.5 hover:text-fg"
                                onClick={() => setSort(on ? (sort!.desc ? null : { col: j, desc: true }) : { col: j, desc: false })}>
                          {c}
                          {on && (sort!.desc ? <ArrowDown size={10} aria-label={VIEW_TEXT.sortDesc} />
                            : <ArrowUp size={10} aria-label={VIEW_TEXT.sortAsc} />)}
                        </button>
                      </th>
                    )
                  })}
                </tr>
              </thead>
              <tbody>
                {rows.map((r, i) => (
                  <tr key={i} className="border-b last:border-0">
                    {columns.map((c, j) => (
                      <td key={c} className={clsx('mono max-w-[220px] truncate px-1.5 py-1 text-dim', numeric[j] && 'tnum text-right')}
                          data-masked={masked.has(c) ? '' : undefined} title={cellText(r[j])}>
                        {masked.has(c) ? <span className="font-sans italic text-faint">{cellText(r[j]) || VIEW_TEXT.masked}</span>
                          : r[j] == null ? <span className="opacity-40">null</span> : cellText(r[j])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex flex-wrap items-center gap-x-2 border-t px-2 py-1 text-2xs text-dim">
            <span className="tnum">{rows.length < total ? VIEW_TEXT.rowsOf(rows.length, total) : VIEW_TEXT.rows(total)}</span>
            {data.truncated && rows.length >= total && <span style={{ color: 'var(--st-waiting)' }}>{VIEW_TEXT.truncated}</span>}
            <span className="flex-1" />
            {evidence?.artifact && (
              <button type="button" className="inline-flex items-center gap-1 rounded px-1 hover:bg-hover hover:text-fg"
                      data-table-evidence="" onClick={() => openEvidence(evidence, title || node.id)}>
                <ShieldCheck size={10} aria-hidden /> {VIEW_TEXT.evidence}
              </button>
            )}
          </div>
        </>
      )}
    </div>
  )
}

/** 图表：按表格的列画折线或柱状，不聚合。x 是一列，y 最多四列；遮罩的列不画 */
export function ChartBlock({ node }: NodeProps) {
  const { appId, model } = useView()
  const pageKey = `${appId}:${model.page.id}`
  const pageFilter = usePageCrossFilter(pageKey)
  const data = node.data ?? {}
  const state = blockState(node)
  const title = str(node.props.title) || node.id
  const columns: string[] = Array.isArray(data.columns) ? data.columns.map(str) : []
  const rows = useMemo(() => rowsOf(data), [data])
  const masked = new Set<string>(Array.isArray(data.masked) ? data.masked.map(str) : [])
  const x = str(node.props.x) || columns[0]
  const ys: string[] = (Array.isArray(node.props.y) ? node.props.y.map(str) : columns.slice(1, 2))
    .filter((c: string) => columns.includes(c) && c !== x && !masked.has(c)).slice(0, 4)
  const xi = columns.indexOf(x)
  const shown = rows.slice(0, CHART_ROW_CAP)
  const categories = useMemo(() => shown.map((r) => cellText(r[xi])), [shown, xi])
  const activeCat = pageFilter && pageFilter.column === x ? pageFilter.value : null

  return (
    <div className="rounded-lg border bg-panel p-3" data-component="chart">
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs font-medium">{title}</div>
        {activeCat && (
          <button
            type="button"
            onClick={() => togglePageCrossFilter(pageKey, null)}
            className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-2xs font-medium"
            style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
            title="点击清除跨组件联动筛选"
            data-chart-filter-clear=""
          >
            <span>已选：{activeCat}</span>
            <X size={10} aria-hidden />
          </button>
        )}
      </div>
      {state ? <BlockState {...state} />
        : xi >= 0 && ys.length && shown.length
          ? (
            <>
              <Plot
                kind={node.props.chart === 'line' ? 'line' : 'bar'}
                label={title}
                categories={categories}
                activeCategory={activeCat}
                pickHint="点击按此分类联动筛选同页表格"
                onPick={(_s, idx) => {
                  const picked = categories[idx]
                  if (!picked) return
                  togglePageCrossFilter(pageKey, { column: x, value: picked, sourceTitle: title })
                }}
                series={ys.map((c) => {
                  const at = columns.indexOf(c)
                  return { name: c, values: shown.map((r) => asNumber(r[at])), texts: shown.map((r) => cellText(r[at])) }
                })}
              />
              {rows.length > shown.length && <div className="mt-1 text-2xs text-faint">{VIEW_TEXT.rowsOf(shown.length, rows.length)}</div>}
            </>
          )
          : <BlockState state="empty" message={VIEW_TEXT.noPoints} />}
    </div>
  )
}

/** 报告：同运行成果里的报告，逐段可点开证据（EvidenceDoc）。文档按工件 id 取，取不到照实说 */
export function ReportBlock({ node }: NodeProps) {
  const data = node.data ?? {}
  const state = blockState(node)
  const title = str(node.props.title)
  const artifact = str(data.doc_artifact)
  const runId = evidenceOf(data.evidence)?.run_id
  return (
    <div className="rounded-lg border bg-panel p-3" data-component="report">
      {title && <div className="mb-1.5 text-xs font-medium">{title}</div>}
      {state ? <BlockState {...state} />
        : artifact ? <ReportDoc artifact={artifact} runId={runId} label={title || node.id} />
        : <BlockState state="empty" />}
    </div>
  )
}

export function ReportDoc({ artifact, runId, label }: { artifact: string; runId?: string; label: string }) {
  const slot = useEvidence((s) => s.docs[artifact])
  const loadDoc = useEvidence((s) => s.loadDoc)
  useEffect(() => { void loadDoc(artifact) }, [artifact, loadDoc])
  if (!slot || slot.status === 'loading') return <div className="flex items-center gap-1.5 text-2xs text-faint"><Spinner size={11} /></div>
  if (slot.status === 'error' || !slot.data) return <BlockState state="error" message={VIEW_TEXT.reportFailed} />
  return <EvidenceDoc doc={slot.data} artifact={artifact} runId={runId} label={label} tally runClass="formal" settled />
}

export function TextBlock({ node }: NodeProps) {
  return <div className="text-sm leading-relaxed" data-component="text"><Markdown text={str(node.props.markdown)} /></div>
}

export function NoticeBlock({ node }: NodeProps) {
  const tone = node.props.tone === 'error' ? 'err' : node.props.tone === 'warn' ? 'warn' : 'info'
  return <Notice tone={tone} attr={{ 'data-component': 'notice' }}>{str(node.props.text)}</Notice>
}

/** 字段：运行输入、成果字段、运行信息。输入和逐字取自报告的成果能点开出处 */
export function FieldBlock({ node }: NodeProps) {
  const data = node.data ?? {}
  const label = str(node.props.label) || node.id
  const state = blockState(node)
  const text = str(data.text)
  const evidence = evidenceOf(data.evidence)
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 text-xs" data-component="field">
      <span className="text-faint">{label}</span>
      {state ? <BlockState {...state} />
        : data.state === 'masked' ? <span className="italic text-faint">{text || VIEW_TEXT.masked}</span>
        // 绑定的输入是提交的文件（normal-user-apps N9）：写成可下载的链接
        : isFileRef(data.value) ? <FileLink file={data.value} />
        : !text ? <span className="text-faint">—</span>
        : evidence && evidence.kind !== 'report' ? <Num text={text} evidence={evidence} label={label} />
        : evidence ? <ReportText text={text} evidence={evidence} label={label} />
        : <span className="whitespace-pre-wrap text-fg">{text}</span>}
    </div>
  )
}

/** 逐字取自报告的成果字段：文字照常写，旁边一个「查看出处」打开那份报告 */
function ReportText({ text, evidence, label }: { text: string; evidence: ViewEvidence; label: string }) {
  const { openEvidence } = useView()
  return (
    <span className="min-w-0">
      <span className="whitespace-pre-wrap text-fg">{text}</span>
      <button type="button" className="ml-1.5 inline-flex items-center gap-0.5 text-2xs text-dim hover:text-fg"
              data-evidence="report" onClick={() => openEvidence(evidence, label, text)}>
        <ShieldCheck size={10} aria-hidden /> {VIEW_TEXT.evidence}
      </button>
    </span>
  )
}

export function StatusBlock({ node }: NodeProps) {
  const data = node.data ?? {}
  const label = str(node.props.label)
  const state = blockState(node)
  const status = str(data.value ?? data.status)
  return (
    <div className="flex items-center gap-2 text-xs" data-component="status">
      {label && <span className="text-faint">{label}</span>}
      {state ? <BlockState {...state} /> : status ? <StatusPill status={status} /> : <span className="text-faint">—</span>}
    </div>
  )
}
