/**
 * 工作表参数与假设实时调节面板（强制区隔 实测 vs 假设，并独立列示未参与公式的实测数据）。
 */
import { Info, RotateCcw, Save } from 'lucide-react'
import type { CausalGrade, WorksheetParameter } from '../../api/decisions'
import { Spinner } from '../../components/ui'
import { CAUSAL_GRADE_LABEL, formatParamDisplay } from './format'

function smartStep(lo: number, hi: number, dim?: string): number {
  const span = Math.abs(hi - lo)
  if (dim === 'rate' || span <= 1) return 0.005
  if (span <= 20) return 0.1
  if (span <= 500) return 1
  if (span <= 10_000) return 10
  return Math.max(100, Math.round(span / 100))
}

export function WorksheetParamsSection({
  activeParams,
  unusedMeasured,
  values,
  paramGrades,
  paramEvidenceSources,
  isDirty,
  saving,
  onParamChange,
  onParamGradeChange,
  onParamEvidenceSourceChange,
  onReset,
  onSave,
}: {
  activeParams: WorksheetParameter[]
  unusedMeasured: WorksheetParameter[]
  values: Record<string, number>
  paramGrades?: Record<string, CausalGrade>
  paramEvidenceSources?: Record<string, string>
  isDirty: boolean
  saving: boolean
  onParamChange: (key: string, nextVal: number) => void
  onParamGradeChange?: (key: string, grade: CausalGrade) => void
  onParamEvidenceSourceChange?: (key: string, source: string) => void
  onReset: () => void
  onSave: () => void
}) {
  return (
    <section className="rounded-lg border bg-panel p-4 space-y-3" data-worksheet-params="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-xs font-semibold text-fg">参数与假设调节（拖动滑块即时重算）</h2>
          <p className="text-2xs text-faint">
            绿色标签来自问数查询或受管口径实测；琥珀色标签为参考假设，修改后点击保存即可固化到工作表
          </p>
        </div>
        <div className="flex items-center gap-1.5">
          {isDirty && (
            <button type="button" className="btn btn-xs btn-ghost" onClick={onReset}>
              <RotateCcw size={11} aria-hidden /> 重置
            </button>
          )}
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={!isDirty || saving}
            onClick={onSave}
            data-worksheet-save=""
          >
            {saving ? <Spinner size={11} /> : <Save size={11} aria-hidden />} 保存改动
          </button>
        </div>
      </div>

      <div className="divide-y">
        {activeParams.map((p) => {
          const cur = values[p.key] ?? p.value
          const changed = Math.abs(cur - p.value) > 1e-9
          const effectiveMeasured = p.provenance === 'measured' && !changed
          const [lo, hi] = p.range
          const step = smartStep(lo, hi, p.dimension)
          const effGrade: CausalGrade =
            paramGrades?.[p.key] ?? p.evidence_grade ?? (effectiveMeasured ? 'deterministic_formula' : 'explicit_assumption')
          const effEvidenceSrc = paramEvidenceSources?.[p.key] ?? p.evidence_source ?? ''
          const gradeMeta = CAUSAL_GRADE_LABEL[effGrade]
          return (
            <div
              key={p.key}
              className="grid gap-2 py-3 first:pt-1 last:pb-1 sm:grid-cols-12 sm:items-center"
              data-worksheet-param={p.key}
              data-provenance={effectiveMeasured ? 'measured' : 'assumption'}
              data-evidence-grade={effGrade}
            >
              <div className="sm:col-span-5 space-y-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-xs font-medium text-fg">{p.label}</span>
                  <span
                    className="rounded px-1.5 py-0.5 text-2xs font-medium"
                    style={{
                      color: effectiveMeasured ? 'var(--st-done)' : 'var(--st-waiting)',
                      background: effectiveMeasured ? 'var(--st-done-soft)' : 'var(--st-waiting-soft)',
                    }}
                  >
                    {effectiveMeasured ? '实测' : changed ? '假设 · 已调整' : '假设'}
                  </span>
                  <span className="rounded border px-1.5 py-0.5 text-2xs" style={{ color: gradeMeta.color }}>
                    {gradeMeta.label}
                  </span>
                </div>
                <div className="text-2xs text-faint">
                  来源：{changed ? '当前页面临时调整' : p.source}
                  {p.note ? ` · ${p.note}` : ''}
                </div>
                {!effectiveMeasured && onParamGradeChange && (
                  <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                    <select
                      className="field py-0.5 text-2xs"
                      value={effGrade}
                      onChange={(e) => onParamGradeChange(p.key, e.target.value as CausalGrade)}
                      aria-label={`${p.label} 证据等级`}
                      data-param-grade-select={p.key}
                    >
                      <option value="explicit_assumption">显式假设</option>
                      <option value="statistical_correlation">统计相关性</option>
                      <option value="controlled_enrichment">受控实验或规则校验</option>
                      <option value="deterministic_formula">确定性公式</option>
                    </select>
                    {onParamEvidenceSourceChange && (
                      <input
                        type="text"
                        className="field flex-1 min-w-[140px] py-0.5 text-2xs"
                        placeholder="绑定归因轮次或 A/B 实验链接（选填）"
                        value={effEvidenceSrc}
                        onChange={(e) => onParamEvidenceSourceChange(p.key, e.target.value)}
                        aria-label={`${p.label} 证据来源`}
                      />
                    )}
                  </div>
                )}
                {effGrade === 'statistical_correlation' && (
                  <div className="text-2xs" style={{ color: 'var(--st-waiting)' }}>
                    仅统计相关，未验证因果，建议先做小范围试点
                  </div>
                )}
              </div>

              <div className="sm:col-span-4 flex items-center gap-2">
                <span className="tnum text-2xs text-faint">{formatParamDisplay(lo, p.unit, p.dimension)}</span>
                <input
                  type="range"
                  aria-label={`调节 ${p.label}`}
                  min={lo}
                  max={hi}
                  step={step}
                  value={Math.min(hi, Math.max(lo, cur))}
                  onChange={(e) => onParamChange(p.key, Number(e.target.value))}
                  className="flex-1 accent-[var(--accent)]"
                  data-param-slider={p.key}
                />
                <span className="tnum text-2xs text-faint">{formatParamDisplay(hi, p.unit, p.dimension)}</span>
              </div>

              <div className="sm:col-span-3 flex items-center justify-end gap-1.5">
                <input
                  type="number"
                  step={step}
                  aria-label={`${p.label} 数值`}
                  className="field tnum w-28 py-1 text-right text-xs"
                  value={cur}
                  onChange={(e) => onParamChange(p.key, Number(e.target.value))}
                  data-param-number={p.key}
                />
                <span className="w-12 text-2xs text-faint">{p.unit || ''}</span>
              </div>
            </div>
          )
        })}
      </div>

      {unusedMeasured.length > 0 && (
        <div className="rounded-md border border-dashed bg-bg p-3 space-y-1.5 text-2xs" data-unused-measured="">
          <div className="flex items-center gap-1.5 font-medium text-dim">
            <Info size={12} aria-hidden />
            <span>已带入但未参与当前公式计算的实测数据（模型未引用该实测值，仅作背景参考）</span>
          </div>
          <div className="grid gap-1.5 sm:grid-cols-2">
            {unusedMeasured.map((p) => (
              <div key={p.key} className="flex items-center justify-between gap-2 rounded border bg-panel px-2.5 py-1.5">
                <div className="min-w-0">
                  <div className="truncate font-medium text-fg">{p.label}</div>
                  <div className="truncate text-faint">{p.source}</div>
                </div>
                <span className="tnum shrink-0 font-semibold text-fg">
                  {formatParamDisplay(p.value, p.unit, p.dimension)}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  )
}
