/**
 * 事后复盘与偏差校准卡片（支持展示预计自动复盘时间、自动采数依据与手工补充/覆盖实测值）。
 */
import { useEffect, useState } from 'react'
import { CheckCircle2, Clock } from 'lucide-react'
import { api } from '../../api/client'
import type { DecisionRecord, DriftReport, UiMetricSpec } from '../../api/decisions'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { formatDecisionMetric } from './format'

export function DecisionOutcomeCard({
  record,
  metricSpecs,
  onUpdated,
}: {
  record: DecisionRecord
  metricSpecs: UiMetricSpec[]
  onUpdated: (updated: DecisionRecord) => void
}) {
  const [actualInputs, setActualInputs] = useState<Record<string, string>>({})
  const [outcomeNotes, setOutcomeNotes] = useState('')
  const [recordingOutcome, setRecordingOutcome] = useState(false)

  useEffect(() => {
    const out = record.output
    const defaultOpt = record.chosen_option_id || out?.recommended_option_id || out?.baseline_option_id || ''
    const chosen = out?.options?.find((o) => o.option_id === defaultOpt)
    if (!chosen) return
    const initActual: Record<string, string> = {}
    for (const [k, v] of Object.entries(chosen.projected_metrics ?? {})) {
      const savedActual = record.outcome?.actual_metrics?.[k]
      initActual[k] = savedActual != null ? String(savedActual) : String(v)
    }
    setActualInputs(initActual)
  }, [record])

  const driftReport: DriftReport | null = record.drift_report ?? record.outcome?.drift_report ?? null
  const reviewAt = record.review_at || record.outcome_due_at || null
  const isAutoHarvested =
    record.outcome?.actor === 'auto_harvest' || record.outcome?.actor === 'scheduler_auto_harvest'
  const outcomeEvidence = record.outcome?.evidence_refs ?? []

  const handleRecordOutcome = async (e: React.FormEvent) => {
    e.preventDefault()
    const parsed: Record<string, number> = {}
    for (const [k, raw] of Object.entries(actualInputs)) {
      const n = Number(raw)
      if (raw.trim() !== '' && Number.isFinite(n)) parsed[k] = n
    }
    if (Object.keys(parsed).length === 0) {
      toast.info('请至少填写一项实际观测指标')
      return
    }
    setRecordingOutcome(true)
    try {
      const res = await api.decisions.recordOutcome(record.decision_id, {
        actual_metrics: parsed,
        notes: outcomeNotes.trim(),
      })
      onUpdated(res.decision)
      toast.ok('已记录实际业务结果并生成偏差报告')
    } catch (err) {
      toast.error(err)
    } finally {
      setRecordingOutcome(false)
    }
  }

  return (
    <section className="rounded-lg border bg-panel p-4 space-y-3" data-decision-outcome-section="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-xs font-semibold text-fg">事后复盘与偏差校准</h2>
          {isAutoHarvested && (
            <span
              className="rounded px-1.5 py-0.5 text-2xs font-medium"
              style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
              data-outcome-auto-badge=""
            >
              系统已按绑定指标自动回填
            </span>
          )}
        </div>
        {driftReport ? (
          <span
            className="rounded px-2 py-0.5 text-2xs font-medium"
            style={{
              color: driftReport.drifted ? 'var(--st-waiting)' : 'var(--st-done)',
              background: driftReport.drifted ? 'var(--st-waiting-soft)' : 'var(--st-done-soft)',
            }}
            data-decision-drift-badge=""
          >
            {driftReport.drifted
              ? `存在显著偏差（最大相对偏差 ${(driftReport.max_abs_relative_drift * 100).toFixed(1)}%）`
              : `符合预期（最大相对偏差 ${(driftReport.max_abs_relative_drift * 100).toFixed(1)}%）`}
          </span>
        ) : reviewAt ? (
          <span className="inline-flex items-center gap-1 text-2xs text-dim" data-outcome-review-at="">
            <Clock size={11} aria-hidden /> 预计复盘时间：{formatDateTime(reviewAt)}
          </span>
        ) : null}
      </div>

      {reviewAt && !record.outcome && (
        <div className="rounded border bg-bg px-2.5 py-1.5 text-2xs text-dim">
          到达预计复盘时间（{formatDateTime(reviewAt)}）后，若模型已绑定事后口径指标，系统将自动采集实测值并计算偏差；您也可随时在下方手工录入结果。
        </div>
      )}

      {outcomeEvidence.length > 0 && (
        <div className="space-y-1 rounded border bg-bg p-2.5 text-2xs" data-outcome-evidence-refs="">
          <div className="font-medium text-dim">自动复盘取数依据（{outcomeEvidence.length} 条）</div>
          {outcomeEvidence.map((ev, idx) => (
            <div key={idx} className="flex flex-wrap items-center justify-between gap-1 text-faint">
              <span className="text-fg">{ev.claim}</span>
              <span className="mono">{ev.source}</span>
            </div>
          ))}
        </div>
      )}

      <form className="space-y-3" onSubmit={(e) => void handleRecordOutcome(e)} data-decision-outcome-form="">
        <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
          {Object.keys(actualInputs).map((mk) => {
            const spec = metricSpecs.find((m) => m.key === mk)
            return (
              <label key={mk} className="space-y-1 rounded border bg-bg p-2 text-2xs">
                <span className="font-medium text-fg">{spec?.label || mk}（实际值）</span>
                <input
                  type="number"
                  step="any"
                  className="field w-full py-1 text-xs"
                  value={actualInputs[mk] ?? ''}
                  onChange={(e) => setActualInputs((prev) => ({ ...prev, [mk]: e.target.value }))}
                  data-outcome-input={mk}
                />
              </label>
            )
          })}
        </div>
        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            type="text"
            className="field flex-1 text-xs"
            placeholder="填写复盘备注或偏差原因（选填）"
            value={outcomeNotes}
            onChange={(e) => setOutcomeNotes(e.target.value)}
          />
          <button
            type="submit"
            className="btn btn-primary btn-sm shrink-0"
            disabled={recordingOutcome}
            data-outcome-submit=""
          >
            {recordingOutcome ? <Spinner size={12} /> : <CheckCircle2 size={12} aria-hidden />}
            保存实际结果并计算偏差
          </button>
        </div>
      </form>

      {driftReport && (
        <div className="overflow-x-auto rounded border bg-bg text-2xs">
          <table className="w-full text-left">
            <thead className="border-b bg-elev text-dim">
              <tr>
                <th className="px-2.5 py-1.5">指标</th>
                <th className="px-2.5 py-1.5 text-right">事前预测</th>
                <th className="px-2.5 py-1.5 text-right">事后实测</th>
                <th className="px-2.5 py-1.5 text-right">相对偏差</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {Object.entries(driftReport.metric_drifts).map(([mk, d]) => {
                const spec = metricSpecs.find((m) => m.key === mk)
                return (
                  <tr key={mk}>
                    <td className="px-2.5 py-1.5 font-medium text-fg">{spec?.label || mk}</td>
                    <td className="tnum px-2.5 py-1.5 text-right text-dim">
                      {formatDecisionMetric(d.projected, spec?.format, spec?.unit)}
                    </td>
                    <td className="tnum px-2.5 py-1.5 text-right font-medium text-fg">
                      {formatDecisionMetric(d.actual, spec?.format, spec?.unit)}
                    </td>
                    <td className="tnum px-2.5 py-1.5 text-right text-dim">
                      {d.relative_drift != null ? `${(d.relative_drift * 100).toFixed(1)}%` : '—'}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
