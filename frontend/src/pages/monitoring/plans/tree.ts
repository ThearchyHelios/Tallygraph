import type { NodeKind, NodeOperation, PlanDocument, PlanMetric, PlanNode } from '../../../api/attributionPlans'

export const kindNames: Record<NodeKind, string> = {
  formula: '数学关系', dimension: '维度分析', hypothesis: '业务假设', investigation: '调查步骤',
}

export const operations: Record<NodeOperation, string> = {
  sum: '相加', difference: '相减', product: '相乘', ratio: '相除',
}
export const grains = { day: '按日', week: '按周', month: '按月' }
export const conditions = { always: '每次检查', drop: '下降', rise: '上升' }
export const directions = { any: '观察变化', drop: '下降', rise: '上升' }

export function metricLabel(metric: PlanMetric) {
  return [metric.name, grains[metric.grain], metric.unit].filter(Boolean).join(' · ')
}

export function ordered(nodes: PlanNode[], parent = '', depth = 1): { node: PlanNode; depth: number }[] {
  if (depth > 5) return []
  return nodes.filter(n => (n.parent_id || '') === parent).flatMap(node => [
    { node, depth }, ...ordered(nodes, node.id, depth + 1),
  ])
}

export function focus(node: PlanNode, nodes: PlanNode[], root: PlanMetric, metrics: PlanMetric[]): PlanMetric | undefined {
  if (node.metric_key) return metrics.find(m => m.key === node.metric_key)
  const parent = nodes.find(n => n.id === node.parent_id)
  return parent ? focus(parent, nodes, root, metrics) : root
}

export function unitOfChange(metric?: PlanMetric) {
  return metric?.unit?.includes('%') ? '个百分点' : metric?.unit || '指标单位'
}

export function describeNode(node: PlanNode, nodes: PlanNode[], root: PlanMetric, metrics: PlanMetric[]) {
  const metric = focus(node, nodes, root, metrics)
  const name = (key: string) => metrics.find(m => m.key === key)?.name || '待绑定'
  switch (node.kind) {
    case 'formula': {
      const sign = { sum: ' + ', difference: ' − ', product: ' × ', ratio: ' ÷ ' }[node.operation || 'sum']
      return (node.operands || []).map(name).join(sign) || '请选择构成指标'
    }
    case 'dimension': return metric?.dimensions.find(d => d.key === node.dimension)?.label || '请选择维度'
    default: return node.evidence_key ? [name(node.evidence_key), directions[node.evidence_direction || 'any']].join(' · ') : '需要人工核实'
  }
}

function comparisonLines(doc: PlanDocument, root: PlanMetric, metrics: PlanMetric[]) {
  const rows = new Map<string, string>()
  rows.set('title', '名称 · ' + doc.title)
  rows.set('objective', '目标 · ' + (doc.objective || '未填写'))
  ordered(doc.nodes).forEach(({ node }, index) => {
    const parent = doc.nodes.find(n => n.id === node.parent_id)
    const metric = focus(node, doc.nodes, root, metrics)
    const condition = node.condition && node.condition !== 'always'
      ? conditions[node.condition] + (node.threshold || 0) + unitOfChange(metric)
      : conditions.always
    rows.set('n-' + node.id, [
      `${index + 1}. ${parent?.label || root.name} → ${node.label}`,
      kindNames[node.kind], metric?.name, describeNode(node, doc.nodes, root, metrics),
      condition, node.description, node.countercheck && ('反证 · ' + node.countercheck), node.source && ('依据 · ' + node.source),
    ].filter(Boolean).join(' / '))
  })
  return rows
}

export function changes(before: PlanDocument, after: PlanDocument, root: PlanMetric, metrics: PlanMetric[]) {
  const a = comparisonLines(before, root, metrics)
  const b = comparisonLines(after, root, metrics)
  return [...new Set([...a.keys(), ...b.keys()])].filter(id => a.get(id) !== b.get(id))
    .map(id => ({ id, before: a.get(id), after: b.get(id) }))
}

export function checkDraft(draft: PlanDocument) {
  if (!draft.title.trim() || draft.nodes.some(n => !n.label.trim())) throw new Error('请填写方案名称及各分析项名称。')
  if (draft.nodes.some(n => n.threshold != null && (n.threshold < 0 || !Number.isFinite(n.threshold)))) throw new Error('请填写不小于零的变化量。')
  if (draft.nodes.some(n => n.operands?.some(key => !key))) throw new Error('请先选齐数学关系中的构成指标。')
}
