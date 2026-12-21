/**
 * 工作表候选方案实时对比卡片组（供 WorksheetView 使用）。
 */
import { AlertTriangle, Ban, CheckCircle2 } from 'lucide-react'
import type { ExploreResult, RankingMode, UiMetricSpec, Worksheet } from '../../api/decisions'
import { CAUSAL_GRADE_LABEL, formatDecisionMetric, formatLeverValue, formatOptionName } from './format'

export function WorksheetOptionCards({
  worksheet,
  evaluation,
  outcomeSpec,
  rankingMode,
  isMultiObjective,
}: {
  worksheet: Worksheet
  evaluation: ExploreResult
  outcomeSpec: UiMetricSpec | null
  rankingMode: RankingMode
  isMultiObjective: boolean
}) {
  const baselineMetrics = evaluation.baseline_option_id
    ? evaluation.per_option[evaluation.baseline_option_id] ?? {}
    : {}
  const paretoSet = new Set(evaluation.pareto_option_ids ?? [])
  const isTemplateMode = Boolean(worksheet.template_mode || evaluation.template_mode)

  return (
    <section className="space-y-2" data-worksheet-options="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs font-semibold text-fg">方案实时推演对比</div>
        {isMultiObjective && (
          <span className="text-2xs text-faint">
            当前排名规则：{rankingMode === 'lexicographic' ? '主目标优先（打平比次目标）' : '多目标加权综合'}
          </span>
        )}
      </div>

      {evaluation.no_feasible_option && (
        <div
          className="flex items-center gap-2 rounded-lg border px-3 py-2 text-xs font-medium"
          style={{
            color: 'var(--st-failed)',
            borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
            background: 'var(--st-failed-soft)',
          }}
          data-no-feasible-banner=""
        >
          <Ban size={14} aria-hidden />
          <span>当前约束下无可行解：全部候选方案（含维持现状）均违反硬约束，请调整参数或放宽约束条件。</span>
        </div>
      )}

      {!evaluation.no_feasible_option && evaluation.no_feasible_improvement && (
        <div
          className="flex items-center gap-2 rounded-lg border px-3 py-2 text-xs font-medium"
          style={{
            color: 'var(--st-waiting)',
            borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-no-feasible-improvement=""
        >
          <AlertTriangle size={14} aria-hidden />
          <span>当前约束下无可行改进方案：非基线行动方案均违反硬约束，目前仅维持现状可行。</span>
        </div>
      )}

      <div className="grid gap-3 md:grid-cols-3">
        {worksheet.options.map((opt) => {
          const metrics = evaluation.per_option[opt.option_id] ?? {}
          const feas = evaluation.feasibility?.[opt.option_id] ?? { feasible: true, violations: [] }
          const isBest = feas.feasible && evaluation.best_option_id === opt.option_id
          const isPareto = isMultiObjective && feas.feasible && paretoSet.has(opt.option_id)
          const outVal = metrics[evaluation.outcome_key]
          const baseOutVal = baselineMetrics[evaluation.outcome_key]
          const delta = outVal != null && baseOutVal != null ? outVal - baseOutVal : null
          const leverEntries = Object.entries(opt.levers ?? {})
          const hasProsCons = (opt.pros?.length ?? 0) > 0 || (opt.cons?.length ?? 0) > 0
          return (
            <div
              key={opt.option_id}
              className={`rounded-lg border p-3.5 space-y-2.5 ${
                !feas.feasible
                  ? 'border-[var(--st-failed)]/50 bg-panel opacity-85'
                  : isBest && !isTemplateMode
                    ? 'border-[var(--st-done)] bg-panel'
                    : 'bg-panel'
              }`}
              data-worksheet-option={opt.option_id}
              data-option-feasible={feas.feasible ? 'true' : 'false'}
            >
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-xs font-semibold text-fg" title={`方案编号：${opt.option_id}`}>
                    {formatOptionName(opt)}
                  </span>
                  {!feas.feasible && (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                      data-option-infeasible=""
                    >
                      <Ban size={10} aria-hidden /> 不可行
                    </span>
                  )}
                  {isBest && !isTemplateMode && (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                      data-option-winner=""
                    >
                      <CheckCircle2 size={10} aria-hidden />
                      {isMultiObjective
                        ? rankingMode === 'lexicographic'
                          ? '当前领先（主目标优先）'
                          : '当前领先（加权结果）'
                        : '当前领先'}
                    </span>
                  )}
                  {isBest && isTemplateMode && (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                      data-template-rank=""
                    >
                      示例排序
                    </span>
                  )}
                  {isPareto && (
                    <span
                      className="rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
                      data-option-pareto=""
                    >
                      帕累托前沿
                    </span>
                  )}
                  {opt.is_baseline && <span className="chip">维持现状基线</span>}
                </div>
                <div className="text-xs leading-relaxed text-fg">{opt.summary}</div>
              </div>

              {!feas.feasible && feas.violations.length > 0 && (
                <div
                  className="rounded-md border p-2 text-2xs space-y-0.5"
                  style={{
                    color: 'var(--st-failed)',
                    borderColor: 'color-mix(in srgb, var(--st-failed) 40%, var(--border))',
                    background: 'var(--st-failed-soft)',
                  }}
                >
                  {feas.violations.map((v, i) => (
                    <div key={i}>· {v}</div>
                  ))}
                </div>
              )}

              <div className="rounded-md border bg-bg p-2.5">
                <div className="flex items-center justify-between text-2xs text-dim">
                  <span>{evaluation.outcome_label}</span>
                  <span>{evaluation.outcome_direction === 'minimize' ? '↓ 越小越好' : '↑ 越大越好'}</span>
                </div>
                <div className="tnum mt-0.5 text-lg font-semibold text-fg">
                  {formatDecisionMetric(
                    outVal,
                    outcomeSpec?.format,
                    outcomeSpec?.unit || evaluation.outcome_unit,
                    evaluation.outcome_key,
                  )}
                </div>
                {!opt.is_baseline && delta != null && Math.abs(delta) > 1e-6 && (
                  <div className="tnum text-2xs text-faint">
                    较基线 {delta > 0 ? '+' : ''}
                    {formatDecisionMetric(
                      delta,
                      outcomeSpec?.format,
                      outcomeSpec?.unit || evaluation.outcome_unit,
                      evaluation.outcome_key,
                    )}
                  </div>
                )}
              </div>

              <dl className="space-y-1 text-2xs">
                {worksheet.ui_metrics
                  .filter((m) => m.key !== evaluation.outcome_key)
                  .map((m) => (
                    <div key={m.key} className="flex items-center justify-between gap-2">
                      <dt className="text-dim">{m.label}</dt>
                      <dd className="tnum font-medium text-fg">
                        {formatDecisionMetric(metrics[m.key], m.format, m.unit, m.key)}
                      </dd>
                    </div>
                  ))}
              </dl>

              {leverEntries.length > 0 && (
                <div className="rounded border bg-bg/60 p-2 space-y-1 text-2xs" data-option-levers="">
                  <div className="font-medium text-dim">方案关键假设</div>
                  {leverEntries.map(([lk, lv]) => {
                    const meta = opt.lever_meta?.[lk]
                    const gradeKey = meta?.evidence_grade
                    const gradeMeta = gradeKey ? CAUSAL_GRADE_LABEL[gradeKey] : null
                    return (
                      <div key={lk} className="flex items-center justify-between gap-2">
                        <span className="flex min-w-0 items-center gap-1 text-faint">
                          <span className="truncate">{meta?.label || lk}</span>
                          {gradeMeta && (
                            <span
                              className="shrink-0 rounded border px-1 py-0 text-[10px]"
                              style={{ color: gradeMeta.color }}
                              title={meta?.evidence_source || gradeMeta.label}
                            >
                              {gradeMeta.label}
                            </span>
                          )}
                        </span>
                        <span className="tnum shrink-0 font-medium text-fg">{formatLeverValue(lk, lv, meta)}</span>
                      </div>
                    )
                  })}
                </div>
              )}

              {hasProsCons ? (
                <div className="border-t pt-2 space-y-1.5 text-2xs leading-relaxed" data-option-tradeoffs="">
                  {(opt.pros?.length ?? 0) > 0 && (
                    <div className="space-y-0.5">
                      <div className="font-medium" style={{ color: 'var(--st-done)' }}>优势</div>
                      {opt.pros!.map((p, idx) => (
                        <div key={idx} className="text-dim">+ {p}</div>
                      ))}
                    </div>
                  )}
                  {(opt.cons?.length ?? 0) > 0 && (
                    <div className="space-y-0.5">
                      <div className="font-medium" style={{ color: 'var(--st-waiting)' }}>代价与风险</div>
                      {opt.cons!.map((c, idx) => (
                        <div key={idx} className="text-dim">− {c}</div>
                      ))}
                    </div>
                  )}
                </div>
              ) : opt.trade_offs && opt.trade_offs.length > 0 ? (
                <div className="border-t pt-2 space-y-0.5 text-2xs leading-relaxed text-faint" data-option-tradeoffs="">
                  <div className="font-medium text-dim">权衡与代价</div>
                  {opt.trade_offs.map((t, idx) => (
                    <div key={idx}>· {t}</div>
                  ))}
                </div>
              ) : null}
            </div>
          )
        })}
      </div>
    </section>
  )
}
