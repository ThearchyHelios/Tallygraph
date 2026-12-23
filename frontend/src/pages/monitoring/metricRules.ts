import type { MonitoringWatchVersion, SemanticMetricSummary } from '../../api/monitoring'

export function periodLabel(grain?: string) {
  if (grain === 'month') return 'YYYY-MM'
  if (grain === 'week') return '周一 YYYY-MM-DD'
  return 'YYYY-MM-DD'
}

export function scheduleFor(grain?: string) {
  if (grain === 'month') return '0 8 1 * *'
  if (grain === 'week') return '0 8 * * 1'
  return '0 8 * * *'
}

export function watchExample(metric: SemanticMetricSummary) {
  const grain = metric.default_time_grain
  const interval = grain === 'month' ? '每月' : grain === 'week' ? '每周' : '每天'
  const base = interval === '每天' ? '上周同日' : '上期'
  const delta = metric.unit?.includes('%') ? '3 个百分点' : '3%'
  return `${interval}早上八点逐个检查所有对象的「${metric.name}」，连续两期比${base}下降 ${delta} 时自动分析原因。`
}

// Keep legacy watches without an explicit change_unit aligned with the rule evaluator.
export function changeUnit(rule: Record<string, unknown>, unit?: string) {
  const kind = rule.change_unit
  if (kind === 'pp' || kind === 'pct' || kind === 'abs') return kind
  if (rule.drop_pp != null || rule.rise_pp != null || rule.recover_pp != null) return 'pp'
  if (rule.drop_pct != null || rule.rise_pct != null || rule.recover_pct != null) return 'pct'
  return unit?.includes('%') ? 'pp' : 'abs'
}

export function comparisonThreshold(config: Pick<MonitoringWatchVersion, 'baseline' | 'rule'>, unit: string, value: number) {
  const kind = changeUnit(config.rule, unit)
  if (config.baseline.kind === 'fixed_threshold') {
    return { label: unit || '指标单位', rule: { threshold: value } }
  }
  if (kind === 'abs') return { label: unit || '指标单位', rule: { threshold_delta: value } }
  const direction = config.rule.direction || 'down'
  return {
    label: kind === 'pp' ? '个百分点' : '%',
    rule: {
      ...(direction !== 'up' && { [`drop_${kind}`]: value }),
      ...(direction !== 'down' && { [`rise_${kind}`]: value }),
    },
  }
}
