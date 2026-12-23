import { useMemo, useState } from 'react'
import clsx from 'clsx'
import { AlertTriangle, CheckCircle2, Info, ShieldAlert, ShieldCheck, Table2 } from 'lucide-react'

// ---------------------------------------------------------------------------
// Semantic Badges (consistent across light & dark themes)
// ---------------------------------------------------------------------------

export function TrustBadge({ level, compact = false }: { level?: string | null; compact?: boolean }) {
  const l = String(level || 'unverified_observational')
  if (l === 'verified_trusted') {
    return (
      <span
        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-medium"
        style={{
          background: 'color-mix(in srgb, var(--ok) 14%, transparent)',
          color: 'var(--ok)',
        }}
        title="已通过独立核验"
      >
        <ShieldCheck size={11} aria-hidden />
        {compact ? '已核验' : '独立核验可信'}
      </span>
    )
  }
  if (l === 'blocked_calc_error' || l === 'blocked_insufficient_data') {
    return (
      <span
        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-medium"
        style={{
          background: 'color-mix(in srgb, var(--err) 14%, transparent)',
          color: 'var(--err)',
        }}
        title="存在已验证计算错误或关键数据缺失，已阻断归因"
      >
        <ShieldAlert size={11} aria-hidden />
        {l === 'blocked_calc_error' ? '计算错误阻断' : '数据不足阻断'}
      </span>
    )
  }
  return (
    <span
      className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-medium"
      style={{
        background: 'color-mix(in srgb, var(--warn) 14%, transparent)',
        color: 'var(--warn)',
      }}
      title="未配置独立复算规范，属于观测级参考结果"
    >
      <Info size={11} aria-hidden />
      {compact ? '观测级' : '未独立复算（观测级）'}
    </span>
  )
}

const GATE_MAP: Record<string, { label: string; tone: 'ok' | 'warn' | 'err' | 'muted' }> = {
  normal: { label: '正常', tone: 'ok' },
  recovered: { label: '已恢复', tone: 'ok' },
  warning: { label: '预警观察', tone: 'warn' },
  breached: { label: '触发异常', tone: 'err' },
  data_quality_blocked: { label: '质量阻断', tone: 'warn' },
  missing_data: { label: '数据缺失', tone: 'warn' },
  delayed_data: { label: '数据延迟', tone: 'warn' },
  insufficient_history: { label: '历史不足', tone: 'muted' },
  permission_revoked: { label: '权限不足', tone: 'err' },
  source_unavailable: { label: '数据源断连', tone: 'err' },
}

export function GateBadge({ status }: { status?: string | null }) {
  const m = GATE_MAP[String(status || 'normal')] ?? { label: String(status || '未知'), tone: 'muted' as const }
  const colorVar = m.tone === 'ok' ? 'var(--ok)' : m.tone === 'warn' ? 'var(--warn)' : m.tone === 'err' ? 'var(--err)' : 'var(--text-dim)'
  return (
    <span
      className="inline-flex shrink-0 items-center whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-medium"
      style={{
        background: m.tone === 'muted' ? 'var(--bg-hover)' : `color-mix(in srgb, ${colorVar} 14%, transparent)`,
        color: colorVar,
      }}
    >
      {m.label}
    </span>
  )
}

const SEV_MAP: Record<string, { label: string; color: string }> = {
  critical: { label: '严重', color: 'var(--err)' },
  high: { label: '高', color: 'var(--err)' },
  warning: { label: '中', color: 'var(--warn)' },
  info: { label: '低', color: 'var(--text-dim)' },
}

export function SeverityBadge({ severity }: { severity?: string | null }) {
  const m = SEV_MAP[String(severity || 'warning')] ?? SEV_MAP.warning
  return (
    <span
      className="inline-flex shrink-0 items-center whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-semibold"
      style={{ background: `color-mix(in srgb, ${m.color} 14%, transparent)`, color: m.color }}
    >
      {m.label}
    </span>
  )
}

const INC_STATE_MAP: Record<string, { label: string; color: string }> = {
  detected: { label: '首次发现', color: 'var(--err)' },
  ongoing: { label: '持续异常', color: 'var(--err)' },
  escalated: { label: '异常加剧', color: 'var(--err)' },
  pending_review: { label: '等待复核', color: 'var(--warn)' },
  confirmed: { label: '已确认', color: 'var(--accent)' },
  rejected: { label: '已驳回', color: 'var(--text-dim)' },
  recovered: { label: '指标已恢复', color: 'var(--ok)' },
  retracted: { label: '数据更正已撤销', color: 'var(--text-dim)' },
  reopened: { label: '已重开', color: 'var(--err)' },
  closed: { label: '已关闭', color: 'var(--text-faint)' },
}

export const resolutionLabels: Record<string, string> = {
  unverified: '待现场确认',
  confirmed: '已确认根因',
  rejected: '解释已驳回',
  inconclusive: '尚无结论',
}

export function IncidentStateBadge({ state }: { state?: string | null }) {
  const m = INC_STATE_MAP[String(state || 'detected')] ?? { label: String(state || ''), color: 'var(--text-dim)' }
  return (
    <span
      className="inline-flex shrink-0 items-center whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-medium"
      style={{ background: `color-mix(in srgb, ${m.color} 14%, transparent)`, color: m.color }}
    >
      {m.label}
    </span>
  )
}

const WATCH_STATE_MAP: Record<string, { label: string; color: string }> = {
  draft: { label: '草稿', color: 'var(--text-dim)' },
  shadow: { label: '静默观察', color: 'var(--accent)' },
  active: { label: '正式启用', color: 'var(--ok)' },
  paused: { label: '已暂停', color: 'var(--warn)' },
  archived: { label: '已归档', color: 'var(--text-faint)' },
}

export function WatchStateBadge({ state }: { state?: string | null }) {
  const m = WATCH_STATE_MAP[String(state || 'draft')] ?? WATCH_STATE_MAP.draft
  return (
    <span
      className="inline-flex shrink-0 items-center whitespace-nowrap rounded-md px-2 py-0.5 text-2xs font-medium"
      style={{ background: `color-mix(in srgb, ${m.color} 14%, transparent)`, color: m.color }}
    >
      {m.label}
    </span>
  )
}

// ---------------------------------------------------------------------------
// Responsive SVG Actual vs Baseline Trend Chart (with anomalies & quality blocks)
// ---------------------------------------------------------------------------

export interface TrendPoint {
  period: string
  value: number | null
  expected?: number | null
  gate_status?: string
  delta?: number | null
}

export function TrendComparisonChart({
  points,
  unit = '',
  height = 190,
  compact = false,
  title,
}: {
  points: TrendPoint[]
  unit?: string
  height?: number
  compact?: boolean
  title?: string
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)
  const [showTable, setShowTable] = useState(false)

  const { minVal, maxVal, validCount } = useMemo(() => {
    const nums: number[] = []
    for (const p of points) {
      if (p.value != null && Number.isFinite(p.value)) nums.push(p.value)
      if (p.expected != null && Number.isFinite(p.expected)) nums.push(p.expected)
    }
    if (!nums.length) return { minVal: 0, maxVal: 1, validCount: 0 }
    const lo = Math.min(...nums)
    const hi = Math.max(...nums)
    const pad = (hi - lo || Math.abs(hi) || 1) * 0.18
    return {
      minVal: lo - pad,
      maxVal: hi + pad,
      validCount: nums.length,
    }
  }, [points])

  if (!points.length || validCount === 0) {
    return (
      <div className="flex h-32 items-center justify-center rounded-lg border border-dashed text-xs text-faint">
        暂无足够趋势数据点
      </div>
    )
  }

  const W = 680
  const H = height
  const span = maxVal - minVal || 1
  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => minVal + t * span)
  const decimals = Math.max(0, Math.min(8, Math.ceil(-Math.log10(span / 4)) + 1))
  const labels = yTicks.map(v => Number(v.toFixed(decimals)).toString() + (unit === '%' ? '%' : ''))
  const padL = Math.max(compact ? 38 : 46, ...labels.map(l => l.length * 7 + 8))
  const padR = 28
  const padT = 14
  const padB = compact ? 22 : 28
  const innerW = W - padL - padR
  const innerH = H - padT - padB

  const xOf = (i: number) =>
    points.length === 1 ? padL + innerW / 2 : padL + (i / (points.length - 1)) * innerW
  const yOf = (v: number) => padT + ((maxVal - v) / span) * innerH

  const buildSegments = (getter: (p: TrendPoint) => number | null | undefined) => {
    const segs: string[] = []
    let cur: string[] = []
    points.forEach((p, idx) => {
      const v = getter(p)
      if (v != null && Number.isFinite(v)) {
        cur.push(`${xOf(idx).toFixed(1)},${yOf(v).toFixed(1)}`)
      } else if (cur.length) {
        segs.push(cur.join(' '))
        cur = []
      }
    })
    if (cur.length) segs.push(cur.join(' '))
    return segs
  }

  const actualSegs = buildSegments((p) => p.value)
  const expectedSegs = buildSegments((p) => p.expected)

  const xStep = Math.max(1, Math.ceil(points.length / (compact ? 4 : 7)))
  const hovered = hoverIdx != null ? points[hoverIdx] : null

  return (
    <div className="w-full">
      {!compact && (
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-2xs text-dim">
          <div className="flex flex-wrap items-center gap-3">
            {title && <span className="font-medium text-fg">{title}</span>}
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-0.5 w-4 rounded bg-[var(--accent)]" />
              实际值{unit ? `（${unit}）` : ''}
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-0 w-4 border-t-2 border-dashed border-[var(--text-faint)]" />
              对比基准
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2 w-2 rounded-full bg-[var(--err)]" />
              异常触发
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block h-2 w-2 rounded-full bg-[var(--warn)]" />
              质量阻断 / 缺失
            </span>
          </div>
          <button
            type="button"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs text-faint hover:bg-hover hover:text-fg"
            onClick={() => setShowTable((s) => !s)}
          >
            <Table2 size={12} />
            {showTable ? '查看曲线' : '查看数据表'}
          </button>
        </div>
      )}

      {showTable ? (
        <div className="max-h-56 overflow-auto rounded-lg border">
          <table className="w-full border-collapse text-left text-2xs tnum">
            <thead className="sticky top-0 bg-elev text-dim">
              <tr className="border-b">
                <th className="px-2.5 py-1.5 font-medium">统计期</th>
                <th className="px-2.5 py-1.5 font-medium">实际值</th>
                <th className="px-2.5 py-1.5 font-medium">对比基准</th>
                <th className="px-2.5 py-1.5 font-medium">判定状态</th>
              </tr>
            </thead>
            <tbody>
              {points.map((p) => (
                <tr key={p.period} className="border-b last:border-b-0">
                  <td className="px-2.5 py-1 mono">{p.period}</td>
                  <td className="px-2.5 py-1">{p.value != null ? `${p.value.toFixed(2)}${unit}` : '缺失'}</td>
                  <td className="px-2.5 py-1 text-dim">{p.expected != null ? `${p.expected.toFixed(2)}${unit}` : '—'}</td>
                  <td className="px-2.5 py-1"><GateBadge status={p.gate_status} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="relative">
          <svg
            viewBox={`0 0 ${W} ${H}`}
            className="w-full select-none overflow-visible"
            style={{ height }}
            role="img"
            aria-label={title || '指标实际值与对比基准趋势图'}
          >
            {/* Gridlines & Y axis */}
            {yTicks.map((v, i) => (
              <g key={i}>
                <line
                  x1={padL}
                  x2={W - padR}
                  y1={yOf(v)}
                  y2={yOf(v)}
                  stroke="var(--border)"
                  strokeWidth={1}
                  opacity={0.7}
                />
                <text
                  x={padL - 6}
                  y={yOf(v) + 3.5}
                  textAnchor="end"
                  fill="var(--text-faint)"
                  fontSize={compact ? 9.5 : 10.5}
                  className="tnum"
                >
                  {labels[i]}
                </text>
              </g>
            ))}

            {/* Anomaly / quality block vertical shading (clamped cleanly inside plot bounds) */}
            {points.map((p, idx) => {
              const bandW = points.length > 1 ? Math.max(6, innerW / points.length) : 20
              const x1 = Math.max(padL, xOf(idx) - bandW / 2)
              const x2 = Math.min(W - padR, xOf(idx) + bandW / 2)
              const w = Math.max(2, x2 - x1)
              if (p.gate_status === 'breached') {
                return (
                  <rect
                    key={`shade-${p.period}`}
                    x={x1}
                    y={padT}
                    width={w}
                    height={innerH}
                    fill="var(--err)"
                    opacity={0.1}
                  />
                )
              }
              if (
                p.gate_status === 'data_quality_blocked' ||
                p.gate_status === 'missing_data' ||
                p.gate_status === 'delayed_data'
              ) {
                return (
                  <rect
                    key={`qshade-${p.period}`}
                    x={x1}
                    y={padT}
                    width={w}
                    height={innerH}
                    fill="var(--warn)"
                    opacity={0.14}
                  />
                )
              }
              return null
            })}

            {/* Expected baseline dashed polyline */}
            {expectedSegs.map((seg, i) => (
              <polyline
                key={`exp-${i}`}
                points={seg}
                fill="none"
                stroke="var(--text-faint)"
                strokeWidth={1.6}
                strokeDasharray="4 4"
              />
            ))}

            {/* Actual curve */}
            {actualSegs.map((seg, i) => (
              <polyline
                key={`act-${i}`}
                points={seg}
                fill="none"
                stroke="var(--accent)"
                strokeWidth={compact ? 2 : 2.4}
                strokeLinejoin="round"
                strokeLinecap="round"
              />
            ))}

            {/* Points & semantic highlights */}
            {points.map((p, idx) => {
              const cx = xOf(idx)
              const isBreach = p.gate_status === 'breached'
              const isWarn = p.gate_status === 'warning'
              const isRec = p.gate_status === 'recovered'
              const isQuality =
                p.gate_status === 'data_quality_blocked' ||
                p.gate_status === 'missing_data' ||
                p.gate_status === 'delayed_data'
              const showDot =
                hoverIdx === idx || isBreach || isWarn || isRec || isQuality || points.length <= 20
              const cy = p.value != null ? yOf(p.value) : padT + innerH - 6
              const fill = isBreach
                ? 'var(--err)'
                : isQuality || isWarn
                  ? 'var(--warn)'
                  : isRec
                    ? 'var(--ok)'
                    : 'var(--accent)'

              return (
                <g key={p.period}>
                  {showDot && (
                    <circle
                      cx={cx}
                      cy={cy}
                      r={hoverIdx === idx ? 5.2 : isBreach || isQuality ? 4 : 2.8}
                      fill={fill}
                      stroke="var(--bg-panel)"
                      strokeWidth={1.6}
                    />
                  )}
                  {(idx % xStep === 0 || idx === points.length - 1) && (
                    <text
                      x={cx}
                      y={H - 5}
                      textAnchor="middle"
                      fill="var(--text-faint)"
                      fontSize={compact ? 9.5 : 10.5}
                      className="tnum"
                    >
                      {p.period.length === 10 ? p.period.slice(5) : p.period}
                    </text>
                  )}
                  <rect
                    x={Math.max(padL, cx - Math.max(8, innerW / Math.max(points.length, 1) / 2))}
                    y={padT}
                    width={Math.max(12, innerW / Math.max(points.length, 1))}
                    height={innerH}
                    fill="transparent"
                    tabIndex={0}
                    aria-label={`${p.period} 实际 ${p.value ?? '缺失'} 基准 ${p.expected ?? '无'} 状态 ${p.gate_status ?? ''}`}
                    onMouseEnter={() => setHoverIdx(idx)}
                    onFocus={() => setHoverIdx(idx)}
                    onMouseLeave={() => setHoverIdx(null)}
                    onBlur={() => setHoverIdx(null)}
                  />
                </g>
              )
            })}
          </svg>

          {hovered && (
            <div className="pointer-events-none absolute right-2 top-1 z-10 rounded-lg border bg-elev px-2.5 py-1.5 text-2xs shadow-elev-2 tnum">
              <div className="flex items-center gap-2 font-medium text-fg">
                <span className="mono">{hovered.period}</span>
                <GateBadge status={hovered.gate_status} />
              </div>
              <div className="mt-0.5 text-dim">
                实际：<b className="text-fg">{hovered.value != null ? `${hovered.value.toFixed(2)}${unit}` : '缺失'}</b>
                {hovered.expected != null && (
                  <span className="ml-2">
                    基准：<b className="text-fg">{hovered.expected.toFixed(2)}{unit}</b>
                  </span>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Horizontal Contribution / Waterfall Bar Chart (with Non-Additive Guard)
// ---------------------------------------------------------------------------

export interface ContributionBarItem {
  label: string
  sublabel?: string
  contribution: number | null | undefined
  delta?: number | null
  unit: string
  share?: number | null
  rateEffect?: number | null
  mixEffect?: number | null
}

export function ContributionBarChart({
  title,
  items,
  closureVerified,
  residual,
  nonAdditiveWarning = false,
}: {
  title: string
  items: ContributionBarItem[]
  closureVerified?: boolean
  residual?: number | null
  nonAdditiveWarning?: boolean
}) {
  const maxAbs = Math.max(
    0.01,
    ...items.map((x) => {
      const v = typeof x.contribution === 'number' && Number.isFinite(x.contribution)
        ? x.contribution
        : typeof x.delta === 'number' && Number.isFinite(x.delta)
          ? x.delta
          : 0
      return Math.abs(v)
    }),
  )

  return (
    <div className="rounded-xl border bg-panel p-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-xs font-semibold text-fg">{title}</h4>
        <div className="flex items-center gap-2">
          {closureVerified !== undefined && (
            <span
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
              style={{
                background: closureVerified
                  ? 'color-mix(in srgb, var(--ok) 14%, transparent)'
                  : 'color-mix(in srgb, var(--warn) 14%, transparent)',
                color: closureVerified ? 'var(--ok)' : 'var(--warn)',
              }}
            >
              {closureVerified ? <CheckCircle2 size={11} /> : <AlertTriangle size={11} />}
              {closureVerified ? '量化闭合通过' : '未闭合 / 仅供参考'}
            </span>
          )}
          {residual != null && Math.abs(residual) > 0.005 && (
            <span className="text-2xs text-faint tnum">残差 {residual > 0 ? `+${residual.toFixed(2)}` : residual.toFixed(2)}</span>
          )}
        </div>
      </div>

      {nonAdditiveWarning && (
        <div className="mb-3 rounded-lg border border-dashed px-2.5 py-1.5 text-2xs text-dim">
          单维度独立切面拆解：不同业务维度之间存在重叠归属，严禁将多维度贡献跨维相加。
        </div>
      )}

      <div className="flex flex-col gap-2.5">
        {items.map((item) => {
          const hasContrib = typeof item.contribution === 'number' && Number.isFinite(item.contribution)
          const hasDelta = typeof item.delta === 'number' && Number.isFinite(item.delta)
          const numericVal = hasContrib ? (item.contribution as number) : hasDelta ? (item.delta as number) : 0
          const pctW = hasContrib || hasDelta ? Math.min(100, (Math.abs(numericVal) / maxAbs) * 100) : 0
          const isNeg = numericVal < -1e-6
          const isPos = numericVal > 1e-6
          const barColor = isNeg ? 'var(--err)' : isPos ? 'var(--ok)' : 'var(--text-faint)'
          return (
            <div key={item.label} className="grid grid-cols-[minmax(88px,130px)_1fr_auto] items-center gap-3 text-xs">
              <div className="min-w-0">
                <div className="truncate font-medium text-fg" title={item.label}>
                  {item.label}
                </div>
                {item.sublabel && <div className="truncate text-2xs text-faint tnum">{item.sublabel}</div>}
              </div>
              <div className="flex flex-col gap-1">
                <div className="h-2.5 w-full overflow-hidden rounded-full bg-hover">
                  <div
                    className="h-full rounded-full transition-all duration-300"
                    style={{ width: `${Math.max(pctW, isNeg || isPos ? 3 : 0)}%`, background: barColor }}
                  />
                </div>
                {(typeof item.rateEffect === 'number' || typeof item.mixEffect === 'number') && (
                  <div className="flex gap-3 text-[11px] text-faint tnum">
                    {typeof item.rateEffect === 'number' && <span>自身效应 {item.rateEffect >= 0 ? '+' : ''}{item.rateEffect.toFixed(2)}</span>}
                    {typeof item.mixEffect === 'number' && <span>结构效应 {item.mixEffect >= 0 ? '+' : ''}{item.mixEffect.toFixed(2)}</span>}
                  </div>
                )}
              </div>
              <div className="text-right tnum">
                <div
                  className={clsx('font-semibold')}
                  style={{ color: barColor }}
                >
                  {hasContrib
                    ? `${(item.contribution as number) > 0 ? '+' : ''}${(item.contribution as number).toFixed(2)} ${item.unit}`
                    : hasDelta
                      ? `自身变化 ${(item.delta as number) > 0 ? '+' : ''}${(item.delta as number).toFixed(2)} ${item.unit}`
                      : '—'}
                </div>
                {typeof item.share === 'number' && Number.isFinite(item.share) && (
                  <div className="text-2xs text-faint">占比 {(item.share * 100).toFixed(1)}%</div>
                )}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
