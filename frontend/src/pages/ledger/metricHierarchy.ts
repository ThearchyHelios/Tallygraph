import type { DefinitionSummary, DefinitionRelation as Relation } from '../../api/businessDefinitions'
import type { SemanticMetric } from '../../api/semanticMetrics'
import type { CaliberDescriptor } from '../../typesLedger'

export type TreeItem = {
  ref: string
  name: string
  source: string
  group: string
  table?: string
  workflow?: boolean
  hint?: string
  relations?: Relation[]
}

export function fromDefinition(d: DefinitionSummary): TreeItem {
  const workflow = d.kind === 'published'
  return {ref: d.ref, name: d.name, source: d.caption || (workflow ? '工作流口径' : '未标明来源'),
    group: d.group_ref ?? d.caption, workflow, hint: d.unit, relations: d.relations}
}

export const workflowRef = (d: CaliberDescriptor) => `${d.workflow_id}@${d.version}/${d.card.node_id}`

export function fromCatalog(metrics: SemanticMetric[], workflows: CaliberDescriptor[]): TreeItem[] {
  const active = new Map(metrics.filter(m => m.status === 'enabled').map(m => [m.key, m.id]))
  const cards: TreeItem[] = metrics.map(m => {
    const relations: Relation[] = []
    for (const link of Array.isArray(m.links) ? m.links : []) {
      if (!link) continue
      const ref = active.get(link.target_metric_key)
      if (m.status !== 'enabled' || !ref || !['confirmed', 'verified'].includes(link.status ?? '')) continue
      if (link.kind === 'factor' && (link.role == null || Object.hasOwn(roles, link.role))) {
        relations.push({ref, kind: link.kind, role: link.role})
      } else if (link.kind === 'upstream_driver') {
        const lag = link.lag_periods ?? 0
        if (Number.isInteger(lag) && lag >= 0 && lag <= 12) relations.push({ref, kind: link.kind, lag_periods: lag})
      }
    }
    return {ref: m.id, name: m.name, group: m.source_id, source: m.source_name || '未标明来源',
      table: m.table_name || '多表指标', hint: m.status === 'draft' ? '草稿' : m.status !== 'enabled' ? '停用' : m.unit, relations}
  })
  return cards.concat(workflows.map(w => ({
    ref: workflowRef(w), name: w.card.caliber || w.card.title || w.workflow_name, workflow: true,
    source: w.workflow_name, group: w.workflow_id, table: '版本 ' + w.version, hint: w.metrics.length + ' 项指标',
  })))
}

const roles: Record<string, string> = {
  numerator: '分子', denominator: '分母', multiplier: '乘数', addend: '加项', subtrahend: '减项', component: '组成项',
}

export function factorLabel(role?: string) {
  return role && Object.hasOwn(roles, role) ? roles[role] : '构成因子'
}

export function relationLabel(link: Relation, reverse = false) {
  if (reverse && link.kind === 'upstream_driver') return link.lag_periods ? '滞后 ' + link.lag_periods + ' 期' : '下游关联'
  if (link.kind === 'upstream_driver') return link.lag_periods ? '上游 · 领先 ' + link.lag_periods + ' 期' : '上游驱动'
  return factorLabel(link.role)
}

export type Branch = {
  key: string
  label: string
  children: Branch[]
  item?: TreeItem
  via?: Relation
  reference?: boolean
}

function bySource(items: TreeItem[]): Branch[] {
  const roots: Branch[] = []
  const groups = new Map<string, Branch>()
  function group(parent: Branch[], path: string[], label: string) {
    const key = JSON.stringify(path)
    let branch = groups.get(key)
    if (!branch) {
      branch = {key, label, children: []}
      parent.push(branch)
      groups.set(key, branch)
    }
    return branch.children
  }
  for (const item of items) {
    const path = [item.workflow ? 'workflow' : 'source', item.group]
    const root = group(roots, path, item.workflow ? '工作流 · ' + item.source : item.source)
    const container = item.table ? group(root, [...path, item.table], item.table) : root
    container.push({key: item.ref, label: item.name, children: [], item})
  }
  return roots
}

/** Keep a single expandable occurrence of each metric. Other edges still lead to the same card. */
export function buildHierarchy(items: TreeItem[]) {
  const byRef = new Map(items.map(item => [item.ref, item]))
  const parents = new Map<string, Relation[]>()
  const children = new Map<string, Relation[]>()
  const involved = new Set<string>()
  const factorParent = new Map<string, string>()
  const shared = new Set<string>()
  const names = new Set<string>()
  const ambiguous = new Set<string>()
  for (const item of byRef.values()) {
    if (names.has(item.name)) ambiguous.add(item.name)
    names.add(item.name)
    const unique = new Set<string>()
    const edges: Relation[] = []
    for (const edge of item.relations ?? []) {
      if (!byRef.has(edge.ref) || edge.ref === item.ref) continue
      const key = JSON.stringify([edge.ref, edge.kind, edge.role, edge.lag_periods])
      if (unique.has(key)) continue
      unique.add(key)
      edges.push(edge)
      if (edge.kind === 'factor') {
        const first = factorParent.get(edge.ref)
        if (first && first !== item.ref) shared.add(edge.ref)
        else factorParent.set(edge.ref, item.ref)
      }
      involved.add(item.ref)
      involved.add(edge.ref)
      if (!parents.has(edge.ref)) parents.set(edge.ref, [])
      parents.get(edge.ref)!.push({...edge, ref: item.ref})
    }
    children.set(item.ref, edges)
  }

  // Prefer a shortest path regardless of publication order. Drivers can cycle and never own a subtree.
  const linked = items.filter(i => involved.has(i.ref)).sort((a, b) =>
    a.name.localeCompare(b.name, 'zh-CN') || a.ref.localeCompare(b.ref))
  const roots: Branch[] = []
  const queue: Branch[] = []
  const seen = new Set<string>()
  function addRoot(item: TreeItem) {
    const branch = {key: item.ref, label: item.name, item, children: []}
    roots.push(branch)
    seen.add(item.ref)
    queue.push(branch)
  }
  for (const item of linked) if (!factorParent.has(item.ref)) addRoot(item)
  let cursor = 0
  function expand() {
    while (cursor < queue.length) {
      const parent = queue[cursor++]
      const ref = parent.item!.ref
      for (const via of children.get(ref)!) {
        const item = byRef.get(via.ref)!
        const reference = via.kind === 'upstream_driver' || seen.has(item.ref)
        const branch = {key: JSON.stringify([ref, item.ref, via.kind, via.role, via.lag_periods]),
          label: item.name, item, via, reference, children: []}
        parent.children.push(branch)
        if (!reference) {
          seen.add(item.ref)
          queue.push(branch)
        }
      }
    }
  }
  expand()
  // A legacy cycle can lack a root. Keep every authorized item reachable without walking it twice.
  for (const item of linked) if (!seen.has(item.ref)) {
    addRoot(item)
    expand()
  }
  const others = items.filter(i => !involved.has(i.ref))
  if (others.length && roots.length) roots.push({key: 'unlinked', label: '其他口径', children: bySource(others)})
  return {byRef, parents, children, roots, sources: bySource(items), shared, ambiguous}
}

export function treeRows(roots: Branch[], matches: Set<string>, closed: Set<string>) {
  // Traverse iteratively so deeply nested definitions cannot exhaust the JavaScript stack.
  const stack = roots.map(node => ({node, depth: 0})).reverse()
  const rows: {node: Branch; depth: number; parent: number; visible: boolean; expandable: boolean}[] = []
  const ancestors: number[] = []
  while (stack.length) {
    const {node, depth} = stack.pop()!
    ancestors[depth] = rows.length
    rows.push({node, depth, parent: ancestors[depth - 1] ?? -1,
      visible: !!node.item && matches.has(node.item.ref), expandable: false})
    for (let i = node.children.length - 1; i >= 0; i--) stack.push({node: node.children[i], depth: depth + 1})
  }
  for (let i = rows.length - 1; i >= 0; i--) {
    const {parent, visible} = rows[i]
    if (visible && parent >= 0) rows[parent].visible = rows[parent].expandable = true
  }
  const hidden = new Set<number>()
  return rows.filter((row, i) => {
    if (!row.visible || hidden.has(row.parent)) {
      hidden.add(i)
      return false
    }
    if (closed.has(row.node.key)) hidden.add(i)
    return true
  })
}
