import { useId } from 'react'
import { change, fmt } from '../api'
import { StatusPill } from '../ui/primitives'
import { chartFraction, plotAmounts } from './AttributionWaterfall'
import type { CancellationTornadoProps } from './index'

export function CancellationTornado({ search, axisLabels }: CancellationTornadoProps) {
  const id = useId()
  if (!search.candidates.length) return null
  const values = search.candidates.flatMap(c => [chartFraction(c.global_net), chartFraction(c.abs_upper_bound)])
  const amounts = plotAmounts(values)
  return <figure className="tg-chart-box tg-tornado">
    <figcaption className="tg-chart-head">
      <span className="tg-chart-title">对向贡献与抵消</span>
      <span className="tg-chart-legend">← 负向　│　正向 →</span>
    </figcaption>
    <p>实色为全局净贡献，斜纹为相互抵消的部分。两者的总长度表示绝对贡献上界。</p>
    <ol>
      {search.candidates.map((c, i) => {
        const label = Object.keys(c.predicate).map((axis, j) =>
          (axisLabels.get(axis) || axis) + ' · ' + c.labels[j]).join(' / ')
        const net = amounts[2 * i] * 48
        const bound = amounts[2 * i + 1] * 48
        // The cancelled portion contains equal positive and negative spans.
        const cancelled = Math.max(0, bound - Math.abs(net)) / 2
        const netText = change(values[2 * i], search.unit)
        const boundText = fmt(values[2 * i + 1], search.unit, false, 4)
        const description = label + '，全局净贡献 ' + netText + '，绝对贡献上界 ' + boundText
        const hatch = id + '-hatch-' + i
        return <li key={c.candidate_id}>
          <div className="tg-tornado-label">
            <span>{label}</span>
            {c.reserved_for_cancellation && <StatusPill tone="caution">抵消保留</StatusPill>}
          </div>
          <svg width="100%" height="28" role="img" aria-label={description}>
            <title>{description}</title>
            <defs>
              <pattern id={hatch} width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(40)">
                <rect width="6" height="6" fill="var(--tg-surface-warn)" />
                <path d="M 0 0 V 6" stroke="var(--viz-4)" strokeWidth="3" />
              </pattern>
            </defs>
            <line x1="2%" x2="98%" y1="14" y2="14" stroke="var(--border)" />
            {cancelled > 0 && <rect x={50 + Math.min(0, net) - cancelled + '%'} width={bound + '%'}
              y="6" height="16" rx="3" fill={'url(#' + hatch + ')'} />}
            {net !== 0 && <rect x={50 + Math.min(0, net) + '%'} width={Math.abs(net) + '%'}
              y="6" height="16" rx="2" fill={net > 0 ? 'var(--viz-3)' : 'var(--viz-2)'} />}
            <line x1="50%" x2="50%" y1="1" y2="27" stroke="var(--text-dim)" />
            {net === 0 && <circle cx="50%" cy="14" r="3.5" fill="var(--bg-panel)" stroke="var(--text)" strokeWidth="2" />}
          </svg>
          <div className="tg-tornado-values">
            <b>{netText}</b><span>上界 {boundText}</span>
          </div>
        </li>
      })}
    </ol>
  </figure>
}
