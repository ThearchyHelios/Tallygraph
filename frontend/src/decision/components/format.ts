/**
 * 企业决策智能通用格式化与状态元信息（供决策工作台与待办收件箱 TaskCard 复用）。
 */
import type {
  ApprovalStatus,
  AutonomyLevel,
  CausalGrade,
  DecisionOutput,
  DecisionStatus,
  OverrideReasonCode,
  UiMetricSpec,
} from '../../api/decisions'

export const DECISION_STATUS_META: Record<
  DecisionStatus,
  { label: string; color: string; bg: string; summary: string }
> = {
  RECOMMENDED: {
    label: '已生成推荐方案',
    color: 'var(--st-done)',
    bg: 'var(--st-done-soft)',
    summary: '关键事实齐全，存在满足全部硬约束的可行方案',
  },
  NEEDS_INPUT: {
    label: '待补齐关键数据',
    color: 'var(--st-waiting)',
    bg: 'var(--st-waiting-soft)',
    summary: '关键输入缺失或超期，系统拒绝编造默认值，请补齐后重算',
  },
  REFUSED: {
    label: '显式拒答',
    color: 'var(--st-failed)',
    bg: 'var(--st-failed-soft)',
    summary: '超出已验证方法边界、突破硬约束红线或未通过发前自检门禁',
  },
}

export const APPROVAL_STATUS_META: Record<
  ApprovalStatus,
  { label: string; color: string; bg: string }
> = {
  not_submitted: { label: '尚未提交审批', color: 'var(--text-dim)', bg: 'var(--st-idle-soft)' },
  pending: { label: '待办审批中', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
  approved: { label: '已签批采纳', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  rejected: { label: '已驳回', color: 'var(--st-cancelled)', bg: 'var(--st-cancelled-soft)' },
}

export const AUTONOMY_META: Record<AutonomyLevel, { badge: string; label: string; hint: string }> = {
  L1: { badge: '仅供参考', label: '仅供参考', hint: '只读分析与方案对比，由业务方自行拍板，不发起审批写回' },
  L2: { badge: '需要审批', label: '需要审批', hint: '系统生成排序候选方案与利弊对比，须在待办收件箱签批后落地' },
  L3: { badge: '护栏内自动执行', label: '护栏内自动执行', hint: '满足护栏阈值可自动记录，超界自动升级人工审批' },
  L4: { badge: '实时自动控制', label: '实时自动控制', hint: '高频实时控制回路，不走人工慢通道' },
}

export function formatOptionName(
  opt?: { option_id: string; summary?: string | null } | null,
  fallbackId?: string | null,
): string {
  const raw = String(opt?.summary ?? '').trim()
  if (raw) {
    const head = raw.split(/[（(:：；;]/)[0]?.trim() || raw
    return head.length > 26 ? `${head.slice(0, 25)}…` : head
  }
  return opt?.option_id || fallbackId || '未命名方案'
}

export function formatOptionSubtitle(
  opt?: { option_id: string; summary?: string | null } | null,
): string | null {
  const raw = String(opt?.summary ?? '').trim()
  if (!raw) return null
  const head = raw.split(/[（(:：；;]/)[0]?.trim() || ''
  if (!head || head === raw) return null
  const rest = raw.slice(head.length).trim().replace(/^[（(:：；;]+/, '').replace(/[）)]+$/, '').trim()
  return rest || null
}

export const CAUSAL_GRADE_LABEL: Record<CausalGrade, { label: string; color: string }> = {
  deterministic_formula: { label: '确定性公式', color: 'var(--st-done)' },
  controlled_enrichment: { label: '受控实验或规则校验', color: 'var(--accent)' },
  statistical_correlation: { label: '统计相关性', color: 'var(--st-waiting)' },
  explicit_assumption: { label: '显式假设', color: 'var(--text-dim)' },
}

export const OVERRIDE_REASONS: Array<{ code: OverrideReasonCode; label: string }> = [
  { code: 'strategic_customer', label: '战略大客户关系特批' },
  { code: 'unmodeled_constraint', label: '存在未建模的现场或业务约束' },
  { code: 'stale_fact', label: '评估依据事实已过时或有偏差' },
  { code: 'risk_preference', label: '管理层风险偏好或阶段目标调整' },
  { code: 'formula_bug', label: '求解口径或公式存在偏差' },
  { code: 'external_negotiation', label: '已与客户或上游合作方达成新商务条件' },
  { code: 'other', label: '其他原因（见备注）' },
]

export const METRIC_LABEL_FALLBACKS: Record<string, { label: string; format?: string }> = {
  gross_margin_rate: { label: '毛利率', format: 'percent' },
  net_profit_cny: { label: '预计净利', format: 'currency_cny' },
  net_value_cny: { label: '预计净增量收益', format: 'currency_cny' },
  estimated_net_value_cny: { label: '预计综合净贡献', format: 'currency_cny' },
  revenue_cny: { label: '预计营收', format: 'currency_cny' },
  incremental_revenue_cny: { label: '预计增量营收', format: 'currency_cny' },
  total_cost_cny: { label: '预计总成本', format: 'currency_cny' },
  action_spend_cny: { label: '行动投入预算', format: 'currency_cny' },
  on_time_delivery_rate: { label: '准时交付率', format: 'percent' },
  vip_delay_days: { label: 'VIP 订单延误天数', format: 'days' },
  existing_vip_orders_delay_days: { label: 'VIP 订单延误天数', format: 'days' },
  cash_released_cny: { label: '释放现金流', format: 'currency_cny' },
  net_recovery_cny: { label: '净回收金额', format: 'currency_cny' },
  recovery_rate: { label: '残值回收率', format: 'percent' },
}

function isAlreadyPercentScaled(n: number, metricKey?: string): boolean {
  if (!metricKey) return false
  const kl = metricKey.toLowerCase()
  return (kl.endsWith('_percent') || kl.endsWith('_pct')) && Math.abs(n) > 1.5
}

export function formatDecisionMetric(
  value: number | undefined | null,
  fmt?: string,
  unit?: string,
  metricKey?: string,
): string {
  if (value == null || Number.isNaN(Number(value))) return '—'
  const n = Number(value)
  if (fmt === 'percent') {
    const pct = isAlreadyPercentScaled(n, metricKey) ? n : n * 100
    return `${pct.toFixed(1)}%`
  }
  if (fmt === 'currency_cny') {
    const isPerUnit = Boolean((unit ?? '').includes('/'))
    const needDecimals = isPerUnit || (Math.abs(n) > 0 && Math.abs(n) < 100 && !Number.isInteger(n))
    return `¥${n.toLocaleString('zh-CN', {
      minimumFractionDigits: needDecimals ? 2 : 0,
      maximumFractionDigits: needDecimals ? 2 : 0,
    })}`
  }
  if (fmt === 'days') return `${n.toFixed(1).replace(/\.0$/, '')} 天`
  const formatted = Math.abs(n) >= 100
    ? n.toLocaleString('zh-CN', { maximumFractionDigits: 1 })
    : Number.isInteger(n)
      ? n.toLocaleString('zh-CN')
      : n.toFixed(3).replace(/\.?0+$/, '')
  const cleanUnit = (unit ?? '').trim()
  if (cleanUnit && cleanUnit !== '比例' && cleanUnit !== '%') return `${formatted} ${cleanUnit}`
  if (cleanUnit === '%') {
    const pct = isAlreadyPercentScaled(n, metricKey) ? n : n * 100
    return `${pct.toFixed(1)}%`
  }
  return formatted
}

export function formatCompactMetric(
  value: number | undefined | null,
  fmt?: string,
  unit?: string,
  metricKey?: string,
): string {
  if (value == null || Number.isNaN(Number(value))) return '—'
  const n = Number(value)
  const abs = Math.abs(n)
  const sign = n < 0 ? '-' : ''
  if (fmt === 'percent') {
    const pct = isAlreadyPercentScaled(n, metricKey) ? n : n * 100
    return `${pct.toFixed(1)}%`
  }
  if (fmt === 'currency_cny') {
    if (abs >= 1e8) return `${sign}¥${(abs / 1e8).toFixed(2)}亿`
    if (abs >= 1e4) return `${sign}¥${(abs / 1e4).toFixed(1)}万`
    return formatDecisionMetric(n, fmt, unit, metricKey)
  }
  if (fmt === 'days') return formatDecisionMetric(n, fmt, unit, metricKey)
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(1)}万`
  return formatDecisionMetric(n, fmt, unit, metricKey)
}

export function formatMetricDelta(
  value: number | undefined | null,
  fmt?: string,
  unit?: string,
  metricKey?: string,
): string {
  if (value == null || Number.isNaN(Number(value)) || Math.abs(Number(value)) < 1e-9) return '0'
  const n = Number(value)
  return `${n > 0 ? '+' : ''}${formatDecisionMetric(n, fmt, unit, metricKey)}`
}

export type ParamPercentMode = 'none' | 'fraction' | 'scaled_100'

/**
 * 判断工作表参数的百分比显示模式：
 * - 含 `/` 或 `每` 的复合单位（如 `比例/小时`、`比例/比例`）一律不按纯百分数缩放；
 * - 纯 `%` / `比例` 或 `rate` 参数：若数值或区间峰值 > 2.0，说明底层已按 0–100 存储（如 TEEP=63.088），
 *   直接按百分数展示不再二次乘 100；否则按 0–1 小数比率处理（界面显示与输入统一为 ×100 百分数）。
 */
export function resolveParamPercentMode(param: {
  unit?: string
  dimension?: string
  value?: number
  range?: [number, number]
}): ParamPercentMode {
  const u = (param.unit ?? '').trim()
  if (u.includes('/') || u.includes('每')) return 'none'
  const isPureRate = u === '%' || u === '％' || u === '比例' || param.dimension === 'rate'
  if (!isPureRate) return 'none'
  const vals = [param.value, param.range?.[0], param.range?.[1]].filter(
    (v): v is number => typeof v === 'number' && Number.isFinite(v),
  )
  const peak = vals.length > 0 ? Math.max(...vals.map((v) => Math.abs(v))) : 0
  return peak > 2.0 ? 'scaled_100' : 'fraction'
}

export function formatParamDisplay(
  value: number,
  unit?: string,
  dimension?: string,
  range?: [number, number],
): string {
  const pctMode = resolveParamPercentMode({ unit, dimension, value, range })
  if (pctMode === 'fraction') return `${(value * 100).toFixed(1)}%`
  if (pctMode === 'scaled_100') return `${value.toFixed(1)}%`
  const u = (unit ?? '').trim()
  if ((dimension === 'currency' || u === '元') && !u.includes('/') && !u.includes('每')) {
    return `¥${value.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`
  }
  if (dimension === 'throughput') {
    return `${value.toLocaleString('zh-CN', { maximumFractionDigits: 2 })} ${u || '单位/小时'}`
  }
  const numStr = value.toLocaleString('zh-CN', { maximumFractionDigits: 4 })
  return u ? `${numStr} ${u}` : numStr
}

export function formatLeverValue(
  key: string,
  value: number,
  meta?: { label?: string; unit?: string },
): string {
  const unit = (meta?.unit ?? '').trim()
  const kl = key.toLowerCase()
  if (unit === '%' || unit === '比例' || kl.endsWith('_rate') || kl.endsWith('_pct')) {
    const pct = isAlreadyPercentScaled(value, key) ? value : value * 100
    return `${pct.toFixed(1)}%`
  }
  if (unit === '元' || kl.endsWith('_cny') || kl.includes('budget') || kl.includes('investment') || kl.includes('cost')) {
    return `¥${value.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`
  }
  const numStr = Number.isInteger(value)
    ? value.toLocaleString('zh-CN')
    : value.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
  return unit ? `${numStr} ${unit}` : numStr
}

export function formatTtlCountdown(validUntil?: string): { text: string; expired: boolean } {
  if (!validUntil) return { text: '未设置有效期', expired: false }
  const target = Date.parse(validUntil)
  if (!Number.isFinite(target)) return { text: validUntil, expired: false }
  const diffSec = Math.floor((target - Date.now()) / 1000)
  if (diffSec <= 0) return { text: '已过保质期（建议重算核验）', expired: true }
  const h = Math.floor(diffSec / 3600)
  const m = Math.floor((diffSec % 3600) / 60)
  if (h > 0) return { text: `有效期剩余约 ${h} 小时 ${m} 分钟`, expired: false }
  return { text: `有效期剩余约 ${Math.max(1, m)} 分钟`, expired: false }
}

export function resolveMetricSpecs(output: DecisionOutput): UiMetricSpec[] {
  const declared = output.ui_schema?.primary_metrics
  if (Array.isArray(declared) && declared.length > 0) return declared
  const keys = new Set<string>()
  for (const opt of output.options ?? []) {
    for (const k of Object.keys(opt.projected_metrics ?? {})) keys.add(k)
  }
  return Array.from(keys).slice(0, 6).map((key) => {
    const fb = METRIC_LABEL_FALLBACKS[key]
    return {
      key,
      label: fb?.label ?? key,
      format:
        fb?.format ??
        (key.includes('rate') || key.includes('prob')
          ? 'percent'
          : key.includes('cny') || key.includes('profit') || key.includes('cost') || key.includes('cash')
            ? 'currency_cny'
            : key.includes('days')
              ? 'days'
              : 'number'),
    }
  })
}
