/**
 * 评估表单提交前实时量级与隐含获客成本/ROI 试算预览（零网络请求）。
 *
 * 在用户填报基准量、预期增幅（%）、投入预算与单单位价值时即时计算全量方案的预计增量、
 * 隐含单客获客成本（CAC）与隐含 ROI，提前暴露“+130% 误填”“预算超红线”“CAC 过低”等问题。
 */
import { AlertTriangle, Calculator } from 'lucide-react'
import type { DecisionModel } from '../../api/decisions'

export function RunnerLiveSanityPreview({
  model,
  factInputs,
  policyInputs,
}: {
  model: DecisionModel
  factInputs: Record<string, string>
  policyInputs: Record<string, string>
}) {
  const factMap = new Map((model.facts ?? []).map((f) => [f.key, f]))
  const baseKey = factMap.has('baseline_metric')
    ? 'baseline_metric'
    : factMap.has('base_revenue')
      ? 'base_revenue'
      : null
  const upliftKey = factMap.has('target_uplift_pct')
    ? 'target_uplift_pct'
    : factMap.has('expected_uplift_pct')
      ? 'expected_uplift_pct'
      : null
  const budgetKey = factMap.has('action_budget_cny')
    ? 'action_budget_cny'
    : factMap.has('investment_cny')
      ? 'investment_cny'
      : null

  if (!baseKey || !upliftKey) return null

  const rawBase = (factInputs[baseKey] ?? '').trim()
  const rawUplift = (factInputs[upliftKey] ?? '').trim()
  if (!rawBase || !rawUplift) return null

  const baseVal = Number(rawBase)
  const upliftPct = Number(rawUplift)
  if (!Number.isFinite(baseVal) || baseVal <= 0 || !Number.isFinite(upliftPct)) return null

  const upliftRatio = upliftPct / 100
  const delta = baseVal * upliftRatio
  const projected = baseVal + delta

  const rawBudget = budgetKey ? (factInputs[budgetKey] ?? '').trim() : ''
  const budgetVal = rawBudget ? Number(rawBudget) : Number.NaN
  const hasBudget = Number.isFinite(budgetVal) && budgetVal > 0

  const hasUnitValField = factMap.has('unit_economic_value_cny')
  const rawUnitVal = hasUnitValField ? (factInputs.unit_economic_value_cny ?? '').trim() : ''
  const unitVal = rawUnitVal ? Number(rawUnitVal) : Number.NaN
  const hasUnitVal = Number.isFinite(unitVal) && unitVal >= 0

  const impliedCac = hasUnitValField && hasBudget && delta > 0 ? budgetVal / delta : null
  const impliedNet = hasUnitVal && Number.isFinite(budgetVal) ? delta * unitVal - budgetVal : null
  const impliedRoi = impliedNet != null && hasBudget ? impliedNet / budgetVal : null

  const rawMaxInv = (policyInputs.max_investment_cny ?? '').trim()
  const maxInv = rawMaxInv ? Number(rawMaxInv) : Number.NaN
  const rawMinCac = (policyInputs.min_cac_cny ?? '').trim()
  const minCac = rawMinCac ? Number(rawMinCac) : Number.NaN

  const baseUnit = factMap.get(baseKey)?.unit || ''
  const warnings: Array<{ level: 'error' | 'warn'; text: string }> = []

  if (upliftPct > 500 || upliftPct < -100) {
    warnings.push({
      level: 'error',
      text: `预期增幅 ${upliftPct.toLocaleString('zh-CN')}% 超出允许范围（-100% 至 500%），提交后将被边界门禁拦截。`,
    })
  } else if (upliftPct >= 100) {
    const netPct = Math.round((upliftPct - 100) * 100) / 100
    warnings.push({
      level: 'warn',
      text: `当前增幅填报为 +${upliftPct}%（总量将增至 ${(1 + upliftRatio).toFixed(2)} 倍）；若本意是「提升至原基线的 ${upliftPct}%（即净增 +${netPct}%）」，请改为填写 ${netPct}。`,
    })
  }

  if (impliedRoi != null && impliedRoi > 100) {
    warnings.push({
      level: 'error',
      text: `按当前填报，隐含 ROI 达 ${impliedRoi.toLocaleString('zh-CN', { maximumFractionDigits: 1 })} 倍（超过 100 倍理智上限），提交后将被系统拒答。`,
    })
  }

  if (impliedCac != null && Number.isFinite(minCac) && minCac > 0 && impliedCac < minCac) {
    warnings.push({
      level: 'error',
      text: `隐含单客获客成本仅 ¥${impliedCac.toFixed(2)}/人，低于合理下限 ¥${minCac.toFixed(2)}/人；请核对预算规模、预期增幅或缩小覆盖基线。`,
    })
  }

  if (hasBudget && Number.isFinite(maxInv) && maxInv > 0 && budgetVal > maxInv) {
    warnings.push({
      level: 'warn',
      text: `全量投入预算 ¥${budgetVal.toLocaleString('zh-CN')} 超过预算红线上限 ¥${maxInv.toLocaleString('zh-CN')}，全量方案（OPT-1）将判定超限。`,
    })
  }

  const hasError = warnings.some((w) => w.level === 'error')
  const hasWarn = warnings.length > 0

  return (
    <div
      className="rounded-md border px-3 py-2 text-2xs space-y-1.5"
      style={{
        borderColor: hasError
          ? 'var(--st-failed)'
          : hasWarn
            ? 'color-mix(in srgb, var(--st-waiting) 55%, var(--border))'
            : 'var(--border)',
        background: hasError
          ? 'var(--st-failed-soft)'
          : hasWarn
            ? 'var(--st-waiting-soft)'
            : 'var(--bg-elev)',
      }}
      data-runner-live-preview=""
      data-preview-severity={hasError ? 'error' : hasWarn ? 'warn' : 'ok'}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-fg">
        <span className="inline-flex items-center gap-1 font-semibold">
          {hasWarn ? (
            <AlertTriangle
              size={12}
              style={{ color: hasError ? 'var(--st-failed)' : 'var(--st-waiting)' }}
              aria-hidden
            />
          ) : (
            <Calculator size={12} className="text-[var(--accent)]" aria-hidden />
          )}
          提交前全量试算预览
        </span>
        <span className="tnum text-dim">
          预计总量 <strong className="text-fg">{projected.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}</strong>
          {baseUnit}（{delta >= 0 ? '+' : ''}
          {delta.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}
          {baseUnit}）
        </span>
        {impliedCac != null && (
          <span className="tnum text-dim">
            隐含获客成本 <strong className="text-fg">¥{impliedCac.toFixed(2)}/人</strong>
          </span>
        )}
        {impliedNet != null && (
          <span className="tnum text-dim">
            预计净贡献 <strong className="text-fg">¥{impliedNet.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}</strong>
            {impliedRoi != null && (
              <span>（隐含 ROI {impliedRoi.toLocaleString('zh-CN', { maximumFractionDigits: 1 })} 倍）</span>
            )}
          </span>
        )}
      </div>
      {warnings.length > 0 && (
        <ul className="space-y-0.5 text-fg">
          {warnings.map((w, idx) => (
            <li key={idx} className="flex items-start gap-1.5">
              <span style={{ color: w.level === 'error' ? 'var(--st-failed)' : 'var(--st-waiting)' }}>•</span>
              <span>{w.text}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
