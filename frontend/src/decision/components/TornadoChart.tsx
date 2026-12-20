/**
 * 单因素敏感性龙卷风图（路径 A 假设推演工作表专用）。
 */
import type { TornadoBar } from '../../api/decisions'
import { formatDecisionMetric } from './format'

export function TornadoChart({
  bars,
  outcomeFormat,
  outcomeUnit,
}: {
  bars: TornadoBar[]
  outcomeFormat?: string
  outcomeUnit?: string
}) {
  if (!bars.length) {
    return <div className="text-2xs text-faint">暂无敏感性条形图数据。</div>
  }
  const maxSpread = Math.max(...bars.map((b) => Math.abs(b.spread)), 1e-6)

  return (
    <div className="space-y-2.5" data-worksheet-tornado="">
      {bars.map((bar) => {
        const pct = Math.max(6, Math.min(100, Math.round((Math.abs(bar.spread) / maxSpread) * 100)))
        const isMeasured = bar.provenance === 'measured'
        return (
          <div key={bar.param_key} className="space-y-1 text-2xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium text-fg">{bar.param_label}</span>
                <span
                  className="rounded px-1.5 py-0.5 text-2xs font-medium"
                  style={{
                    color: isMeasured ? 'var(--st-done)' : 'var(--st-waiting)',
                    background: isMeasured ? 'var(--st-done-soft)' : 'var(--st-waiting-soft)',
                  }}
                >
                  {isMeasured ? '实测' : '假设'}
                </span>
                {bar.flips_winner && (
                  <span
                    className="rounded px-1.5 py-0.5 text-2xs font-medium"
                    style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                  >
                    会翻转结论（{bar.winner_at_low} ↔ {bar.winner_at_high}）
                  </span>
                )}
              </div>
              <span className="tnum text-dim">
                波动幅度 {formatDecisionMetric(bar.spread, outcomeFormat, outcomeUnit)}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <span className="tnum w-24 shrink-0 text-right text-faint">
                {formatDecisionMetric(bar.low_outcome, outcomeFormat, outcomeUnit)}
              </span>
              <div className="h-2.5 flex-1 overflow-hidden rounded-full bg-bg">
                <div
                  className="h-full rounded-full transition-all"
                  style={{
                    width: `${pct}%`,
                    background: bar.flips_winner
                      ? 'var(--st-failed)'
                      : isMeasured
                        ? 'var(--st-done)'
                        : 'var(--accent)',
                  }}
                />
              </div>
              <span className="tnum w-24 shrink-0 text-faint">
                {formatDecisionMetric(bar.high_outcome, outcomeFormat, outcomeUnit)}
              </span>
            </div>
          </div>
        )
      })}
    </div>
  )
}
