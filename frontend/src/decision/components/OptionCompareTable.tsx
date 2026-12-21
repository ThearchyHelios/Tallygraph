/**
 * 候选方案并排对比表（路径 B 受管决策详情使用）。
 */
import { useMemo } from 'react'
import { Ban, CheckCircle2, ShieldAlert } from 'lucide-react'
import clsx from 'clsx'
import type { DecisionOption, DecisionOutput } from '../../api/decisions'
import {
  DECISION_STATUS_META,
  formatDecisionMetric,
  formatMetricDelta,
  formatOptionName,
  resolveMetricSpecs,
} from './format'

export function OptionCompareTable({
  output,
  selectedOptionId,
  onSelectOption,
  selectable = false,
}: {
  output: DecisionOutput
  selectedOptionId?: string | null
  onSelectOption?: (optionId: string) => void
  selectable?: boolean
}) {
  const metrics = useMemo(() => resolveMetricSpecs(output), [output])
  const breachMap = output.simulation_summary?.breach_probability_by_option ?? {}
  const pctMap = output.simulation_summary?.percentiles_by_option ?? {}
  const hasSim = Boolean(output.simulation_summary && (output.simulation_summary.mc_trials ?? 0) > 0)
  const suppressSimStats = output.status === 'REFUSED' || Boolean(output.economic_audit?.magnitude_anomaly)
  const showSimColumn = hasSim && !suppressSimStats && Object.keys(breachMap).length > 0

  if (!output.options || output.options.length === 0) {
    return (
      <div className="rounded-lg border border-dashed bg-bg p-3 text-xs text-faint">
        当前评估未产出候选方案（状态：{DECISION_STATUS_META[output.status]?.label ?? output.status}）。
      </div>
    )
  }

  return (
    <div
      tabIndex={0}
      role="region"
      aria-label="候选决策方案对比矩阵"
      className="overflow-x-auto rounded-lg border bg-panel focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
      data-decision-options-matrix=""
    >
      <table className="w-full min-w-[640px] border-separate border-spacing-0 text-left text-xs">
        <thead className="sticky top-0 z-10 bg-elev text-2xs text-dim">
          <tr>
            {selectable && <th scope="col" className="w-10 border-b px-2.5 py-2 text-center">选定</th>}
            <th scope="col" className="border-b px-3 py-2 font-medium">候选方案</th>
            <th scope="col" className="border-b px-2.5 py-2 font-medium">硬约束</th>
            {metrics.map((m) => (
              <th key={m.key} scope="col" className="border-b px-2.5 py-2 text-right font-medium">
                {m.label}
              </th>
            ))}
            {showSimColumn && (
              <th scope="col" className="border-b px-2.5 py-2 text-right font-medium">压测违约率</th>
            )}
            <th scope="col" className="border-b px-3 py-2 font-medium">关键利弊权衡</th>
          </tr>
        </thead>
        <tbody className="divide-y">
          {output.options.map((opt: DecisionOption) => {
            const isRecommended = output.recommended_option_id === opt.option_id
            const isSelected = selectedOptionId === opt.option_id
            const breach = breachMap[opt.option_id]
            return (
              <tr
                key={opt.option_id}
                data-decision-option-row={opt.option_id}
                className={clsx(
                  'transition-colors',
                  isSelected ? 'bg-accent-soft/40' : 'hover:bg-hover/60',
                  !opt.feasible && 'opacity-80',
                )}
              >
                {selectable && (
                  <td className="px-2.5 py-2.5 text-center align-top">
                    <input
                      type="radio"
                      name={`decision-opt-${output.decision_id}`}
                      aria-label={`选择方案 ${formatOptionName(opt)}`}
                      className="mt-0.5 accent-[var(--accent)]"
                      checked={isSelected}
                      disabled={!opt.feasible}
                      onChange={() => onSelectOption?.(opt.option_id)}
                    />
                  </td>
                )}
                <th scope="row" className="px-3 py-2.5 align-top font-normal">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-semibold text-fg" title={`方案编号：${opt.option_id}`}>
                      {formatOptionName(opt)}
                    </span>
                    {isRecommended && (
                      <span
                        className="rounded px-1.5 py-0.5 text-2xs font-medium"
                        style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                      >
                        系统推荐
                      </span>
                    )}
                    {opt.is_baseline && (
                      <span className="rounded border px-1.5 py-0.5 text-2xs text-dim">
                        维持现状基线
                      </span>
                    )}
                    {opt.feasible && output.status !== 'REFUSED' && opt.pareto_rank === 1 && (
                      <span className="rounded border border-[var(--accent)]/40 px-1.5 py-0.5 text-2xs text-[var(--accent)]">
                        帕累托前沿
                      </span>
                    )}
                  </div>
                  <div className="mt-1 leading-relaxed text-fg">{opt.summary}</div>
                  {opt.constraint_violations.length > 0 && (
                    <ul className="mt-1.5 space-y-0.5 text-2xs" style={{ color: 'var(--st-failed)' }}>
                      {opt.constraint_violations.map((v, i) => (
                        <li key={i} className="flex items-start gap-1">
                          <Ban size={11} className="mt-0.5 shrink-0" aria-hidden />
                          <span>{v}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </th>
                <td className="px-2.5 py-2.5 align-top whitespace-nowrap">
                  {opt.feasible ? (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                    >
                      <CheckCircle2 size={11} aria-hidden /> 满足
                    </span>
                  ) : (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                    >
                      <ShieldAlert size={11} aria-hidden /> 突破红线
                    </span>
                  )}
                </td>
                {metrics.map((m) => {
                  const val = opt.projected_metrics?.[m.key]
                  const delta = opt.metric_deltas_vs_baseline?.[m.key]
                  const pRange = hasSim && !suppressSimStats ? pctMap[opt.option_id]?.[m.key] : undefined
                  return (
                    <td key={m.key} className="tnum px-2.5 py-2.5 text-right align-top whitespace-nowrap">
                      <div className="font-medium text-fg">{formatDecisionMetric(val, m.format, m.unit)}</div>
                      {!opt.is_baseline && delta != null && Math.abs(delta) > 1e-9 && (
                        <div className="text-2xs text-faint">
                          对比基线 {formatMetricDelta(delta, m.format, m.unit)}
                        </div>
                      )}
                      {pRange && pRange.p10 != null && pRange.p90 != null && (
                        <div className="text-2xs text-faint" title="模型声明压测 P10 至 P90 区间">
                          区间 {formatDecisionMetric(pRange.p10, m.format, m.unit)}～{formatDecisionMetric(pRange.p90, m.format, m.unit)}
                        </div>
                      )}
                    </td>
                  )
                })}
                {showSimColumn && (
                  <td className="tnum px-2.5 py-2.5 text-right align-top whitespace-nowrap">
                    {breach != null ? (
                      <span
                        className="rounded px-1.5 py-0.5 text-2xs font-medium"
                        style={{
                          color: breach > 0.25 ? 'var(--st-failed)' : breach > 0.08 ? 'var(--st-waiting)' : 'var(--st-done)',
                          background: breach > 0.25 ? 'var(--st-failed-soft)' : breach > 0.08 ? 'var(--st-waiting-soft)' : 'var(--st-done-soft)',
                        }}
                      >
                        {(breach * 100).toFixed(1)}%
                      </span>
                    ) : (
                      <span className="text-faint">—</span>
                    )}
                  </td>
                )}
                <td className="px-3 py-2.5 align-top text-2xs leading-relaxed text-dim">
                  {opt.trade_offs.length > 0 ? (
                    <ul className="space-y-0.5">
                      {opt.trade_offs.map((t, idx) => (
                        <li key={idx}>· {t}</li>
                      ))}
                    </ul>
                  ) : (
                    <span className="text-faint">无额外副作用说明</span>
                  )}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
