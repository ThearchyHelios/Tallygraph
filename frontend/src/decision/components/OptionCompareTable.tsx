/**
 * 候选方案并排对比表（路径 B 受管决策详情使用）。
 *
 * 布局原则：
 * - 固定「候选方案」最小宽度（240px）与表头/徽章不换行，杜绝中文列被压窄成三四个字竖排；
 * - 压测违约率并入「硬约束」列下方，减少横向列数；
 * - 关键利弊权衡与硬约束违约说明放在每条方案下方的通栏附注行中，长文本自然横排展示。
 */
import { Fragment, useMemo } from 'react'
import { Ban, CheckCircle2, ShieldAlert } from 'lucide-react'
import clsx from 'clsx'
import type { DecisionOption, DecisionOutput } from '../../api/decisions'
import {
  DECISION_STATUS_META,
  formatCompactMetric,
  formatDecisionMetric,
  formatMetricDelta,
  formatOptionName,
  formatOptionSubtitle,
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
  const showBreach = hasSim && !suppressSimStats && Object.keys(breachMap).length > 0

  if (!output.options || output.options.length === 0) {
    return (
      <div className="rounded-lg border border-dashed bg-bg p-3 text-xs text-faint">
        当前评估未产出候选方案（状态：{DECISION_STATUS_META[output.status]?.label ?? output.status}）。
      </div>
    )
  }

  const totalCols = (selectable ? 1 : 0) + 2 + metrics.length

  return (
    <div
      tabIndex={0}
      role="region"
      aria-label="候选决策方案对比矩阵"
      className="overflow-x-auto rounded-lg border bg-panel focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
      data-decision-options-matrix=""
    >
      <table className="w-full border-collapse text-left text-xs">
        <thead className="bg-elev text-2xs text-dim">
          <tr>
            {selectable && (
              <th scope="col" className="w-11 border-b px-2.5 py-2.5 text-center font-medium whitespace-nowrap">
                选定
              </th>
            )}
            <th scope="col" className="min-w-[230px] border-b px-3 py-2.5 font-medium whitespace-nowrap">
              候选方案
            </th>
            <th scope="col" className="w-24 border-b px-2.5 py-2.5 font-medium whitespace-nowrap">
              硬约束
            </th>
            {metrics.map((m) => (
              <th
                key={m.key}
                scope="col"
                className="min-w-[118px] border-b px-2.5 py-2.5 text-right font-medium whitespace-nowrap"
              >
                {m.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {output.options.map((opt: DecisionOption, optIdx: number) => {
            const isRecommended = output.recommended_option_id === opt.option_id
            const isSelected = selectedOptionId === opt.option_id
            const breach = breachMap[opt.option_id]
            const subtitle = formatOptionSubtitle(opt)
            const hasNotes = opt.trade_offs.length > 0 || opt.constraint_violations.length > 0
            const isLast = optIdx === output.options.length - 1
            const rowBg = isSelected ? 'bg-accent-soft/40' : 'hover:bg-hover/40'

            return (
              <Fragment key={opt.option_id}>
                <tr
                  data-decision-option-row={opt.option_id}
                  className={clsx(
                    'transition-colors',
                    rowBg,
                    !opt.feasible && 'opacity-85',
                    !hasNotes && !isLast && 'border-b',
                  )}
                >
                  {selectable && (
                    <td className="px-2.5 pt-3 pb-2 text-center align-top">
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
                  <th scope="row" className="min-w-[230px] max-w-[320px] px-3 pt-3 pb-2 align-top font-normal">
                    <div className="space-y-1">
                      <div className="font-semibold leading-snug text-fg" title={`方案编号：${opt.option_id}`}>
                        {formatOptionName(opt)}
                      </div>
                      {(isRecommended || opt.is_baseline || (opt.feasible && output.status !== 'REFUSED' && opt.pareto_rank === 1)) && (
                        <div className="flex flex-wrap items-center gap-1.5">
                          {isRecommended && (
                            <span
                              className="whitespace-nowrap rounded px-1.5 py-0.5 text-2xs font-medium"
                              style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                            >
                              系统推荐
                            </span>
                          )}
                          {opt.is_baseline && (
                            <span className="whitespace-nowrap rounded border px-1.5 py-0.5 text-2xs text-dim">
                              维持现状基线
                            </span>
                          )}
                          {opt.feasible && output.status !== 'REFUSED' && opt.pareto_rank === 1 && (
                            <span className="whitespace-nowrap rounded border border-[var(--accent)]/40 px-1.5 py-0.5 text-2xs text-[var(--accent)]">
                              帕累托前沿
                            </span>
                          )}
                        </div>
                      )}
                      {subtitle && (
                        <div className="text-2xs leading-relaxed text-dim">{subtitle}</div>
                      )}
                    </div>
                  </th>
                  <td className="px-2.5 pt-3 pb-2 align-top whitespace-nowrap">
                    <div className="space-y-1">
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
                      {showBreach && breach != null && (
                        <div
                          className="tnum text-2xs"
                          style={{
                            color: breach > 0.25 ? 'var(--st-failed)' : breach > 0.08 ? 'var(--st-waiting)' : 'var(--text-faint)',
                          }}
                          title="蒙特卡洛压测违约率"
                        >
                          违约 {(breach * 100).toFixed(1)}%
                        </div>
                      )}
                    </div>
                  </td>
                  {metrics.map((m) => {
                    const val = opt.projected_metrics?.[m.key]
                    const delta = opt.metric_deltas_vs_baseline?.[m.key]
                    const pRange = hasSim && !suppressSimStats ? pctMap[opt.option_id]?.[m.key] : undefined
                    const fullRangeTitle =
                      pRange && pRange.p10 != null && pRange.p90 != null
                        ? `模型声明压测 P10 至 P90：${formatDecisionMetric(pRange.p10, m.format, m.unit, m.key)} ～ ${formatDecisionMetric(pRange.p90, m.format, m.unit, m.key)}`
                        : undefined
                    return (
                      <td key={m.key} className="tnum px-2.5 pt-3 pb-2 text-right align-top whitespace-nowrap">
                        <div className="font-semibold text-fg">
                          {formatDecisionMetric(val, m.format, m.unit, m.key)}
                        </div>
                        {!opt.is_baseline && delta != null && Math.abs(delta) > 1e-9 && (
                          <div className="mt-0.5 text-2xs text-dim" title="对比维持现状基线差值">
                            较基线 {formatMetricDelta(delta, m.format, m.unit, m.key)}
                          </div>
                        )}
                        {pRange && pRange.p10 != null && pRange.p90 != null && (
                          <div className="mt-0.5 text-2xs text-faint" title={fullRangeTitle}>
                            {formatCompactMetric(pRange.p10, m.format, m.unit, m.key)}～
                            {formatCompactMetric(pRange.p90, m.format, m.unit, m.key)}
                          </div>
                        )}
                      </td>
                    )
                  })}
                </tr>
                {hasNotes && (
                  <tr
                    data-decision-option-notes={opt.option_id}
                    className={clsx(
                      isSelected && 'bg-accent-soft/40',
                      !isLast && 'border-b',
                    )}
                  >
                    {selectable && <td className="pb-2.5" />}
                    <td colSpan={totalCols - (selectable ? 1 : 0)} className="px-3 pt-0 pb-3">
                      <div className="space-y-1 rounded-md bg-bg/70 px-2.5 py-1.5 text-2xs leading-relaxed">
                        {opt.trade_offs.length > 0 && (
                          <div className="text-dim">
                            <span className="font-medium text-fg">利弊权衡：</span>
                            {opt.trade_offs.join('；')}
                          </div>
                        )}
                        {opt.constraint_violations.length > 0 && (
                          <ul className="space-y-0.5" style={{ color: 'var(--st-failed)' }}>
                            {opt.constraint_violations.map((v, i) => (
                              <li key={i} className="flex items-start gap-1">
                                <Ban size={11} className="mt-0.5 shrink-0" aria-hidden />
                                <span>{v}</span>
                              </li>
                            ))}
                          </ul>
                        )}
                      </div>
                    </td>
                  </tr>
                )}
              </Fragment>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
