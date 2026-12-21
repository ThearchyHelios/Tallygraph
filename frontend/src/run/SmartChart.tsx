import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { BarChart3, Download, GitCompare, Grid3X3, ImageDown, LineChart, PieChart, Table2 } from 'lucide-react'
import clsx from 'clsx'
import { formatNumber } from '../lib/format'

export type SmartChartMode = 'table' | 'bar' | 'line' | 'pie' | 'combo' | 'pivot'
export type PivotAgg = 'sum' | 'avg' | 'count' | 'max' | 'min'

export interface SmartChartProps {
  columns: string[]
  rows: unknown[][]
  masked?: string[]
  title?: string
  dense?: boolean
  mode: SmartChartMode
  onModeChange?: (mode: SmartChartMode) => void
  /** 点击柱子、折线点、扇区或透视行标签时触发下钻追问 */
  onDrillDown?: (label: string, colName: string) => void
  /** 表格模式由外层 ResultTable 渲染以保持存量 DOM 结构与高亮能力 */
  renderTable?: () => ReactNode
  /** 是否在组件内部渲染模式切换栏（外层已渲染工具条时可设为 false） */
  showModeBar?: boolean
  /** 嵌入已有边框的表格卡片内部时设为 true，省去外层重复圆角边框 */
  borderless?: boolean
}

const SYNTHETIC_INDEX_COL_RE = /^(?:#|行号)$/
const CODE_COL_RE = /(?:^|_)(?:id|code|no|num|seq|key|uuid|phone|tel|zip)(?:$|_)|编号|编码|代码|序号|工号|手机号/i
const TIME_COL_RE = /date|day|time|month|year|week|quarter|dt|日期|时间|月|年|周|季度|期间/i
const LEADING_ZERO_RE = /^[-+]?0\d+$/
const EMPTY_CELL_RE = /^(?:—|--|-|N\/A|null|无|暂无)$/i
const UNIT_SUFFIX_RE = /\s*(?:%|‰|元|人次|人|次|单|件|笔|条|个|台|家)$/
const ISO_DATE_LABEL_RE = /^(\d{4})[-/.](\d{1,2})(?:[-/.](\d{1,2}))?(?:\s+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?$/

function isMissingCell(v: unknown): boolean {
  if (v == null || v === '') return true
  if (typeof v === 'string') {
    const t = v.replace(/\*\*|__|`/g, '').trim()
    return !t || EMPTY_CELL_RE.test(t)
  }
  return false
}

function parseIsoDateSortKey(label: string): string | null {
  const m = label.trim().match(ISO_DATE_LABEL_RE)
  if (!m) return null
  const [, y, mo, d = '01', hh = '00', mm = '00', ss = '00'] = m
  return `${y}-${mo.padStart(2, '0')}-${d.padStart(2, '0')}T${hh.padStart(2, '0')}:${mm.padStart(2, '0')}:${ss.padStart(2, '0')}`
}

/** 调色板：全部取自 index.css 中已定义的语义与可视化设计变量 */
const PALETTE = [
  'var(--viz-1)',
  'var(--viz-2)',
  'var(--viz-3)',
  'var(--viz-4)',
  'var(--st-done)',
  'var(--st-running)',
] as const

export const SMART_CHART_MODES: { key: SmartChartMode; label: string; short: string; Icon: typeof Table2 }[] = [
  { key: 'table', label: '表格视图', short: '表格', Icon: Table2 },
  { key: 'bar', label: '柱状图', short: '柱状', Icon: BarChart3 },
  { key: 'line', label: '折线图', short: '折线', Icon: LineChart },
  { key: 'pie', label: '占比环形图', short: '占比', Icon: PieChart },
  { key: 'combo', label: '双轴图（柱与线）', short: '双轴', Icon: GitCompare },
  { key: 'pivot', label: '透视交叉表', short: '透视', Icon: Grid3X3 },
]

const AGG_OPTIONS: { key: PivotAgg; label: string }[] = [
  { key: 'sum', label: '求和' },
  { key: 'avg', label: '均值' },
  { key: 'count', label: '计数' },
  { key: 'max', label: '最大值' },
  { key: 'min', label: '最小值' },
]

export function toSmartNumber(v: unknown): number | null {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null
  if (typeof v !== 'string') return null
  const cleaned = v.replace(/\*\*|__|`/g, '').replace(/\u2212/g, '-').trim()
  if (!cleaned || LEADING_ZERO_RE.test(cleaned)) return null
  const noUnit = cleaned.replace(UNIT_SUFFIX_RE, '').trim()
  const signMatch = noUnit.match(/^([-+]?)\s*[$¥€]?\s*(.*)$/)
  if (!signMatch) return null
  const body = `${signMatch[1]}${signMatch[2].replace(/,/g, '').trim()}`
  if (!/^[-+]?\d+(\.\d+)?$/.test(body) || LEADING_ZERO_RE.test(body)) return null
  const n = Number(body)
  return Number.isFinite(n) ? n : null
}

export function analyzeSmartColumns(columns: string[], rows: unknown[][], masked?: string[]) {
  const hidden = new Set(masked ?? [])
  const metricIndices: number[] = []
  const dimIndices: number[] = []
  let timeIndex = -1

  columns.forEach((col, j) => {
    if (hidden.has(col) || SYNTHETIC_INDEX_COL_RE.test(col.trim())) return
    if (timeIndex < 0 && TIME_COL_RE.test(col)) timeIndex = j
    const nonNull = rows.filter((r) => !isMissingCell(r[j]))
    const isMetric = !CODE_COL_RE.test(col)
      && nonNull.length > 0
      && nonNull.every((r) => toSmartNumber(r[j]) != null)
    if (isMetric) metricIndices.push(j)
    else dimIndices.push(j)
  })

  // 若所有有效列都是数值列（例如年份 + 销售额），将首列或时间列回退为维度列
  if (!dimIndices.length && columns.length >= 2) {
    const firstValid = columns.findIndex((c) => !hidden.has(c) && !SYNTHETIC_INDEX_COL_RE.test(c.trim()))
    const fallbackDim = timeIndex >= 0 ? timeIndex : firstValid >= 0 ? firstValid : 0
    dimIndices.push(fallbackDim)
    const idx = metricIndices.indexOf(fallbackDim)
    if (idx >= 0 && metricIndices.length > 1) metricIndices.splice(idx, 1)
  }

  return {
    metricIndices,
    dimIndices,
    timeIndex,
    canChart: rows.length >= 2 && metricIndices.length >= 1,
    hasDateTrend: rows.length >= 2 && timeIndex >= 0 && metricIndices.length >= 1,
  }
}

export function defaultSmartChartMode(
  meta: { canChart: boolean; hasDateTrend: boolean },
  rowCount: number,
  autoExpand = true,
): SmartChartMode {
  if (!autoExpand || !meta.canChart || rowCount < 3) return 'table'
  return meta.hasDateTrend ? 'line' : 'bar'
}

function niceTicks(min: number, max: number, count = 4): number[] {
  const lo = Math.min(0, min)
  const hi = Math.max(0, max)
  if (hi === lo) return [lo, lo + 1]
  const span = hi - lo
  const rough = span / Math.max(1, count)
  const mag = 10 ** Math.floor(Math.log10(Math.abs(rough) || 1))
  const norm = rough / mag
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * mag
  const start = Math.floor(lo / step) * step
  const end = Math.ceil(hi / step) * step
  const out: number[] = []
  for (let v = start; v <= end + step * 0.001 && out.length < 8; v += step) {
    out.push(Math.abs(v) < 1e-9 ? 0 : Number(v.toPrecision(10)))
  }
  return out.length >= 2 ? out : [lo, hi]
}

function fmtCompact(n: number): string {
  const abs = Math.abs(n)
  if (abs >= 1e8) return `${(n / 1e8).toFixed(abs >= 1e9 ? 1 : 2).replace(/\.0+$/, '')}亿`
  if (abs >= 1e4) return `${(n / 1e4).toFixed(abs >= 1e5 ? 1 : 2).replace(/\.0+$/, '')}万`
  if (Number.isInteger(n)) return formatNumber(n)
  return formatNumber(Number(n.toFixed(2)))
}

function fileSafeName(s: string): string {
  return s.replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 40) || '图表'
}

/** 将 SVG 中的 CSS 变量替换为当前主题真实计算色值，保证导出的 SVG 与 PNG 在外部独立查看时配色一致 */
function serializeStandaloneSvg(svgEl: SVGSVGElement): { xml: string; width: number; height: number } {
  const clone = svgEl.cloneNode(true) as SVGSVGElement
  const vb = svgEl.viewBox.baseVal
  const width = vb?.width || svgEl.clientWidth || 640
  const height = vb?.height || svgEl.clientHeight || 260
  clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg')
  clone.setAttribute('width', String(width))
  clone.setAttribute('height', String(height))

  const rootStyle = getComputedStyle(document.documentElement)
  const resolveVar = (name: string, fallback = '#64748b') => {
    const val = rootStyle.getPropertyValue(name).trim()
    return val || fallback
  }

  const bgRect = document.createElementNS('http://www.w3.org/2000/svg', 'rect')
  bgRect.setAttribute('x', '0')
  bgRect.setAttribute('y', '0')
  bgRect.setAttribute('width', String(width))
  bgRect.setAttribute('height', String(height))
  bgRect.setAttribute('rx', '8')
  bgRect.setAttribute('fill', resolveVar('--bg-panel', '#ffffff'))
  clone.insertBefore(bgRect, clone.firstChild)

  const raw = new XMLSerializer().serializeToString(clone)
  const xml = raw.replace(/var\(\s*(--[a-zA-Z0-9-]+)(?:\s*,\s*([^)]+))?\s*\)/g, (_, token: string, fb?: string) =>
    resolveVar(token, fb?.trim() || '#64748b'),
  )
  return { xml, width, height }
}

function triggerDownload(name: string, blob: Blob) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function aggregateCells(nums: number[], countAll: number, agg: PivotAgg): number | null {
  if (agg === 'count') return countAll
  if (!nums.length) return null
  if (agg === 'sum') return nums.reduce((a, b) => a + b, 0)
  if (agg === 'avg') return nums.reduce((a, b) => a + b, 0) / nums.length
  if (agg === 'max') return Math.max(...nums)
  return Math.min(...nums)
}

export function SmartChart({
  columns,
  rows,
  masked,
  title,
  dense = false,
  mode,
  onModeChange,
  onDrillDown,
  renderTable,
  showModeBar = false,
  borderless = false,
}: SmartChartProps) {
  const hidden = useMemo(() => new Set(masked ?? []), [masked])
  const meta = useMemo(() => analyzeSmartColumns(columns, rows, masked), [columns, rows, masked])
  const selectableIndices = useMemo(
    () => columns.map((_, i) => i).filter((i) => !hidden.has(columns[i]) && !SYNTHETIC_INDEX_COL_RE.test((columns[i] ?? '').trim())),
    [columns, hidden],
  )

  const defaultDim = useMemo(() => {
    if ((mode === 'line' || mode === 'combo') && meta.timeIndex >= 0) return meta.timeIndex
    return meta.dimIndices[0] ?? selectableIndices[0] ?? 0
  }, [mode, meta.timeIndex, meta.dimIndices, selectableIndices])

  const [dimCol, setDimCol] = useState<number>(defaultDim)
  const [valCol, setValCol] = useState<number>(() => meta.metricIndices[0] ?? selectableIndices[1] ?? Math.min(1, columns.length - 1))
  const [val2Col, setVal2Col] = useState<number>(() => meta.metricIndices[1] ?? -1)
  const [pivotRowCol, setPivotRowCol] = useState<number>(() => meta.dimIndices[0] ?? selectableIndices[0] ?? 0)
  const [pivotColCol, setPivotColCol] = useState<number>(() => meta.dimIndices[1] ?? -1)
  const [pivotAgg, setPivotAgg] = useState<PivotAgg>('sum')
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)

  useEffect(() => {
    const valid = new Set(selectableIndices)
    if (dimCol >= columns.length || !valid.has(dimCol)) setDimCol(defaultDim)
    if (valCol >= columns.length || !valid.has(valCol)) setValCol(meta.metricIndices[0] ?? selectableIndices[0] ?? 0)
    if (val2Col >= columns.length) setVal2Col(meta.metricIndices[1] ?? -1)
    if (pivotRowCol >= columns.length || !valid.has(pivotRowCol)) setPivotRowCol(meta.dimIndices[0] ?? selectableIndices[0] ?? 0)
    if (pivotColCol >= columns.length) setPivotColCol(meta.dimIndices[1] ?? -1)
  }, [columns.length, selectableIndices, defaultDim, meta.metricIndices, meta.dimIndices, dimCol, valCol, val2Col, pivotRowCol, pivotColCol])

  // 切换到折线或双轴且存在时间列时优先对齐时间列
  useEffect(() => {
    if ((mode === 'line' || mode === 'combo') && meta.timeIndex >= 0) {
      setDimCol(meta.timeIndex)
    }
  }, [mode, meta.timeIndex])

  const wrapRef = useRef<HTMLDivElement>(null)
  const svgRef = useRef<SVGSVGElement>(null)
  const [width, setWidth] = useState(560)

  useEffect(() => {
    const el = wrapRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const sync = () => {
      const w = el.clientWidth
      if (w > 120) setWidth(w)
    }
    sync()
    const ro = new ResizeObserver(sync)
    ro.observe(el)
    return () => ro.disconnect()
  }, [mode])

  // 按所选维度聚合行数据（最多展示前 24 个分类项，避免图形拥挤；日期序列按时间升序排列）
  const seriesData = useMemo(() => {
    const buckets = new Map<string, { label: string; y1: number; y2: number; count: number; hasY2: boolean }>()
    for (const r of rows) {
      const rawCell = r[dimCol]
      const rawLabel = hidden.has(columns[dimCol])
        ? '已遮罩'
        : rawCell == null || rawCell === ''
          ? '（空）'
          : String(rawCell).replace(/\*\*|__|`/g, '').trim()
      const v1 = toSmartNumber(r[valCol])
      if (v1 == null) continue
      const v2 = val2Col >= 0 && val2Col < columns.length ? toSmartNumber(r[val2Col]) : null
      const cur = buckets.get(rawLabel) ?? { label: rawLabel, y1: 0, y2: 0, count: 0, hasY2: false }
      cur.y1 += v1
      if (v2 != null) {
        cur.y2 += v2
        cur.hasY2 = true
      }
      cur.count += 1
      buckets.set(rawLabel, cur)
    }
    const items = [...buckets.values()].slice(0, 24)
    if (mode !== 'pie' && items.length >= 2 && items.every((x) => parseIsoDateSortKey(x.label) != null)) {
      items.sort((a, b) => (parseIsoDateSortKey(a.label) ?? '').localeCompare(parseIsoDateSortKey(b.label) ?? ''))
    }
    const sumY1 = items.reduce((acc, x) => acc + Math.max(0, x.y1), 0) || 1
    let running = 0
    return items.map((item) => {
      running += Math.max(0, item.y1)
      return {
        ...item,
        cumPct: Number(((running / sumY1) * 100).toFixed(1)),
      }
    })
  }, [rows, columns, hidden, dimCol, valCol, val2Col, mode])

  const exportSvg = () => {
    if (!svgRef.current) return
    const { xml } = serializeStandaloneSvg(svgRef.current)
    triggerDownload(`${fileSafeName(title ?? '数据图表')}.svg`, new Blob([xml], { type: 'image/svg+xml;charset=utf-8' }))
  }

  const exportPng = () => {
    if (!svgRef.current) return
    const { xml, width: w, height: h } = serializeStandaloneSvg(svgRef.current)
    const svgBlob = new Blob([xml], { type: 'image/svg+xml;charset=utf-8' })
    const url = URL.createObjectURL(svgBlob)
    const img = new Image()
    img.onload = () => {
      const scale = 2
      const canvas = document.createElement('canvas')
      canvas.width = Math.round(w * scale)
      canvas.height = Math.round(h * scale)
      const ctx = canvas.getContext('2d')
      if (ctx) {
        ctx.scale(scale, scale)
        ctx.drawImage(img, 0, 0, w, h)
        canvas.toBlob((png) => {
          if (png) triggerDownload(`${fileSafeName(title ?? '数据图表')}.png`, png)
        }, 'image/png')
      }
      URL.revokeObjectURL(url)
    }
    img.onerror = () => URL.revokeObjectURL(url)
    img.src = url
  }

  if (mode === 'table' && renderTable) {
    return <>{renderTable()}</>
  }

  const dimName = columns[dimCol] ?? '维度'
  const valName = columns[valCol] ?? '数值'
  const useSecondaryCol = mode === 'combo' && val2Col >= 0 && val2Col !== valCol && seriesData.some((d) => d.hasY2)
  const val2Name = useSecondaryCol ? (columns[val2Col] ?? '右轴指标') : '累计占比（%）'

  const chartHeight = dense ? 200 : 244

  return (
    <div
      ref={wrapRef}
      className={clsx('min-w-0 overflow-hidden bg-panel', !borderless && 'rounded border')}
      data-smart-chart={mode}
    >
      {/* 顶部维度 / 度量控制与图片导出栏 */}
      <div className="flex flex-wrap items-center gap-1.5 border-b bg-elev px-2 py-1.5 text-2xs">
        {showModeBar && onModeChange && (
          <div className="mr-1 inline-flex items-center rounded border bg-panel p-0.5" role="group" aria-label="视图切换">
            {SMART_CHART_MODES.map(({ key, short, label, Icon }) => (
              <button
                key={key}
                type="button"
                aria-pressed={mode === key}
                title={label}
                onClick={() => onModeChange(key)}
                className={clsx(
                  'inline-flex items-center gap-1 rounded px-1.5 py-0.5 transition-colors',
                  mode === key ? 'bg-accent-soft font-medium text-[var(--accent)]' : 'text-dim hover:text-fg',
                )}
              >
                <Icon size={10} aria-hidden />
                <span>{short}</span>
              </button>
            ))}
          </div>
        )}

        {mode === 'pivot' ? (
          <>
            <label className="inline-flex items-center gap-1 text-dim">
              <span>行维度</span>
              <select
                className="field !h-6 max-w-[120px] !w-auto !py-0 !px-1.5 text-2xs"
                value={pivotRowCol}
                onChange={(e) => setPivotRowCol(Number(e.target.value))}
                aria-label="透视行维度"
              >
                {selectableIndices.map((i) => <option key={columns[i]} value={i}>{columns[i]}</option>)}
              </select>
            </label>
            <label className="inline-flex items-center gap-1 text-dim">
              <span>列维度</span>
              <select
                className="field !h-6 max-w-[120px] !w-auto !py-0 !px-1.5 text-2xs"
                value={pivotColCol}
                onChange={(e) => setPivotColCol(Number(e.target.value))}
                aria-label="透视列维度"
              >
                <option value={-1}>无（仅按行汇总）</option>
                {selectableIndices.filter((i) => i !== pivotRowCol).map((i) => (
                  <option key={columns[i]} value={i}>{columns[i]}</option>
                ))}
              </select>
            </label>
            <label className="inline-flex items-center gap-1 text-dim">
              <span>指标</span>
              <select
                className="field !h-6 max-w-[120px] !w-auto !py-0 !px-1.5 text-2xs"
                value={valCol}
                onChange={(e) => setValCol(Number(e.target.value))}
                aria-label="透视指标列"
              >
                {selectableIndices.map((i) => <option key={columns[i]} value={i}>{columns[i]}</option>)}
              </select>
            </label>
            <label className="inline-flex items-center gap-1 text-dim">
              <span>汇总</span>
              <select
                className="field !h-6 max-w-[96px] !w-auto !py-0 !px-1.5 text-2xs"
                value={pivotAgg}
                onChange={(e) => setPivotAgg(e.target.value as PivotAgg)}
                aria-label="透视汇总方式"
              >
                {AGG_OPTIONS.map((a) => <option key={a.key} value={a.key}>{a.label}</option>)}
              </select>
            </label>
          </>
        ) : (
          <>
            <label className="inline-flex items-center gap-1 text-dim">
              <span>维度</span>
              <select
                className="field !h-6 max-w-[120px] !w-auto !py-0 !px-1.5 text-2xs"
                value={dimCol}
                onChange={(e) => setDimCol(Number(e.target.value))}
                aria-label="图表维度列"
              >
                {selectableIndices.map((i) => <option key={columns[i]} value={i}>{columns[i]}</option>)}
              </select>
            </label>
            <label className="inline-flex items-center gap-1 text-dim">
              <span>{mode === 'combo' ? '左轴（柱）' : '指标'}</span>
              <select
                className="field !h-6 max-w-[120px] !w-auto !py-0 !px-1.5 text-2xs"
                value={valCol}
                onChange={(e) => setValCol(Number(e.target.value))}
                aria-label="图表主指标列"
              >
                {(meta.metricIndices.length ? meta.metricIndices : selectableIndices).map((i) => (
                  <option key={columns[i]} value={i}>{columns[i]}</option>
                ))}
              </select>
            </label>
            {mode === 'combo' && (
              <label className="inline-flex items-center gap-1 text-dim">
                <span>右轴（线）</span>
                <select
                  className="field !h-6 max-w-[120px] !w-auto !py-0 !px-1.5 text-2xs"
                  value={val2Col}
                  onChange={(e) => setVal2Col(Number(e.target.value))}
                  aria-label="图表右轴指标列"
                >
                  <option value={-1}>累计占比（%）</option>
                  {meta.metricIndices.filter((i) => i !== valCol).map((i) => (
                    <option key={columns[i]} value={i}>{columns[i]}</option>
                  ))}
                </select>
              </label>
            )}
          </>
        )}

        <span className="flex-1" />
        {onDrillDown && mode !== 'table' && (
          <span className="hidden text-faint sm:inline">点击图形项可下钻追问</span>
        )}
        {mode !== 'pivot' && mode !== 'table' && seriesData.length > 0 && (
          <div className="inline-flex items-center gap-1">
            <button
              type="button"
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-dim transition-colors hover:bg-hover hover:text-fg"
              title="下载高清 SVG 矢量图"
              onClick={exportSvg}
              data-chart-export="svg"
            >
              <Download size={10} aria-hidden /> SVG
            </button>
            <button
              type="button"
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-dim transition-colors hover:bg-hover hover:text-fg"
              title="下载高清 PNG 图片卡片"
              onClick={exportPng}
              data-chart-export="png"
            >
              <ImageDown size={10} aria-hidden /> PNG
            </button>
          </div>
        )}
      </div>

      {/* 主体区 */}
      {mode === 'pivot' ? (
        <PivotTableView
          columns={columns}
          rows={rows}
          rowCol={pivotRowCol}
          colCol={pivotColCol}
          valCol={valCol}
          agg={pivotAgg}
          dense={dense}
          onDrillDown={onDrillDown}
        />
      ) : !seriesData.length ? (
        <div className="px-3 py-6 text-center text-xs text-faint">所选列暂无可绘制的数值数据</div>
      ) : mode === 'pie' ? (
        <DonutChartSvg
          svgRef={svgRef}
          width={width}
          height={chartHeight}
          data={seriesData}
          dimName={dimName}
          valName={valName}
          hoverIdx={hoverIdx}
          onHover={setHoverIdx}
          onDrillDown={onDrillDown}
        />
      ) : (
        <CartesianChartSvg
          svgRef={svgRef}
          width={width}
          height={chartHeight}
          mode={mode === 'combo' ? 'combo' : mode === 'line' ? 'line' : 'bar'}
          data={seriesData}
          dimName={dimName}
          valName={valName}
          val2Name={val2Name}
          useSecondaryCol={useSecondaryCol}
          hoverIdx={hoverIdx}
          onHover={setHoverIdx}
          onDrillDown={onDrillDown}
        />
      )}
    </div>
  )
}

const ISO_DATE_RE = /^(\d{4})([-/])(\d{2})\2(\d{2})$/
const ISO_DATETIME_RE = /^(\d{4})([-/])(\d{2})\2(\d{2})[T ](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?$/

function compactXAxisLabels(labels: string[], slotW: number): string[] {
  if (labels.length === 0) return []
  const dateMatches = labels.map((s) => ISO_DATE_RE.exec(s.trim()))
  if (dateMatches.every((m): m is RegExpExecArray => m !== null)) {
    const sameYear = new Set(dateMatches.map((m) => m[1])).size === 1
    return dateMatches.map((m) => (sameYear ? `${m[3]}${m[2]}${m[4]}` : `${m[1].slice(2)}${m[2]}${m[3]}${m[2]}${m[4]}`))
  }
  const dtMatches = labels.map((s) => ISO_DATETIME_RE.exec(s.trim()))
  if (dtMatches.every((m): m is RegExpExecArray => m !== null)) {
    const sameDay = new Set(dtMatches.map((m) => `${m[1]}-${m[3]}-${m[4]}`)).size === 1
    if (sameDay) return dtMatches.map((m) => m[5])
    const sameYear = new Set(dtMatches.map((m) => m[1])).size === 1
    const allMidnight = dtMatches.every((m) => m[5] === '00:00')
    if (sameYear && (allMidnight || slotW < 64)) return dtMatches.map((m) => `${m[3]}${m[2]}${m[4]}`)
    if (sameYear) return dtMatches.map((m) => `${m[3]}${m[2]}${m[4]} ${m[5]}`)
  }
  return labels.map((s) => (s.length > 9 ? `${s.slice(0, 8)}…` : s))
}

function CartesianChartSvg({
  svgRef,
  width,
  height,
  mode,
  data,
  dimName,
  valName,
  val2Name,
  useSecondaryCol,
  hoverIdx,
  onHover,
  onDrillDown,
}: {
  svgRef: React.RefObject<SVGSVGElement | null>
  width: number
  height: number
  mode: 'bar' | 'line' | 'combo'
  data: { label: string; y1: number; y2: number; cumPct: number }[]
  dimName: string
  valName: string
  val2Name: string
  useSecondaryCol: boolean
  hoverIdx: number | null
  onHover: (idx: number | null) => void
  onDrillDown?: (label: string, colName: string) => void
}) {
  const padL = 54
  const padR = mode === 'combo' ? 50 : 18
  const padT = 22
  const padB = 34
  const plotW = Math.max(100, width - padL - padR)
  const plotH = Math.max(80, height - padT - padB)

  const y1Vals = data.map((d) => d.y1)
  const y1Ticks = niceTicks(Math.min(0, ...y1Vals), Math.max(0, ...y1Vals), 4)
  const y1Min = y1Ticks[0]
  const y1Max = y1Ticks[y1Ticks.length - 1]
  const y1At = (v: number) => padT + (1 - (v - y1Min) / (y1Max - y1Min || 1)) * plotH
  const zeroY = y1At(0)

  const y2Vals = data.map((d) => (useSecondaryCol ? d.y2 : d.cumPct))
  const y2Ticks = mode === 'combo'
    ? (useSecondaryCol ? niceTicks(Math.min(0, ...y2Vals), Math.max(0, ...y2Vals), 4) : [0, 25, 50, 75, 100])
    : []
  const y2Min = y2Ticks[0] ?? 0
  const y2Max = y2Ticks[y2Ticks.length - 1] ?? 100
  const y2At = (v: number) => padT + (1 - (v - y2Min) / (y2Max - y2Min || 1)) * plotH

  const n = data.length
  const slotW = plotW / Math.max(1, n)
  const xCenter = (i: number) => padL + slotW * (i + 0.5)
  const barW = Math.max(6, Math.min(34, slotW * 0.58))
  const axisLabels = useMemo(() => compactXAxisLabels(data.map((d) => d.label), slotW), [data, slotW])
  const maxAxisLen = axisLabels.reduce((m, s) => Math.max(m, s.length), 0)
  const minSlotPx = maxAxisLen <= 5 ? 46 : 68
  const labelStride = Math.max(1, Math.ceil(n / Math.max(3, Math.floor(plotW / minSlotPx))))

  const linePoints = (mode === 'line' || mode === 'combo')
    ? data.map((d, i) => `${xCenter(i).toFixed(1)},${(mode === 'combo' ? y2At(useSecondaryCol ? d.y2 : d.cumPct) : y1At(d.y1)).toFixed(1)}`).join(' ')
    : ''

  const areaPath = mode === 'line' && data.length >= 2
    ? `M ${xCenter(0).toFixed(1)},${zeroY.toFixed(1)} L ${data.map((d, i) => `${xCenter(i).toFixed(1)},${y1At(d.y1).toFixed(1)}`).join(' L ')} L ${xCenter(n - 1).toFixed(1)},${zeroY.toFixed(1)} Z`
    : ''

  const hovered = hoverIdx != null && data[hoverIdx] ? data[hoverIdx] : null

  return (
    <div className="relative px-2 py-1.5" onMouseLeave={() => onHover(null)}>
      {mode === 'combo' && (
        <div className="mb-1 flex flex-wrap items-center gap-3 px-1 text-2xs text-dim">
          <span className="inline-flex items-center gap-1">
            <span className="inline-block h-2 w-2.5 rounded-xs" style={{ background: 'var(--viz-1)' }} />
            {valName}
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="inline-block h-0.5 w-3 rounded" style={{ background: 'var(--viz-2)' }} />
            {val2Name}
          </span>
        </div>
      )}
      <svg
        ref={svgRef}
        viewBox={`0 0 ${width} ${height}`}
        className="block w-full select-none"
        role="img"
        aria-label={`${dimName} 与 ${valName} 图表`}
      >
        {/* 网格线与左轴刻度 */}
        {y1Ticks.map((t) => {
          const y = y1At(t)
          return (
            <g key={`y1-${t}`}>
              <line
                x1={padL}
                x2={width - padR}
                y1={y}
                y2={y}
                style={{ stroke: t === 0 ? 'var(--border-strong)' : 'var(--hairline)' }}
                strokeDasharray={t === 0 ? undefined : '2 3'}
              />
              <text
                x={padL - 6}
                y={y + 3.5}
                textAnchor="end"
                style={{ fill: 'var(--text-faint)', fontSize: 10 }}
              >
                {fmtCompact(t)}
              </text>
            </g>
          )
        })}

        {/* 右轴刻度（双轴模式） */}
        {mode === 'combo' && y2Ticks.map((t) => {
          const y = y2At(t)
          return (
            <text
              key={`y2-${t}`}
              x={width - padR + 6}
              y={y + 3.5}
              textAnchor="start"
              style={{ fill: 'var(--viz-2)', fontSize: 10 }}
            >
              {useSecondaryCol ? fmtCompact(t) : `${t}%`}
            </text>
          )
        })}

        {/* 悬停引导线 */}
        {hoverIdx != null && data[hoverIdx] && (
          <rect
            x={padL + slotW * hoverIdx}
            y={padT}
            width={slotW}
            height={plotH}
            style={{ fill: 'var(--bg-hover)', opacity: 0.55 }}
          />
        )}

        {/* 折线面积渐变垫底 */}
        {areaPath && (
          <path d={areaPath} style={{ fill: 'var(--viz-1)', fillOpacity: 0.1 }} />
        )}

        {/* 柱状（bar 或 combo） */}
        {(mode === 'bar' || mode === 'combo') && data.map((d, i) => {
          const yVal = y1At(d.y1)
          const top = Math.min(yVal, zeroY)
          const h = Math.max(2, Math.abs(zeroY - yVal))
          const active = hoverIdx === i
          return (
            <rect
              key={`bar-${d.label}-${i}`}
              x={xCenter(i) - barW / 2}
              y={top}
              width={barW}
              height={h}
              rx={3}
              className={clsx(onDrillDown && 'cursor-pointer')}
              style={{
                fill: 'var(--viz-1)',
                fillOpacity: active ? 1 : 0.85,
                transition: 'fill-opacity 120ms',
              }}
              onMouseEnter={() => onHover(i)}
              onClick={() => onDrillDown?.(d.label, dimName)}
              data-chart-bar={d.label}
            />
          )
        })}

        {/* 折线（line 或 combo） */}
        {linePoints && (
          <polyline
            points={linePoints}
            fill="none"
            strokeWidth={2}
            strokeLinejoin="round"
            strokeLinecap="round"
            style={{ stroke: mode === 'combo' ? 'var(--viz-2)' : 'var(--viz-1)' }}
          />
        )}

        {(mode === 'line' || mode === 'combo') && data.map((d, i) => {
          const cy = mode === 'combo' ? y2At(useSecondaryCol ? d.y2 : d.cumPct) : y1At(d.y1)
          const active = hoverIdx === i
          return (
            <circle
              key={`pt-${d.label}-${i}`}
              cx={xCenter(i)}
              cy={cy}
              r={active ? 4.5 : 3}
              strokeWidth={1.5}
              className={clsx(onDrillDown && 'cursor-pointer')}
              style={{
                fill: active ? (mode === 'combo' ? 'var(--viz-2)' : 'var(--viz-1)') : 'var(--bg-panel)',
                stroke: mode === 'combo' ? 'var(--viz-2)' : 'var(--viz-1)',
              }}
              onMouseEnter={() => onHover(i)}
              onClick={() => onDrillDown?.(d.label, dimName)}
            />
          )
        })}

        {/* 透明热区覆盖整列方便悬停与点击 */}
        {data.map((d, i) => (
          <rect
            key={`hit-${d.label}-${i}`}
            x={padL + slotW * i}
            y={padT}
            width={slotW}
            height={plotH}
            fill="transparent"
            className={clsx(onDrillDown && 'cursor-pointer')}
            onMouseEnter={() => onHover(i)}
            onClick={() => onDrillDown?.(d.label, dimName)}
          />
        ))}

        {/* X 轴标签 */}
        {data.map((d, i) => {
          if (i % labelStride !== 0 && i !== n - 1) return null
          return (
            <text
              key={`x-${d.label}-${i}`}
              x={xCenter(i)}
              y={height - 10}
              textAnchor="middle"
              style={{ fill: 'var(--text-dim)', fontSize: 10 }}
            >
              {axisLabels[i]}
            </text>
          )
        })}
      </svg>

      {/* 悬停浮层 */}
      {hovered && hoverIdx != null && (
        <div
          className="pointer-events-none absolute top-2 z-10 max-w-[220px] rounded-md border bg-panel px-2.5 py-1.5 text-2xs shadow-elev-2"
          style={{
            left: xCenter(hoverIdx) > width * 0.62 ? undefined : Math.min(width - 180, Math.max(8, xCenter(hoverIdx) + 10)),
            right: xCenter(hoverIdx) > width * 0.62 ? Math.max(8, width - xCenter(hoverIdx) + 10) : undefined,
          }}
        >
          <div className="truncate font-medium text-fg">{hovered.label}</div>
          <div className="tnum mt-0.5 flex items-center justify-between gap-3 text-dim">
            <span>{valName}</span>
            <span className="font-semibold text-fg">{formatNumber(Number(hovered.y1.toFixed(4)))}</span>
          </div>
          {mode === 'combo' && (
            <div className="tnum flex items-center justify-between gap-3 text-dim">
              <span>{val2Name}</span>
              <span className="font-semibold text-fg">
                {useSecondaryCol ? formatNumber(Number(hovered.y2.toFixed(4))) : `${hovered.cumPct}%`}
              </span>
            </div>
          )}
          {onDrillDown && <div className="mt-0.5 text-faint">点击下钻追问明细</div>}
        </div>
      )}
    </div>
  )
}

function DonutChartSvg({
  svgRef,
  width,
  height,
  data,
  dimName,
  valName,
  hoverIdx,
  onHover,
  onDrillDown,
}: {
  svgRef: React.RefObject<SVGSVGElement | null>
  width: number
  height: number
  data: { label: string; y1: number }[]
  dimName: string
  valName: string
  hoverIdx: number | null
  onHover: (idx: number | null) => void
  onDrillDown?: (label: string, colName: string) => void
}) {
  const positive = useMemo(() => {
    const pos = data.filter((d) => d.y1 > 0).sort((a, b) => b.y1 - a.y1)
    if (pos.length <= 6) return pos
    const head = pos.slice(0, 5)
    const rest = pos.slice(5).reduce((acc, x) => acc + x.y1, 0)
    return [...head, { label: '其他合计', y1: rest }]
  }, [data])

  const total = positive.reduce((a, b) => a + b.y1, 0)
  if (total <= 0) {
    return <div className="px-3 py-6 text-center text-xs text-faint">占比视图需要大于零的正数指标</div>
  }

  const compact = width < 420
  const cx = compact ? width / 2 : Math.min(130, width * 0.28)
  const cy = height / 2
  const outerR = Math.min(compact ? 68 : 78, height * 0.4)
  const innerR = outerR * 0.6

  let accAngle = -Math.PI / 2
  const slices = positive.map((d, i) => {
    const ratio = d.y1 / total
    const span = ratio * Math.PI * 2
    const start = accAngle
    const end = accAngle + span
    accAngle = end
    const color = PALETTE[i % PALETTE.length]

    // 单一分类占 100% 时用两个半圆拼合路径
    const arcPath = ratio >= 0.9999
      ? [
          `M ${cx} ${cy - outerR}`,
          `A ${outerR} ${outerR} 0 1 1 ${cx} ${cy + outerR}`,
          `A ${outerR} ${outerR} 0 1 1 ${cx} ${cy - outerR}`,
          `M ${cx} ${cy - innerR}`,
          `A ${innerR} ${innerR} 0 1 0 ${cx} ${cy + innerR}`,
          `A ${innerR} ${innerR} 0 1 0 ${cx} ${cy - innerR}`,
          'Z',
        ].join(' ')
      : (() => {
          const large = span > Math.PI ? 1 : 0
          const x1 = cx + outerR * Math.cos(start)
          const y1 = cy + outerR * Math.sin(start)
          const x2 = cx + outerR * Math.cos(end)
          const y2 = cy + outerR * Math.sin(end)
          const x3 = cx + innerR * Math.cos(end)
          const y3 = cy + innerR * Math.sin(end)
          const x4 = cx + innerR * Math.cos(start)
          const y4 = cy + innerR * Math.sin(start)
          return `M ${x1.toFixed(2)} ${y1.toFixed(2)} A ${outerR} ${outerR} 0 ${large} 1 ${x2.toFixed(2)} ${y2.toFixed(2)} L ${x3.toFixed(2)} ${y3.toFixed(2)} A ${innerR} ${innerR} 0 ${large} 0 ${x4.toFixed(2)} ${y4.toFixed(2)} Z`
        })()

    return { ...d, ratio, pct: (ratio * 100).toFixed(1), color, arcPath }
  })

  const focused = hoverIdx != null && slices[hoverIdx] ? slices[hoverIdx] : null

  return (
    <div className="relative px-2 py-1.5" onMouseLeave={() => onHover(null)}>
      <svg
        ref={svgRef}
        viewBox={`0 0 ${width} ${height}`}
        className="block w-full select-none"
        role="img"
        aria-label={`${dimName} 占比环形图`}
      >
        {slices.map((s, i) => {
          const active = hoverIdx === i
          const canDrill = !!onDrillDown && s.label !== '其他合计'
          return (
            <path
              key={`slice-${s.label}-${i}`}
              d={s.arcPath}
              fillRule="evenodd"
              className={clsx(canDrill && 'cursor-pointer')}
              style={{
                fill: s.color,
                fillOpacity: hoverIdx == null || active ? 0.92 : 0.42,
                stroke: 'var(--bg-panel)',
                strokeWidth: 1.5,
                transition: 'fill-opacity 120ms',
              }}
              onMouseEnter={() => onHover(i)}
              onClick={() => { if (canDrill) onDrillDown?.(s.label, dimName) }}
              data-chart-slice={s.label}
            />
          )
        })}

        {/* 环形中心指标读数 */}
        <text x={cx} y={cy - 5} textAnchor="middle" style={{ fill: 'var(--text-dim)', fontSize: 10 }}>
          {focused ? (focused.label.length > 7 ? `${focused.label.slice(0, 6)}…` : focused.label) : '合计'}
        </text>
        <text x={cx} y={cy + 11} textAnchor="middle" style={{ fill: 'var(--text)', fontSize: 12, fontWeight: 600 }}>
          {focused ? `${focused.pct}%` : fmtCompact(total)}
        </text>

        {/* 右侧内嵌 SVG 图例（同时也会进入 SVG / PNG 导出图卡） */}
        {!compact && slices.map((s, i) => {
          const lx = cx + outerR + 28
          const rowH = Math.min(24, (height - 24) / Math.max(1, slices.length))
          const ly = (height - slices.length * rowH) / 2 + i * rowH + rowH * 0.65
          const canDrill = !!onDrillDown && s.label !== '其他合计'
          const shortLabel = s.label.length > 12 ? `${s.label.slice(0, 11)}…` : s.label
          return (
            <g
              key={`leg-${s.label}-${i}`}
              className={clsx(canDrill && 'cursor-pointer')}
              onMouseEnter={() => onHover(i)}
              onClick={() => { if (canDrill) onDrillDown?.(s.label, dimName) }}
            >
              <rect x={lx} y={ly - 7} width={8} height={8} rx={2} style={{ fill: s.color }} />
              <text x={lx + 14} y={ly} style={{ fill: 'var(--text)', fontSize: 11 }}>{shortLabel}</text>
              <text x={width - 14} y={ly} textAnchor="end" style={{ fill: 'var(--text-dim)', fontSize: 10.5 }}>
                {fmtCompact(s.y1)} · {s.pct}%
              </text>
            </g>
          )
        })}
      </svg>

      {compact && (
        <div className="mt-1 grid grid-cols-2 gap-x-3 gap-y-1 border-t pt-1.5 text-2xs">
          {slices.map((s, i) => (
            <button
              key={`${s.label}-${i}`}
              type="button"
              className="flex min-w-0 items-center gap-1.5 rounded px-1 py-0.5 text-left hover:bg-hover"
              onMouseEnter={() => onHover(i)}
              onClick={() => { if (s.label !== '其他合计') onDrillDown?.(s.label, dimName) }}
            >
              <span className="h-2 w-2 shrink-0 rounded-xs" style={{ background: s.color }} />
              <span className="min-w-0 flex-1 truncate text-fg">{s.label}</span>
              <span className="tnum shrink-0 text-dim">{s.pct}%</span>
            </button>
          ))}
        </div>
      )}

      {valName && (
        <div className="px-1 pt-0.5 text-2xs text-faint">
          按「{dimName}」汇总「{valName}」，合计 {formatNumber(Number(total.toFixed(4)))}
        </div>
      )}
    </div>
  )
}

function PivotTableView({
  columns,
  rows,
  rowCol,
  colCol,
  valCol,
  agg,
  dense,
  onDrillDown,
}: {
  columns: string[]
  rows: unknown[][]
  rowCol: number
  colCol: number
  valCol: number
  agg: PivotAgg
  dense: boolean
  onDrillDown?: (label: string, colName: string) => void
}) {
  const pivot = useMemo(() => {
    const rowKeys: string[] = []
    const rowSet = new Set<string>()
    const colKeys: string[] = []
    const colSet = new Set<string>()
    const bucket = new Map<string, { nums: number[]; count: number }>()

    for (const r of rows) {
      const rk = r[rowCol] == null || r[rowCol] === '' ? '（空）' : String(r[rowCol])
      const ck = colCol >= 0 ? (r[colCol] == null || r[colCol] === '' ? '（空）' : String(r[colCol])) : '__ALL__'
      if (!rowSet.has(rk) && rowKeys.length < 60) {
        rowSet.add(rk)
        rowKeys.push(rk)
      }
      if (!rowSet.has(rk)) continue
      if (colCol >= 0 && !colSet.has(ck) && colKeys.length < 16) {
        colSet.add(ck)
        colKeys.push(ck)
      }
      if (colCol >= 0 && !colSet.has(ck)) continue
      const key = `${rk}\u0000${ck}`
      const cell = bucket.get(key) ?? { nums: [], count: 0 }
      cell.count += 1
      const num = toSmartNumber(r[valCol])
      if (num != null) cell.nums.push(num)
      bucket.set(key, cell)
    }

    const effectiveCols = colCol >= 0 ? colKeys : ['__ALL__']
    const matrix = rowKeys.map((rk) => {
      const rowNums: number[] = []
      let rowCount = 0
      const vals = effectiveCols.map((ck) => {
        const c = bucket.get(`${rk}\u0000${ck}`)
        if (c) {
          rowNums.push(...c.nums)
          rowCount += c.count
        }
        return c ? aggregateCells(c.nums, c.count, agg) : null
      })
      return { rk, vals, rowTotal: aggregateCells(rowNums, rowCount, agg) }
    })

    const colTotals = effectiveCols.map((ck) => {
      const nums: number[] = []
      let cnt = 0
      for (const rk of rowKeys) {
        const c = bucket.get(`${rk}\u0000${ck}`)
        if (c) {
          nums.push(...c.nums)
          cnt += c.count
        }
      }
      return aggregateCells(nums, cnt, agg)
    })

    const allNums: number[] = []
    let allCount = 0
    for (const c of bucket.values()) {
      allNums.push(...c.nums)
      allCount += c.count
    }

    return {
      rowKeys,
      colKeys: effectiveCols,
      matrix,
      colTotals,
      grandTotal: aggregateCells(allNums, allCount, agg),
    }
  }, [rows, rowCol, colCol, valCol, agg])

  const rowDimName = columns[rowCol] ?? '行维度'
  const valColName = columns[valCol] ?? '数值'
  const fmtCell = (v: number | null) =>
    v == null ? '—' : Number.isInteger(v) ? formatNumber(v) : formatNumber(Number(v.toFixed(2)))

  return (
    <div className="overflow-x-auto max-h-72 overflow-y-auto" data-smart-pivot="">
      <table className={clsx('w-full border-collapse', dense ? 'text-[10px]' : 'text-2xs')}>
        <thead className="sticky top-0 z-[1]">
          <tr className="border-b bg-elev">
            <th className="px-2 py-1.5 text-left font-medium text-dim">{rowDimName}</th>
            {colCol >= 0 ? (
              pivot.colKeys.map((ck) => (
                <th key={ck} className="mono px-2 py-1.5 text-right font-medium text-dim">{ck}</th>
              ))
            ) : (
              <th className="mono px-2 py-1.5 text-right font-medium text-dim">{valColName}</th>
            )}
            {colCol >= 0 && <th className="px-2 py-1.5 text-right font-semibold text-fg">行小计</th>}
          </tr>
        </thead>
        <tbody>
          {pivot.matrix.map((row) => (
            <tr key={row.rk} className="border-b border-hairline hover:bg-hover">
              <td className="max-w-[160px] truncate px-2 py-1 font-medium text-fg">
                {onDrillDown ? (
                  <button
                    type="button"
                    className="max-w-full truncate text-left underline decoration-dotted underline-offset-2 hover:text-[var(--accent)]"
                    title={`追问「${row.rk}」的明细与原因`}
                    onClick={() => onDrillDown(row.rk, rowDimName)}
                  >
                    {row.rk}
                  </button>
                ) : row.rk}
              </td>
              {row.vals.map((v, j) => (
                <td key={j} className="mono tnum px-2 py-1 text-right text-dim">{fmtCell(v)}</td>
              ))}
              {colCol >= 0 && (
                <td className="mono tnum px-2 py-1 text-right font-medium text-fg">{fmtCell(row.rowTotal)}</td>
              )}
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr className="border-t bg-elev font-semibold">
            <td className="px-2 py-1 text-fg">总计</td>
            {pivot.colTotals.map((v, j) => (
              <td key={j} className="mono tnum px-2 py-1 text-right text-fg">{fmtCell(v)}</td>
            ))}
            {colCol >= 0 && (
              <td className="mono tnum px-2 py-1 text-right text-fg">{fmtCell(pivot.grandTotal)}</td>
            )}
          </tr>
        </tfoot>
      </table>
    </div>
  )
}
