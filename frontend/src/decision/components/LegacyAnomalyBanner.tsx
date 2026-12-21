/**
 * 历史封存决策记录量级/单位异常检测与醒目提醒横幅（Layer 4）。
 *
 * 封存记录受 SHA-256 防篡改保护不做原地修改；当检测到输入百分比字段越界、
 * 非基线指标放大超过基线 10 倍、或隐含增量 ROI 超过 100 倍时，
 * 醒目警示结论无效并提供「带正确口径重新评估」一键跳转。
 */
import { AlertTriangle, RotateCcw } from 'lucide-react'
import { Link } from 'react-router-dom'
import type { DecisionOutput, DecisionRecord } from '../../api/decisions'

const SPEND_KEYS = [
  'action_spend_cny',
  'cash_outflow_cny',
  'investment_cny',
  'fixed_expand_cost',
  'campaign_cost_cny',
  'promo_cost_cny',
]
const NET_VALUE_KEYS = [
  'estimated_net_value_cny',
  'net_value_cny',
  'net_profit_cny',
  'expected_profit_after_churn_cny',
  'net_contribution_cny',
]
const SKIP_AMP_TOKENS = [
  'tardiness',
  'delay',
  'wait',
  'loss',
  'penalty',
  'cost',
  'spend',
  'outflow',
  'budget',
  'investment',
  'recovered',
  'recovery',
  'salvage',
  'scrap',
  'shortfall',
  'backlog',
  'violation',
  'writeoff',
  'churn',
  'breach',
]

function firstFiniteMetric(metrics: Record<string, number>, keys: string[]): [string | null, number | null] {
  for (const k of keys) {
    const v = metrics[k]
    if (typeof v === 'number' && Number.isFinite(v)) return [k, v]
  }
  return [null, null]
}

export function detectDecisionMagnitudeAnomalies(
  record: DecisionRecord,
  output: DecisionOutput,
): string[] {
  const reasons: string[] = []
  const pushUnique = (msg: string) => {
    if (msg && !reasons.includes(msg)) reasons.push(msg)
  }

  if (output.economic_audit?.magnitude_anomaly) {
    for (const f of output.economic_audit.findings ?? []) {
      if (f.severity === 'error' && f.message) pushUnique(f.message)
    }
    if (reasons.length === 0 && output.economic_audit.summary) {
      pushUnique(output.economic_audit.summary)
    }
  }

  const reqFacts = (record.request?.facts as Record<string, unknown> | undefined) ?? {}
  for (const [k, raw] of Object.entries(reqFacts)) {
    const kLow = k.toLowerCase()
    if (
      (kLow.endsWith('_pct') || kLow.endsWith('_rate') || kLow.endsWith('_prob') || kLow.endsWith('_share')) &&
      typeof raw === 'number' &&
      Number.isFinite(raw) &&
      Math.abs(raw) > 5
    ) {
      pushUnique(
        `输入字段「${k}」为 ${raw.toLocaleString('zh-CN')}（折合 ${(raw * 100).toLocaleString('zh-CN')}%），超出合理百分比范围，疑似把原始数值误填入比例字段`,
      )
    }
  }

  const baseline = output.options.find((o) => o.is_baseline)
  const baseMetrics = baseline?.projected_metrics ?? {}
  for (const opt of output.options) {
    if (opt.is_baseline) continue
    const pm = opt.projected_metrics ?? {}
    for (const [mk, mv] of Object.entries(pm)) {
      if (typeof mv !== 'number' || !Number.isFinite(mv)) continue
      const mkLow = mk.toLowerCase()
      if (SKIP_AMP_TOKENS.some((tok) => mkLow.includes(tok))) continue
      const bv = baseMetrics[mk]
      if (typeof bv === 'number' && Number.isFinite(bv) && bv > 1e-6 && mv > bv * 10) {
        const amp = mv / bv
        pushUnique(
          `方案 ${opt.option_id} 的「${mk}」为维持现状基线的 ${amp.toLocaleString('zh-CN', { maximumFractionDigits: 1 })} 倍，超过 10 倍理智上限`,
        )
      }
    }
    const [, spendV] = firstFiniteMetric(pm, SPEND_KEYS)
    const [netK, netV] = firstFiniteMetric(pm, NET_VALUE_KEYS)
    if (spendV != null && spendV > 0 && netK && netV != null) {
      const baseNet = typeof baseMetrics[netK] === 'number' ? baseMetrics[netK] : 0
      const incNet = netV - baseNet
      const roi = incNet / spendV
      if (roi > 100) {
        pushUnique(
          `方案 ${opt.option_id} 投入 ¥${spendV.toLocaleString('zh-CN', { maximumFractionDigits: 0 })} 产出增量净收益 ¥${incNet.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}（隐含 ROI 达 ${roi.toLocaleString('zh-CN', { maximumFractionDigits: 1 })} 倍，超过 100 倍理智上限）`,
        )
      }
    }
  }

  return reasons
}

function resolveTurnId(record: DecisionRecord, output: DecisionOutput): string | null {
  const fromReq = record.request?.turn_id
  if (typeof fromReq === 'string' && fromReq.trim()) return fromReq.trim()
  for (const ev of output.evidence_refs ?? []) {
    const m = /^turn:\/\/([^/#?]+)/.exec(ev.source ?? '')
    if (m?.[1] && m[1] !== 'ask_data') return m[1]
  }
  return null
}

function isLikelyUnitMismatch(record: DecisionRecord, output: DecisionOutput): boolean {
  const cause = output.economic_audit?.anomaly_cause
  if (cause === 'unit_mismatch') return true
  if (cause === 'optimistic_assumption_or_scale_mismatch') return false
  const reqFacts = (record.request?.facts as Record<string, unknown> | undefined) ?? {}
  for (const [k, raw] of Object.entries(reqFacts)) {
    const kLow = k.toLowerCase()
    if (
      (kLow.endsWith('_pct') || kLow.endsWith('_rate') || kLow.endsWith('_prob') || kLow.endsWith('_share')) &&
      typeof raw === 'number' &&
      Number.isFinite(raw) &&
      Math.abs(raw) > 5
    ) {
      return true
    }
  }
  const baseline = output.options.find((o) => o.is_baseline)
  const baseMetrics = baseline?.projected_metrics ?? {}
  for (const opt of output.options) {
    if (opt.is_baseline) continue
    const pm = opt.projected_metrics ?? {}
    for (const [mk, mv] of Object.entries(pm)) {
      if (typeof mv !== 'number' || !Number.isFinite(mv)) continue
      const mkLow = mk.toLowerCase()
      if (SKIP_AMP_TOKENS.some((tok) => mkLow.includes(tok))) continue
      const bv = baseMetrics[mk]
      if (typeof bv === 'number' && Number.isFinite(bv) && bv > 1e-6 && mv > bv * 10) return true
    }
    const [, spendV] = firstFiniteMetric(pm, SPEND_KEYS)
    const [netK, netV] = firstFiniteMetric(pm, NET_VALUE_KEYS)
    if (spendV != null && spendV > 0 && netK && netV != null) {
      const baseNet = typeof baseMetrics[netK] === 'number' ? baseMetrics[netK] : 0
      if ((netV - baseNet) / spendV > 1000) return true
    }
  }
  return false
}

export function LegacyAnomalyBanner({
  record,
  output,
  reasons,
}: {
  record: DecisionRecord
  output: DecisionOutput
  reasons: string[]
}) {
  if (reasons.length === 0) return null

  const modelId = record.model_id || (output.method_used?.method_id ?? '').split('@')[0] || ''
  const turnId = resolveTurnId(record, output)
  const qs = new URLSearchParams()
  if (modelId) qs.set('model', modelId)
  if (turnId) qs.set('turn', turnId)
  const reevalHref = qs.toString() ? `/decisions?${qs.toString()}` : '/decisions'
  const unitMismatch = isLikelyUnitMismatch(record, output)
  const diagnosticHints = output.economic_audit?.diagnostic_hints ?? []

  const bannerTitle =
    output.status === 'REFUSED'
      ? unitMismatch
        ? '输入单位疑似错配或量级异常，系统已拦截结论'
        : '商业假设过乐观或预算与基线量级不匹配，系统已拦截结论'
      : '历史封存记录异常提醒：输入单位疑似错配，结论无效'

  const bannerDesc =
    output.status === 'REFUSED' && !unitMismatch
      ? '检测到本轮输入隐含的单客获客成本过低或投入产出比脱离商业常识（常见原因：把「提升至 130%」即净增 +30% 误填成 +130%，或小预算直接乘以全园百万级总基线），请调整参数后重新评估。'
      : '检测到本条决策存在极端量级异常或百分比单位错配，不得据此执行或提交审批。为保持防篡改审计完整，已封存记录不做原地修改，请使用正确口径重新评估。'

  return (
    <section
      className="rounded-lg border-2 p-4 space-y-2.5 text-xs"
      style={{
        borderColor: 'var(--st-failed)',
        background: 'var(--st-failed-soft)',
      }}
      data-decision-legacy-anomaly=""
      data-anomaly-cause={unitMismatch ? 'unit_mismatch' : 'optimistic_assumption_or_scale_mismatch'}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1 min-w-0 flex-1">
          <div className="flex items-center gap-1.5 text-sm font-semibold" style={{ color: 'var(--st-failed)' }}>
            <AlertTriangle size={16} aria-hidden />
            <span>{bannerTitle}</span>
          </div>
          <p className="text-2xs text-fg leading-relaxed">{bannerDesc}</p>
        </div>
        <Link to={reevalHref} className="btn btn-primary btn-sm shrink-0" data-reevaluate-clean="">
          <RotateCcw size={13} aria-hidden /> 带正确口径重新评估
        </Link>
      </div>
      <ul className="space-y-1 rounded-md border bg-panel p-2.5 text-2xs text-fg">
        {reasons.slice(0, 5).map((r, idx) => (
          <li key={idx} className="flex items-start gap-1.5">
            <span style={{ color: 'var(--st-failed)' }}>•</span>
            <span>{r}</span>
          </li>
        ))}
        {diagnosticHints.map((h, idx) => (
          <li key={`hint-${idx}`} className="flex items-start gap-1.5 font-medium text-fg">
            <span style={{ color: 'var(--st-waiting)' }}>→</span>
            <span>{h}</span>
          </li>
        ))}
      </ul>
    </section>
  )
}
