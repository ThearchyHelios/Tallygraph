import { useId } from 'react'
import type { TallyCommonWatermarkClosure, TallyMetricDag } from '@agentlab/sdk'
import type { MetricDagGraphProps } from './index'

export function hasCompleteWatermark(w: TallyCommonWatermarkClosure, dag: TallyMetricDag) {
  const local = w.parent_has_local_facts || dag.nodes.some(n => n.release_id === dag.parent_release_id && n.has_local_facts)
  return !!w.common_watermark && !w.incomplete_watermarks.length
    && (!local || !!(w.parent_local_watermark && w.parent_local_achieved_level))
    && w.dependencies.every(d => !!d.latest_closed_watermark)
    && dag.nodes.every(n => n.release_id === dag.parent_release_id || w.dependencies.some(d => d.release_id === n.release_id))
}

const nodeWidth = 218, nodeHeight = 82, gap = 134

function layout(dag: TallyMetricDag, reused: Record<string, string>) {
  const nodes = dag.nodes.map(node => ({
    ...node, nameAndVersion: node.name + ' · v' + node.version,
    depth: 0, x: 0, y: 0, height: nodeHeight, incoming: 0, outgoing: 0,
  }))
  const byId = new Map(nodes.map(n => [n.release_id, n]))
  const edges = nodes.flatMap(from => {
    // Collapse parallel reuse links while retaining every alias in the accessible title and detail list.
    const links = new Map<string, { to: typeof from; aliases: string[]; reused: boolean }>()
    for (const [alias, id] of Object.entries(from.references)) {
      const to = byId.get(id)
      if (!to) continue
      const isReuse = reused[from.release_id + ':' + alias] === id
      const key = (isReuse ? 'reuse:' : 'new:') + id
      const link = links.get(key)
      if (link) link.aliases.push(alias)
      else links.set(key, { to, aliases: [alias], reused: isReuse })
    }
    return Array.from(links.values(), link => ({
      ...link, from, key: from.release_id + ':' + link.aliases[0], start: from.outgoing++, end: link.to.incoming++,
    }))
  })

  // Place a shared release once, after all of its parents, regardless of input order.
  const pending = new Map(nodes.map(n => [n, n.incoming]))
  const queue = nodes.filter(n => !n.incoming)
  for (const parent of queue) {
    for (const { from, to: child } of edges) {
      if (from !== parent) continue
      child.depth = Math.max(child.depth, parent.depth + 1)
      const remaining = pending.get(child)! - 1
      pending.set(child, remaining)
      if (!remaining) queue.push(child)
    }
  }
  const depth = Math.max(...nodes.map(n => n.depth))
  const layers = Array.from({ length: depth + 1 }, (_, i) => nodes.filter(n => n.depth === i))
  const bypass = edges.filter(e => e.to.depth > e.from.depth + 1)
  const top = bypass.length * 10
  for (const node of nodes) node.height = Math.max(nodeHeight, node.incoming * 26)
  const heights = layers.map(layer => layer.reduce((h, n) => h + n.height + 24, 0))
  const height = Math.max(...heights)
  layers.forEach((layer, i) => {
    let y = top + (height - heights[i]) / 2
    for (const node of layer) {
      node.x = 4 + node.depth * (nodeWidth + gap)
      node.y = y + (node.height + 24) / 2
      y += node.height + 24
    }
  })
  return { nodes, edges, bypass, width: 8 + nodeWidth + depth * (nodeWidth + gap), height: top + height }
}

export function MetricDagGraph({ dag, closure, reusedAliases = {}, preview }: MetricDagGraphProps) {
  const arrow = useId()
  if (!dag.nodes.length) return null
  const { nodes, edges, bypass, width, height } = layout(dag, reusedAliases)
  const evidence = new Map(closure?.dependencies.map(d => [d.release_id, d]))
  const title = preview ? '指标依赖预览' : '指标依赖与本期水位'
  return <figure className="tg-chart-box tg-dag">
    <figcaption className="tg-chart-head">
      <span className="tg-chart-title">{title}</span>
      <span className="tg-chart-legend">父指标 → 引用指标</span>
    </figcaption>
    <div className="tg-chart-scroll" tabIndex={0} role="region" aria-label={title}>
      <svg width={width} height={height} role="img" aria-label={title + '，共 ' + nodes.length + ' 个版本'}>
        <title>{title}</title>
        <defs>
          <marker id={arrow} viewBox="0 0 8 8" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
            <path d="M0 0 L8 4 L0 8 Z" fill="var(--text-dim)" />
          </marker>
        </defs>
        {edges.map(edge => {
          const { from, to, aliases, reused } = edge
          const x1 = from.x + nodeWidth, x2 = to.x - 4
          const y1 = from.y + 60 * ((edge.start + 1) / (from.outgoing + 1) - 0.5)
          const y2 = to.y + (edge.end - (to.incoming - 1) / 2) * 26
          const lane = bypass.indexOf(edge)
          // Route long links above intermediate columns so they never pass through a node.
          const path = lane < 0
            ? `M${x1} ${y1} C${x1 + 32} ${y1} ${x2 - 100} ${y2} ${x2 - 74} ${y2} H${x2}`
            : `M${x1} ${y1} h20 V${6 + lane * 10} H${x2 - 88} V${y2} H${x2}`
          return <g key={edge.key}>
            <title>{from.nameAndVersion + ' · ' + aliases.join('、') + ' → ' + to.nameAndVersion + (reused ? '（已复用）' : '')}</title>
            <path d={path} stroke={reused ? 'var(--accent)' : 'var(--text-faint)'} strokeWidth="1.5"
              fill="none" strokeDasharray={reused ? '4 3' : undefined} markerEnd={'url(#' + arrow + ')'} />
            {reused && <g transform={`translate(${x2 - 45},${y2})`}>
              <rect x="-28" y="-10" width="56" height="20" rx="10" fill="var(--bg-panel)" stroke="var(--tg-border-accent)" />
              <text y="4" textAnchor="middle" fill="var(--accent)">已复用</text>
            </g>}
          </g>
        })}
        {nodes.map(node => {
          const root = node.release_id === dag.parent_release_id
          const pin = evidence.get(node.release_id)
          const level = root ? closure?.minimum_achieved_level : pin?.achieved_level
          const closed = root ? closure && hasCompleteWatermark(closure, dag)
            : pin?.latest_closed_watermark && !closure?.incomplete_watermarks.includes(node.release_id)
          const state = !closure ? preview ? '执行后核对' : '缺少凭据' : closed ? '已闭合' : '未闭合'
          const assurance = level ?? (node.minimum_publish_level ? '发布 ' + node.minimum_publish_level : '')
          const name = Array.from(node.name)
          const label = name.length > 10 ? name.slice(0, 9).join('') + '… · v' + node.version : node.nameAndVersion
          return <g key={node.release_id} transform={`translate(${node.x},${node.y - nodeHeight / 2})`}>
            <title>{node.nameAndVersion + ' · ' + assurance + ' · ' + state}</title>
            <rect width={nodeWidth} y={(nodeHeight - node.height) / 2} height={node.height} rx="10" fill="var(--bg-panel)"
              stroke={root ? 'var(--viz-1)' : 'var(--border-strong)'} />
            <text x="14" y="27" fontSize="14" fontWeight="600" fill="var(--text)">{label}</text>
            {node.has_local_facts && <g>
              <rect x="13" y="43" width="62" height="23" rx="6" fill="var(--tg-surface-accent)" />
              <text x="44" y="59" textAnchor="middle" fill="var(--accent)">本地事实</text>
            </g>}
            <circle cx={node.has_local_facts ? 89 : 18} cy="55" r="4"
              fill={!closure ? 'var(--text-faint)' : closed ? 'var(--ok)' : 'var(--warn)'} />
            <text x={node.has_local_facts ? 98 : 28} y="59" fill="var(--text-dim)">{assurance} {state}</text>
          </g>
        })}
      </svg>
    </div>
  </figure>
}
