/**
 * 详情页顶部确定性结论卡（Wave D3，纯模板生成，所有数字严格来自确定性计算结果）。
 */
import { CheckCircle2, Info } from 'lucide-react'
import type { DecisionOutput } from '../../api/decisions'
import { formatDecisionMetric, formatMetricDelta, formatOptionName, resolveMetricSpecs } from './format'

export function DecisionConclusionCard({ output }: { output: DecisionOutput }) {
  if (output.status !== 'RECOMMENDED' || !output.recommended_option_id) {
    return null
  }
  const recOpt = output.options.find((o) => o.option_id === output.recommended_option_id)
  if (!recOpt) return null

  const metrics = resolveMetricSpecs(output)
  const primary = metrics[0]
  const recName = formatOptionName(recOpt)
  const primaryDelta = primary ? recOpt.metric_deltas_vs_baseline?.[primary.key] : undefined
  const primaryVal = primary ? recOpt.projected_metrics?.[primary.key] : undefined

  const improvementText = (() => {
    if (!primary) return ''
    if (primaryDelta != null && Math.abs(primaryDelta) > 1e-9) {
      const verb =
        primary.direction === 'minimize'
          ? primaryDelta < 0
            ? '减少'
            : '增加'
          : primaryDelta > 0
            ? '提升'
            : '变化'
      const absStr = formatDecisionMetric(Math.abs(primaryDelta), primary.format, primary.unit, primary.key)
      return `相比维持现状，${primary.label}${verb} ${absStr}（预计 ${formatDecisionMetric(primaryVal, primary.format, primary.unit, primary.key)}）`
    }
    if (primaryVal != null) {
      return `预计${primary.label}为 ${formatDecisionMetric(primaryVal, primary.format, primary.unit, primary.key)}`
    }
    return `相比维持现状，${primary.label}变化 ${formatMetricDelta(primaryDelta, primary.format, primary.unit, primary.key)}`
  })()

  const mainTradeOff = recOpt.trade_offs?.[0] || '暂无额外主要代价'
  const measuredCount = output.measured_fact_count ?? 0
  const assumptionCount =
    (output.assumption_fact_count ?? 0) +
    (output.assumptions ?? []).filter((a) => !String(a.key).startsWith('fact:')).length

  const topTornado = output.simulation_summary?.tornado_sensitivity?.[0] as
    | { label?: string; param_label?: string; variable?: string }
    | undefined
  const topDriver =
    topTornado?.label ||
    topTornado?.param_label ||
    topTornado?.variable ||
    output.assumptions?.[0]?.label ||
    null

  return (
    <section
      className="rounded-lg border p-4 space-y-1.5"
      style={{
        borderColor: 'color-mix(in srgb, var(--st-done) 45%, var(--border))',
        background: 'var(--st-done-soft)',
      }}
      data-decision-conclusion-card=""
    >
      <div className="flex items-center gap-1.5 text-xs font-semibold" style={{ color: 'var(--st-done)' }}>
        <CheckCircle2 size={14} aria-hidden />
        <span>决策结论摘要</span>
      </div>
      <p className="text-sm leading-relaxed text-fg">
        <strong>建议：{recName}</strong>。
        {improvementText ? `${improvementText}；` : ''}
        代价是{mainTradeOff}。
      </p>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-2xs text-dim">
        <Info size={12} className="shrink-0" aria-hidden />
        <span>
          依据：实测 <strong className="tnum text-fg">{measuredCount}</strong> 项、假设与人工填报{' '}
          <strong className="tnum text-fg">{assumptionCount}</strong> 项
          {topDriver ? `；最影响结论的是「${topDriver}」` : ''}。
        </span>
      </div>
    </section>
  )
}
