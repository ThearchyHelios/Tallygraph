import { useMemo, useState } from 'react'
import { change, fmt } from '../api'
import type { AttributionWaterfallProps, WaterfallItem } from './index'

// Server figures stay untouched. Only the chart's "other" column needs a sum.
// Reduce each fraction so repeated denominators don't grow with the row count.
function combinedValue(items: WaterfallItem[]) {
  let sum = 0n, denominator = 1n
  for (const { value } of items) {
    const [n, d = '1'] = value.split('/')
    sum = sum * BigInt(d) + BigInt(n) * denominator
    denominator *= BigInt(d)
    let a = sum < 0n ? -sum : sum, b = denominator
    while (b) [a, b] = [b, a % b]
    sum /= a
    denominator /= a
  }
  return sum + '/' + denominator
}

// Convert decimal inputs to the same exact format used by change() and fmt().
export function chartFraction(value: string, scale = 1n) {
  const [number, denominator = '1'] = value.split('/')
  const [whole, decimal = ''] = number.split('.')
  if (!decimal && scale === 1n) return value
  return (BigInt(whole + decimal) * scale) + '/' + (BigInt(denominator) * 10n ** BigInt(decimal.length))
}

// Normalize before converting to pixels. Either half of an exact server
// fraction can exceed Number.MAX_VALUE even when the ratio is near one.
export function plotAmounts(values: string[]) {
  const ratios = values.map(value => {
    const [n, d = '1'] = value.split('/')
    return { n: BigInt(n), d: BigInt(d) }
  })
  let max = 0n, divisor = 1n
  for (const { n, d } of ratios) {
    const magnitude = n < 0n ? -n : n
    if (magnitude * divisor > max * d) {
      max = magnitude
      divisor = d
    }
  }
  const precision = 1_000_000_000_000n
  return ratios.map(({ n, d }) => {
    if (n === 0n) return 0
    const scaled = n * divisor * precision / (d * max)
    return Number(scaled || (n < 0n ? -1n : 1n)) / Number(precision)
  })
}

function columns({ items, baseLabel, targetLabel, baseValue, targetValue }: AttributionWaterfallProps) {
  const steps: WaterfallItem[] = items.map(item => ({ ...item, value: chartFraction(item.value) }))
  if (steps.length > 12) {
    const tail = steps.splice(11)
    steps.push({ label: '其他 (' + tail.length + ' 项)', value: combinedValue(tail), detail: '合并显示，逐项数值见明细表' })
  }
  if (baseValue != null && targetValue != null) {
    steps.unshift({ label: baseLabel ?? '参照值', kind: 'base', value: chartFraction(baseValue) })
    steps.push({ label: targetLabel ?? '本期值', kind: 'total', value: chartFraction(targetValue) })
  }
  return steps
}

export function AttributionWaterfall(props: AttributionWaterfallProps) {
  const { title = '贡献分解', unit } = props
  const [active, setActive] = useState<number | null>(null)
  const steps = useMemo(() => columns(props), [props])
  if (!steps.length) return null
  const anchored = steps[0].kind === 'base' && steps.at(-1)?.kind === 'total'
  const levelUnit = unit.replace(/^个百分点(?=\/|$)/, '%')
  const amounts = plotAmounts(steps.map(item => item.value))
  let running = 0
  const bars = steps.map((item, i) => {
    const level = item.kind === 'base' || item.kind === 'total'
    const start = anchored && !level ? running : 0
    const amount = amounts[i]
    const end = start + amount
    running = end
    const text = level ? fmt(item.value, levelUnit) : change(item.value, unit)
    const direction = level ? 'level' : amount > 0 ? 'up' : amount < 0 ? 'down' : 'flat'
    return { ...item, start, end, text, direction }
  })
  const ends = bars.map(bar => bar.end)
  const low = Math.min(0, ...ends), high = Math.max(0, ...ends)
  const y = (value: number) => low === high ? 96 : 24 + 144 * ((high - value) / (high - low))
  const x = (index: number) => (100 * index / bars.length) + '%'
  const minWidth = bars.length * (bars.length <= 4 || unit.startsWith('个百分点') ? 122 : 74)
  const selected = active == null ? undefined : bars[active]
  const description = bars.map(bar => bar.label + ' ' + bar.text).join('，')
  return <figure className="tg-chart-box tg-waterfall">
    <figcaption className="tg-chart-head">
      <span className="tg-chart-title">{title}</span>
      <span className="tg-chart-legend">
        {anchored && <span>◆ 起止值</span>}<span>↑ 增加</span><span>↓ 减少</span>
      </span>
    </figcaption>
    <div className="tg-chart-scroll">
      <div className="tg-waterfall-plot" style={{ minWidth }}>
        <svg width="100%" height="192" role="img" aria-label={title + '，' + description}>
          <title>{title}</title>
          {[24, 60, 96, 132, 168].map(at =>
            <line key={at} x2="100%" y1={at} y2={at} stroke="var(--border)" strokeDasharray="2 4" />)}
          <line x2="100%" y1={y(0)} y2={y(0)} stroke="var(--text-faint)" />
          {bars.map((bar, i) => {
            const top = Math.min(y(bar.start), y(bar.end))
            const bottom = Math.max(y(bar.start), y(bar.end))
            const below = bar.direction === 'down' || (bar.direction === 'level' && bar.end < 0)
            return <g key={i} data-direction={bar.direction} data-active={i === active}>
              {anchored && i > 0 && <line className="tg-bridge-link" x1={x(i - 0.2)} x2={x(i + 0.2)}
                y1={y(bars[i - 1].end)} y2={y(bars[i - 1].end)} stroke="var(--text-dim)" strokeDasharray="4 3" />}
              <rect className="tg-bridge-step" x={x(i + 0.2)} width={x(0.6)} rx="3"
                y={top} height={Math.max(1.5, bottom - top)} />
              <text x={x(i + 0.5)} y={below ? bottom + 17 : top - 7} textAnchor="middle">
                {bar.direction === 'level' ? '◆' : bar.direction === 'flat' ? '—' : below ? '↓' : '↑'}
              </text>
            </g>
          })}
        </svg>
        <div className="tg-waterfall-targets" role="group" aria-label="逐项查看贡献">
          {bars.map((bar, i) => <button type="button" key={i} data-direction={bar.direction}
            aria-label={bar.label + ' ' + bar.text + (bar.detail ? '，' + bar.detail : '')}
            onPointerEnter={() => setActive(i)} onPointerLeave={e => { if (!e.currentTarget.matches(':focus')) setActive(null) }}
            onFocus={() => setActive(i)} onBlur={() => setActive(null)} onClick={() => setActive(i)}>
            <span>{bar.label}</span><b>{bar.text}</b>
          </button>)}
        </div>
      </div>
    </div>
    <output className="tg-chart-readout" aria-live="off">
      {selected ? <>{selected.label}　<b>{selected.text}</b>{selected.detail && ' · ' + selected.detail}</>
        : anchored ? '虚线连接各步累计值，悬停或聚焦查看明细。' : '各项从零起算，悬停或聚焦查看明细。'}
    </output>
  </figure>
}
